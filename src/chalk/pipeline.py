"""Orchestration. A provider is injected explicitly; importing Chalk never contacts one."""

import json
import math
import re
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Protocol

from . import prompts, render
from .agy import Reply
from .workspace import Lecture, REVIEWED, TODO, atomic, digest, issues

DEFAULT_MODEL = 'gemini-helium-medium'
REVIEW_MODEL = 'gemini-4-neon-high'
MEDIA_BUDGET = 15 * 1024 * 1024  # Raw bytes (~20 MiB base64), safely under agy's 24 MiB request limit.


class Provider(Protocol):
    def ask(self, prompt: str, *, cwd: Path, model: str, conversation: str | None,
            timeout: int, files: list[str]) -> Reply: ...

    def compact(self, *, cwd: Path, model: str, conversation: str, timeout: int) -> Reply: ...


def _record(lecture: Lecture, action: str, index: int | None, model: str, reply: Reply) -> None:
    # Charge a successful model turn even if its LaTeX is rejected later.
    event = {'action': action, 'index': index, 'model': model, 'tokens': reply.usage}
    with (lecture.cache / 'usage.jsonl').open('a', encoding='utf-8') as log:
        log.write(json.dumps(event, ensure_ascii=False) + '\n')


def usage(lecture: Lecture) -> dict:
    """Local provider-reported token counts, not an account quota estimate."""
    path = lecture.cache / 'usage.jsonl'
    totals = Counter()
    calls = Counter()
    if path.exists():
        with path.open(encoding='utf-8') as log:
            for line in log:
                event = json.loads(line)
                calls[event['model']] += 1
                totals.update(event['tokens'])
    return {'lecture': lecture.number, 'calls': dict(calls), 'tokens': dict(totals)}


def _context(lecture: Lecture, seg: dict, bodies: dict[int, str]):
    i = seg['index']
    previous = next(((j, bodies[j]) for j in range(i - 1, 0, -1) if j in bodies and
                     any(line.strip() and not line.lstrip().startswith('%') for line in bodies[j].splitlines())), None)
    state = lecture.recall(i - 1, bodies[i - 1]) if i - 1 in bodies else ''
    prompt = prompts.handoff(lecture.meta['title'], seg, len(lecture.segments), previous, state)
    return previous, prompt


def handoff(lecture: Lecture, index: int) -> dict:
    """Prepare just this segment for another agent, without invoking a provider."""
    with lecture.lock():
        seg = lecture.segment(index)
        lecture.extract(seg)
        bodies = lecture.bodies()
        prev, prompt = _context(lecture, seg, bodies)
        return {**seg, 'root': str(lecture.media), 'prompt': prompt,
                'previous': prev[0] if prev else None, 'body': str(lecture.body_path(index)),
                'revision': digest(bodies[index]) if index in bodies else None}


def _body(text: str) -> str:
    if not text.strip() or '<!--' in text or '```' in text:
        raise ValueError('Expected a non-empty LaTeX fragment without protocol markers')
    return text.strip() + '\n'


_TS_SPAN = re.compile(r'^\s*(\d+(?::\d+){1,2})\s*(?:(?:--|[-–—~])\s*(\d+(?::\d+){1,2}))?\s*$')


def _clock(text: str) -> int | None:
    parts = text.split(':')
    if len(parts) == 2:
        m, s = map(int, parts)
        return m * 60 + s if s < 60 else None
    if len(parts) == 3:
        h, m, s = map(int, parts)
        return h * 3600 + m * 60 + s if m < 60 and s < 60 else None
    return None


def _span(token: str) -> tuple[int, int] | None:
    match = _TS_SPAN.fullmatch(token[4:-1])
    if not match:
        return None
    start = _clock(match[1])
    end = start if match[2] is None else _clock(match[2])
    if start is None or end is None or end < start:
        return None
    return start, end


def _lost_timestamps(old: str, new: str, *, extend: bool = False, max_end: float | None = None) -> list[str]:
    old_tokens = re.findall(r'\\ts\{[^}]+\}', old)
    new_tokens = re.findall(r'\\ts\{[^}]+\}', new)
    remaining_new = Counter(new_tokens)
    unmatched_old = []
    for token in old_tokens:
        if remaining_new[token]:
            remaining_new[token] -= 1
        else:
            unmatched_old.append(token)
    if not unmatched_old:
        return []
    pool = [span for token in remaining_new.elements() if (span := _span(token)) is not None]
    limit = None if max_end is None else math.ceil(max_end) + 5
    old_spans, lost = [], []
    for token in unmatched_old:
        span = _span(token)
        if span is None:
            lost.append(token)
        else:
            old_spans.append((span, token))
    if not old_spans:
        return lost

    def covers(old_span: tuple[int, int], new_span: tuple[int, int]) -> bool:
        if new_span == old_span:
            return True
        if not extend:
            return False
        s0, e0 = old_span
        s1, e1 = new_span
        if s1 > s0 or e1 < e0:
            return False
        return limit is None or e1 <= max(e0, limit)

    matched_new: dict[int, int] = {}

    def assign(i: int, seen: set[int]) -> bool:
        for j, new_span in enumerate(pool):
            if j in seen or not covers(old_spans[i][0], new_span):
                continue
            seen.add(j)
            if j not in matched_new or assign(matched_new[j], seen):
                matched_new[j] = i
                return True
        return False

    for i, (_, token) in enumerate(old_spans):
        if not assign(i, set()):
            lost.append(token)
    return lost


def _preserve(old: str, new: str, *, review: bool = False,
              extend: bool = False, max_end: float | None = None) -> None:
    lost = Counter(re.findall(r'\\label\{[^}]+\}', old)) - Counter(re.findall(r'\\label\{[^}]+\}', new))
    if lost:
        raise ValueError(f'Edit lost labels or timestamps: {list(lost)}')
    lost_ts = _lost_timestamps(old, new, extend=extend, max_end=max_end)
    if lost_ts:
        raise ValueError(f'Edit lost labels or timestamps: {lost_ts}')
    for pattern in ((REVIEWED,) if review else (TODO, REVIEWED)):
        if Counter(pattern.findall(old)) - Counter(pattern.findall(new)):
            raise ValueError('Edit lost an existing review marker')


def _request(lecture, provider, action, index, model, timeout, prompt, files, conversation=None):
    cwd = lecture.cache / 'text' if action == 'polish' else lecture.media
    cwd.mkdir(parents=True, exist_ok=True)
    result = provider.ask(prompt, cwd=cwd, model=model, conversation=conversation,
                          timeout=timeout, files=files)
    _record(lecture, action, index, model, result)
    # Save the raw answer before parsing so invalid output can be repaired offline.
    atomic(lecture.cache / 'answers' / f'{action}-{index or 0:03d}.txt', result.text)
    return result


def _limit(max_segments: int | None, timeout: int):
    if timeout <= 0 or (max_segments is not None and max_segments <= 0):
        raise ValueError('Timeout and segment limit must be positive')


def _media_bytes(root: Path, files: list[str]) -> int:
    return sum((root / name).stat().st_size for name in files if (root / name).is_file())


def _retryable_runtime(exc: RuntimeError, *, had_conversation: bool) -> bool:
    low = str(exc).lower()
    if any(term in low for term in (
        'quota', 'login', 'unauthenticated', 'unauthorized', 'permission',
        'could not start agy', 'non-read tool', 'unrequested file', 'outside the lecture cache',
    )):
        return False
    if not had_conversation and ('media budget' in low or 'media exceeds limit' in low):
        return False
    return True


def generate(lecture: Lecture, provider: Provider, *, model: str = DEFAULT_MODEL,
             max_segments: int | None = None, compact_threshold: int = 190_000,
             timeout: int = 420, retries: int = 2) -> dict:
    """Continue at the first missing fragment. Resume from disk, not a vendor session ID."""
    _limit(max_segments, timeout)
    if compact_threshold < 0 or retries < 0:
        raise ValueError('Compact threshold and retries must be non-negative')
    written = []
    conversation, context, media_bytes = None, 0, 0
    with lecture.lock():
        bodies = lecture.bodies()
        if bodies:
            lecture.check(bodies, max(bodies))
        for seg in lecture.segments:
            i = seg['index']
            if i in bodies:
                continue
            if len(written) == max_segments:
                break
            lecture.extract(seg)
            files = prompts.materials([seg])
            seg_bytes = _media_bytes(lecture.media, files)
            if conversation and media_bytes + seg_bytes > MEDIA_BUDGET:
                conversation, context, media_bytes = None, 0, 0
            if conversation and compact_threshold and context >= compact_threshold:
                try:
                    compact = provider.compact(cwd=lecture.media, model=model, conversation=conversation, timeout=timeout)
                    _record(lecture, 'compact', i, model, compact)
                    if not compact.compacted:
                        raise RuntimeError('Provider did not confirm a checkpoint')
                    conversation = compact.conversation or conversation
                    media_bytes = 0
                except RuntimeError:
                    # Disk handoff already carries full continuity; fall back to a fresh session.
                    conversation, context, media_bytes = None, 0, 0
            previous, base_prompt = _context(lecture, seg, bodies)
            prompt = base_prompt
            for attempt in range(retries + 1):
                had_conversation = conversation is not None
                try:
                    reply = _request(lecture, provider, 'generate', i, model, timeout, prompt, files, conversation)
                    replacement, text, state = prompts.unpack(reply.text)
                    changes = {i: _body(text)}
                    if replacement is not None:
                        if not previous:
                            raise ValueError('No prior content to revise')
                        j, old = previous
                        changes[j] = _body(replacement)
                        _preserve(old, changes[j], extend=True, max_end=seg['end'])
                    lecture.check(bodies | changes, i)
                    break
                except (RuntimeError, ValueError) as exc:
                    if attempt == retries or (
                        isinstance(exc, RuntimeError) and not _retryable_runtime(exc, had_conversation=had_conversation)
                    ):
                        raise
                    conversation, context, media_bytes = None, 0, 0
                    prompt = (f'{base_prompt}\n\n注意：上次尝试未通过校验（{exc}）。'
                              '请务必用 read_file 逐一读取上方列出的全部待读素材（一张都不能跳过），并严格按标记格式输出合法 LaTeX。')
            lecture.commit(changes, bodies)
            lecture.remember(i, bodies[i], state)
            conversation, context = reply.conversation, reply.context
            media_bytes = (media_bytes + seg_bytes) if conversation else 0
            written.append(i)
        return {'generated': written, **lecture.status()}


def _proof(lecture, bodies, changes, template):
    proposed = bodies | changes
    lecture.check(proposed)
    with TemporaryDirectory(dir=lecture.cache) as tmp:
        render.compile_pdf(lecture.assemble(proposed, template), Path(tmp) / 'proof.pdf')
    lecture.commit(changes, bodies)


def review(lecture: Lecture, provider: Provider, *, indices=None, model: str = REVIEW_MODEL,
           max_segments: int | None = None, timeout: int = 900, note: str = '',
           template: Path | None = None) -> dict:
    """Review marked segments, one verified change at a time. Stop on first failure."""
    _limit(max_segments, timeout)
    changed = []
    with lecture.lock():
        bodies = lecture.bodies()
        lecture.check(bodies)
        if indices is None:
            indices = {item['index'] for item in issues(bodies) if item['kind'] == 'todo'}
        for seg in lecture.select(indices)[:max_segments]:
            i = seg['index']
            nearby = lecture.segments[max(0, i - 2):i + 1]
            for item in nearby:
                lecture.extract(item)
            files = prompts.materials(nearby)
            context = '\n'.join(f"第 {s['index']} 段 {s['range']}：\n{bodies[s['index']]}" for s in nearby)
            prompt = '\n'.join([prompts.RULES, prompts.REVIEW, f'目标：第 {i} 段。附加要求：{note}', context, *files])
            result = _request(lecture, provider, 'review', i, model, timeout, prompt, files)
            body = _body(prompts.reviewed(result.text))
            original = bodies[i]
            _preserve(original, body, review=True, extend=True, max_end=nearby[-1]['end'])
            if TODO.search(body):
                raise ValueError(f'Segment {i} still has unresolved TODOs')
            before = TODO.sub('', original)
            if ''.join(before.split()) == ''.join(body.split()):
                raise ValueError(f'Segment {i}: no substantive review')
            for marker in TODO.findall(original) or ['[manual]']:
                body += f'% LECTURE_REVIEWED: {marker}\n'
            _proof(lecture, bodies, {i: body}, template)
            changed.append(i)
        return {'changed': changed, **lecture.status()}


def polish(lecture: Lecture, provider: Provider, *, model: str = REVIEW_MODEL,
           timeout: int = 900, note: str = '', template: Path | None = None) -> dict:
    """Request a single text-only pass. Never stage or load any media here."""
    _limit(None, timeout)
    with lecture.lock():
        bodies = lecture.bodies()
        lecture.check(bodies)
        prompt = '\n'.join([prompts.POLISH, note, *(f'<!-- SEGMENT {i} -->{b}<!-- END -->' for i, b in bodies.items())])
        result = _request(lecture, provider, 'polish', None, model, timeout, prompt, [])
        changes = {i: _body(text) for i, text in prompts.polished(result.text).items()}
        if changes:
            for i in changes:
                lecture.segment(i)
            old_all = '\n'.join(bodies[i] for i in sorted(changes))
            new_all = '\n'.join(changes[i] for i in sorted(changes))
            _preserve(old_all, new_all)
            if old_all.count(r'\uncertain{') > new_all.count(r'\uncertain{'):
                raise ValueError('polish removed uncertainty markers')
            _proof(lecture, bodies, changes, template)
        return {'changed': sorted(changes), **lecture.status()}
