"""Course manifests and LaTeX are portable. Source bindings and caches never are."""

import fcntl
import hashlib
import json
import re
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path

from . import media, render


def atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode='w', encoding='utf-8') as f:
        tmp = Path(f.name)
        try:
            f.write(text)
            f.flush()
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def save(path: Path, data) -> None:
    atomic(path, json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + '\n')


def load(path: Path) -> dict:
    data = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(data, dict):
        raise ValueError(f'Expected a JSON object: {path}')
    return data


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _number(n: int) -> str:
    if type(n) is not int or n < 1:
        raise ValueError('Lecture and segment numbers start at 1')
    return f'{n:03d}'


def _time(t: float) -> str:
    h, remainder = divmod(round(t), 3600)
    m, s = divmod(remainder, 60)
    return f'{h:02d}:{m:02d}:{s:02d}'


@contextmanager
def _exclusive(cache: Path):
    cache.mkdir(parents=True, exist_ok=True)
    with (cache / 'lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError(f'Another writer is active: {cache}') from None
        yield


def _identity(source: Path) -> dict:
    stat = source.stat()
    return {'path': str(source), 'size': stat.st_size, 'mtime_ns': stat.st_mtime_ns}


class Workspace:
    def __init__(self, root: str | Path = '.'):
        self.root = Path(root).expanduser().resolve()
        config = self.root / 'chalk.json'
        if not config.is_file():
            raise ValueError(f'Run chalk init in {self.root} first')
        self.config = load(config)
        if self.config.get('version') != 1:
            raise ValueError('Unsupported workspace version')

    @classmethod
    def init(cls, root: str | Path = '.', *, title: str | None = None) -> 'Workspace':
        root = Path(root).expanduser().resolve()
        root.mkdir(parents=True, exist_ok=True)
        config = root / 'chalk.json'
        if not config.exists():
            save(config, {'version': 1, 'title': title or root.name})
        elif title and load(config).get('title') != title:
            raise ValueError('Workspace already initialized with a different title')
        ignore = root / '.gitignore'
        old = ignore.read_text(encoding='utf-8') if ignore.exists() else ''
        missing = [p for p in ('/.chalk/', '/notes/') if p not in old.splitlines()]
        if missing:
            atomic(ignore, old + ('\n' if old and not old.endswith('\n') else '') + '\n'.join(missing) + '\n')
        return cls(root)

    def numbers(self) -> list[int]:
        return sorted(int(p.parent.name) for p in (self.root / 'lectures').glob('*/lecture.json')
                      if p.parent.name.isdecimal() and p.parent.name == f'{int(p.parent.name):03d}')

    def lecture(self, number: int) -> 'Lecture':
        return Lecture(self, number)

    def import_video(self, source: str | Path, number: int, *, title: str | None = None,
                     chunk_seconds: int | None = None, frame_interval: int | None = None,
                     crop: str | None = None, audio_rate: int | None = None) -> 'Lecture':
        """Bind in place. A collaborator can rebind identical bytes at any local path."""
        key = _number(number)
        source = Path(source).expanduser().resolve(strict=True)
        if source.is_relative_to(self.root / 'lectures'):
            raise ValueError('Keep recordings outside the shareable lectures/ directory')
        if not source.is_file():
            raise ValueError('Expected a local recording file')
        cache = self.root / '.chalk' / key
        manifest = self.root / 'lectures' / key / 'lecture.json'
        options = {k: v for k, v in dict(title=title, chunk_seconds=chunk_seconds,
                   frame_interval=frame_interval, crop=crop, audio_rate=audio_rate).items() if v is not None}
        with _exclusive(cache):
            identity = _identity(source)
            old = load(manifest) if manifest.exists() else None
            if old and any(old[k] != v for k, v in options.items()):
                raise ValueError('Lecture already exists with different settings; use a new number')
            binding = cache / 'source.json'
            if old and binding.exists() and load(binding) == dict(identity, sha256=old['sha256']):
                return self.lecture(number)
            with source.open('rb') as f:
                sha = hashlib.file_digest(f, 'sha256').hexdigest()
            if old:
                if old['sha256'] != sha:
                    raise ValueError('Recording does not match the lecture fingerprint')
            else:
                info = media.probe(source)
                entry = {'version': 1, 'sha256': sha, 'title': f"{self.config['title']} · 第 {number} 讲",
                         'duration': info['duration'], 'width': info['width'], 'height': info['height'],
                         'chunk_seconds': 120, 'frame_interval': 5, 'crop': None, 'audio_rate': 8000,
                         **options}
                _segments(entry)
                if identity != _identity(source):
                    raise ValueError('Recording changed while being imported')
                save(manifest, entry)
            save(binding, dict(identity, sha256=sha))
        return self.lecture(number)


def _segments(meta: dict) -> list[dict]:
    segments = media.plan(meta, chunk_seconds=meta['chunk_seconds'], frame_interval=meta['frame_interval'],
                          crop=meta['crop'], audio_rate=meta['audio_rate'])
    for seg in segments:
        seg['range'] = f"{_time(seg['start'])}--{_time(seg['end'])}"
    return segments


TODO = re.compile(r'(?m)^[ \t]*%[ \t]*LECTURE_TODO:[ \t]*(.*)$')
REVIEWED = re.compile(r'(?m)^[ \t]*%[ \t]*LECTURE_REVIEWED:[ \t]*(.*)$')


def issues(bodies: dict[int, str]) -> list[dict]:
    result = []
    for index, body in sorted(bodies.items()):
        for line_no, line in enumerate(body.splitlines(), 1):
            match = TODO.match(line)
            if match:
                result.append(dict(index=index, line=line_no, kind='todo', text=match[1]))
            elif not line.lstrip().startswith('%') and r'\uncertain{' in line:
                result.append(dict(index=index, line=line_no, kind='uncertain', text=line.strip()))
    return result


class Lecture:
    def __init__(self, workspace: Workspace, number: int):
        self.workspace = workspace
        self.number = number
        self.key = _number(number)
        self.path = workspace.root / 'lectures' / self.key
        self.cache = workspace.root / '.chalk' / self.key
        self.meta = load(self.path / 'lecture.json')
        if self.meta.get('version') != 1:
            raise ValueError('Unsupported lecture version')
        self.segments = _segments(self.meta)
        self.media = self.cache / 'media' / digest(json.dumps(self.meta, sort_keys=True))[:16]

    def lock(self):
        return _exclusive(self.cache)

    def segment(self, index: int) -> dict:
        _number(index)
        if index > len(self.segments):
            raise ValueError(f'No segment {index}; lecture has {len(self.segments)} segments')
        return self.segments[index - 1]

    def select(self, indices=None) -> list[dict]:
        if indices is None:
            return self.segments
        return [self.segment(i) for i in sorted(set(indices))]

    def body_path(self, index: int) -> Path:
        return self.path / f'{_number(index)}.tex'

    def source(self) -> Path:
        binding = self.cache / 'source.json'
        if not binding.exists():
            raise ValueError(f'Bind local media with chalk import VIDEO --lecture {self.number}')
        data = load(binding)
        path = Path(data['path'])
        if not path.is_file() or data != dict(_identity(path), sha256=self.meta['sha256']):
            raise ValueError('Recording changed or moved; re-import to verify the fingerprint')
        return path

    def extract(self, seg: dict) -> None:
        media.extract(self.source(), self.media, seg, crop=self.meta['crop'], audio_rate=self.meta['audio_rate'])

    def prepare(self, indices=None, *, preview: bool = False) -> dict:
        with self.lock():
            if preview:
                return {'preview': media.preview(self.source(), self.cache / 'preview', crop=self.meta['crop'])}
            selected = self.select(indices)
            for seg in selected:
                self.extract(seg)
            return {'root': str(self.media), 'prepared': [s['index'] for s in selected]}

    def bodies(self) -> dict[int, str]:
        return {i: p.read_text(encoding='utf-8') for i in range(1, len(self.segments) + 1)
                if (p := self.body_path(i)).is_file()}

    def status(self, *, detail: bool = False) -> dict:
        bodies = self.bodies()
        pending = issues(bodies)
        missing = [s['index'] for s in self.segments if s['index'] not in bodies]
        result = dict(lecture=self.number, title=self.meta['title'], total=len(self.segments),
                      written=len(bodies), next=missing[0] if missing else None, pending=len(pending),
                      reviewed=sum(len(REVIEWED.findall(b)) for b in bodies.values()))
        if detail:
            result.update(metadata=self.meta, missing=missing, issues=pending,
                          segments=[dict(index=s['index'], range=s['range'], body=str(self.body_path(s['index'])))
                                    for s in self.segments])
        return result

    def parts(self, bodies: dict[int, str]):
        return [(i, self.segment(i)['range'], body) for i, body in sorted(bodies.items())]

    def validate(self, index: int | None = None, *, bodies: dict[int, str] | None = None) -> dict:
        if index is not None:
            self.segment(index)
        if bodies is None:
            bodies = self.bodies()
        end = index or len(self.segments)
        prefix = {i: b for i, b in bodies.items() if i <= end}
        missing = [i for i in range(1, end + 1) if not prefix.get(i, '').strip()]
        errors = [f'Missing or empty segments: {missing}'] if missing else []
        errors.extend(render.validate(self.parts(prefix), complete=end == len(self.segments)))
        return {'valid': not errors, 'errors': errors, 'issues': issues(prefix)}

    def check(self, bodies: dict[int, str], index=None) -> None:
        errors = self.validate(index, bodies=bodies)['errors']
        if errors:
            raise ValueError('; '.join(errors))

    def commit(self, changes: dict[int, str], bodies: dict[int, str]) -> None:
        """Caller holds the lecture lock; reject stale snapshots and back up edits."""
        paths = {i: self.body_path(i) for i in changes}
        for i, path in paths.items():
            self.segment(i)
            current = path.read_text(encoding='utf-8') if path.is_file() else None
            if current != bodies.get(i):
                raise RuntimeError(f'Segment {i} changed while editing; reload it first')
            if current is not None and current != changes[i]:
                atomic(self.cache / 'backups' / f'{i:03d}-{digest(current)}.tex', current)
        written = []
        try:
            for i, path in paths.items():
                atomic(path, changes[i])
                written.append(i)
        except OSError:
            for i in written:
                if i in bodies:
                    atomic(paths[i], bodies[i])
                else:
                    paths[i].unlink(missing_ok=True)
            raise
        bodies.update(changes)

    def submit(self, index: int, body: str, *, state: str = '', expected: str | None = None) -> dict:
        """Submit a hand-written fragment; overwrites require its current revision."""
        self.segment(index)
        if not body.strip():
            raise ValueError('An empty fragment is not a break; use a LaTeX comment for a break')
        if '<!--' in body or '```' in body:
            raise ValueError('Submit only the LaTeX body; put the handoff in --state')
        with self.lock():
            bodies = self.bodies()
            old = bodies.get(index)
            body = body.strip() + '\n'
            if old != body:
                if (digest(old) if old is not None else None) != expected:
                    raise ValueError('Revision mismatch; inspect segment and pass its current revision')
                self.check(bodies | {index: body}, max([index, *bodies]))
                self.commit({index: body}, bodies)
            if state:
                self.remember(index, body, state)
            return {'index': index, 'revision': digest(body), 'body': str(self.body_path(index))}

    def remember(self, index: int, body: str, state: str) -> None:
        save(self.cache / 'state' / f'{index:03d}.json', {'revision': digest(body), 'text': state})

    def recall(self, index: int, body: str) -> str:
        path = self.cache / 'state' / f'{index:03d}.json'
        if path.exists():
            state = load(path)
            if state['revision'] == digest(body):
                return state['text']
        return ''

    def assemble(self, bodies, template=None):
        return render.assemble(self.meta['title'], self.parts(bodies), template=template)

    def build(self, *, tex_only: bool = False, template: Path | None = None) -> dict:
        with self.lock():
            bodies = self.bodies()
            self.check(bodies)
            tex = self.assemble(bodies, template)
            dest = self.workspace.root / 'notes' / self.key
            dest.parent.mkdir(exist_ok=True)
            result = {'tex': str(dest.with_suffix('.tex')), 'pending': len(issues(bodies))}
            if not tex_only:
                pdf = dest.with_suffix('.pdf')
                render.compile_pdf(tex, pdf)
                result['pdf'] = str(pdf)
            atomic(dest.with_suffix('.tex'), tex)
            return result


def doctor() -> dict:
    return {'ffmpeg': shutil.which('ffmpeg'), 'ffprobe': shutil.which('ffprobe'),
            'tex': render.engine(), 'agy': shutil.which('agy')}
