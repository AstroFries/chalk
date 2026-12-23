"""Orchestration. A provider is injected explicitly; importing Chalk never contacts one."""

import json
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


def _preserve(old: str, new: str, *, review: bool = False) -> None:
    for pattern in (r'\\label\{[^}]+\}', r'\\ts\{[^}]+\}'):
        lost = Counter(re.findall(pattern, old)) - Counter(re.findall(pattern, new))
        if lost:
            raise ValueError(f'Edit lost labels or timestamps: {list(lost)}')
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


def generate(lecture: Lecture, provider: Provider, *, model: str = DEFAULT_MODEL,
             max_segments: int | None = None, compact_threshold: int = 190_000,
             timeout: int = 420) -> dict:
    """Continue at the first missing fragment. Resume from disk, not a vendor session ID."""
    _limit(max_segments, timeout)
    if compact_threshold < 0:
        raise ValueError('Compact threshold must be non-negative')
    written = []
    conversation, context = None, 0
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
            if conversation and compact_threshold and context >= compact_threshold:
                compact = provider.compact(cwd=lecture.media, model=model, conversation=conversation, timeout=timeout)
                _record(lecture, 'compact', i, model, compact)
                if not compact.compacted:
                    raise RuntimeError('Provider did not confirm a checkpoint')
                conversation = compact.conversation or conversation
            previous, prompt = _context(lecture, seg, bodies)
            reply = _request(lecture, provider, 'generate', i, model, timeout, prompt,
                             prompts.materials([seg]), conversation)
            replacement, text, state = prompts.unpack(reply.text)
            changes = {i: _body(text)}
            if replacement is not None:
                if not previous:
                    raise ValueError('No prior content to revise')
                j, old = previous
                changes[j] = _body(replacement)
                _preserve(old, changes[j])
            lecture.check(bodies | changes, i)
            lecture.commit(changes, bodies)
            lecture.remember(i, bodies[i], state)
            conversation, context = reply.conversation, reply.context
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
            _preserve(original, body, review=True)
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
        for i, text in changes.items():
            lecture.segment(i)
            _preserve(bodies[i], text)
            if bodies[i].count(r'\uncertain{') > text.count(r'\uncertain{'):
                raise ValueError(f'Segment {i}: polish removed uncertainty markers')
        if changes:
            _proof(lecture, bodies, changes, template)
        return {'changed': sorted(changes), **lecture.status()}
