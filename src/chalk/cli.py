"""Process interface: one JSON result on stdout, diagnostics on stderr."""

import argparse
import json
import sys
from pathlib import Path

from . import Agy, Workspace, doctor, generate, handoff, polish, review, usage
from .pipeline import DEFAULT_MODEL, REVIEW_MODEL


class Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, allow_abbrev=False, **kwargs)

    def error(self, message):
        raise ValueError(message)


def _positive(text):
    n = int(text)
    if n < 1:
        raise ValueError('Expected a positive number')
    return n


def _indices(spec):
    selected = set()
    for group in spec.split(','):
        start, sep, end = group.partition('-')
        low = _positive(start)
        high = _positive(end) if sep else low
        if low > high or high - low > 100_000:
            raise ValueError('Invalid segment range')
        selected.update(range(low, high + 1))
    return sorted(selected)


def parser():
    common = Parser(add_help=False)
    common.add_argument('--root', type=Path, default=argparse.SUPPRESS, help='course directory (default: cwd)')
    common.add_argument('--json', action='store_true', default=argparse.SUPPRESS, help='compact JSON, including errors')
    p = Parser(prog='chalk', parents=[common], description='Local recordings to traceable LaTeX notes. '
               'No model calls except explicit generate/review/polish --allow-upload.')
    commands = p.add_subparsers(dest='command', required=True, metavar='COMMAND')

    def command(name, help_text, *, lecture=True):
        sub = commands.add_parser(name, parents=[common], help=help_text, description=help_text)
        if lecture:
            sub.add_argument('lecture', type=_positive, help='lecture number (1-based)')
        return sub

    command('doctor', 'Locate optional binaries without contacting providers.', lecture=False)
    sub = command('init', 'Initialize a portable course workspace.', lecture=False)
    sub.add_argument('--title', help='course title')
    sub = command('import', 'Register a local recording by SHA-256; no copying or uploading.', lecture=False)
    sub.add_argument('source', type=Path)
    sub.add_argument('--lecture', type=_positive, required=True)
    sub.add_argument('--title', help='override the lecture title')
    sub.add_argument('--chunk-seconds', type=_positive, help='seconds per segment (120)')
    sub.add_argument('--frame-interval', type=_positive, help='seconds between frames (5)')
    sub.add_argument('--crop', help='W:H:X:Y or none (full frame)')
    sub.add_argument('--audio-rate', type=_positive, help='mono WAV sample rate (8000)')
    sub = command('prepare', 'Cache original audio and timestamped frames.')
    selection = sub.add_mutually_exclusive_group()
    selection.add_argument('--segments', type=_indices, help='e.g. 1,3-5 (default: all)')
    selection.add_argument('--preview', action='store_true', help='sample full/cropped frames only')
    sub = command('segment', 'Get media paths, context, prompt and revision for an external agent.')
    sub.add_argument('index', type=_positive)
    sub = command('submit', 'Validate and save a TeX fragment with optional continuity notes.')
    sub.add_argument('index', type=_positive)
    sub.add_argument('file', help='UTF-8 LaTeX body file, or - for stdin')
    sub.add_argument('--state', type=Path, help='UTF-8 handoff text file')
    sub.add_argument('--expected', help='required prior revision when replacing existing content')
    for action, help_text in [('status', 'Show progress and pending counts.'), ('usage', 'Show local model calls and tokens.')]:
        sub = command(action, help_text, lecture=False)
        sub.add_argument('lecture', nargs='?', type=_positive, help='omit to list all lectures')
    command('inspect', 'List segment paths, missing fragments and review issues.')
    sub = command('validate', 'Check structure, references and completeness; exit 1 if invalid.')
    sub.add_argument('index', nargs='?', type=_positive, help='check only the prefix through this segment')
    sub = command('build', 'Export a full lecture to notes/ without a model or recording.', lecture=False)
    where = sub.add_mutually_exclusive_group(required=True)
    where.add_argument('lecture', type=_positive, nargs='?')
    where.add_argument('--all', action='store_true', help='build each lecture independently')
    sub.add_argument('--tex-only', action='store_true', help='skip PDF compilation')
    sub.add_argument('--template', type=Path, help='trusted TeX template with <<TITLE>> and <<BODY>>')
    for action, help_text in [('generate', 'Continue writing from the first missing segment.'),
                              ('review', 'Check TODOs against local audio and frames; precompile edits.'),
                              ('polish', 'Refine structure from the entire text only; precompile edits.')]:
        sub = command(action, help_text)
        sub.add_argument('--allow-upload', required=True, action='store_true',
                         help='authorize transmission to agy for this invocation')
        sub.add_argument('--model', default=DEFAULT_MODEL if action == 'generate' else REVIEW_MODEL,
                         help='agy model (default: %(default)s)')
        sub.add_argument('--timeout', type=_positive, default=420 if action == 'generate' else 900,
                         help='per-turn timeout in seconds (default: %(default)s)')
        if action != 'polish':
            sub.add_argument('--max-segments', type=_positive, help='stop after N new segments (default: all eligible)')
        if action == 'generate':
            sub.add_argument('--compact-threshold', type=int, default=190000, help='active tokens before /compact; 0 disables')
        else:
            sub.add_argument('--note', default='', help='additional editing instructions')
            sub.add_argument('--template', type=Path, help='trusted TeX template for preflight')
        if action == 'review':
            sub.add_argument('--segments', type=_indices, dest='indices', help='explicit indices, e.g. 1,3-5 (default: TODOs)')
    return p


_ERRORS = (ValueError, RuntimeError, OSError, KeyError)


def dispatch(options):
    action = options.pop('command')
    root = options.pop('root', Path.cwd())
    options.pop('json', None)
    if action == 'doctor':
        return doctor()
    if action == 'init':
        ws = Workspace.init(root, **options)
        return {'root': str(ws.root), **ws.config}
    ws = Workspace(root)
    number = options.pop('lecture')
    if action == 'import':
        return ws.import_video(number=number, **options).status()
    if action in ('status', 'usage'):
        show = usage if action == 'usage' else lambda item: item.status()
        if number is None:
            return {'lectures': [show(ws.lecture(n)) for n in ws.numbers()]}
        return show(ws.lecture(number))
    if action == 'build' and options.pop('all'):
        builds, failures = {}, {}
        for n in ws.numbers():
            try:
                builds[n] = ws.lecture(n).build(**options)
            except _ERRORS as exc:
                failures[n] = str(exc)
        return {'built': builds, 'failures': failures}
    lecture = ws.lecture(number)
    if action == 'inspect':
        return lecture.status(detail=True)
    if action == 'prepare':
        return lecture.prepare(options['segments'], preview=options['preview'])
    if action == 'segment':
        return handoff(lecture, **options)
    if action == 'submit':
        file = options.pop('file')
        state = options.pop('state')
        body = sys.stdin.read() if file == '-' else Path(file).read_text(encoding='utf-8')
        return lecture.submit(body=body, state=state.read_text(encoding='utf-8') if state else '', **options)
    if action == 'validate':
        return lecture.validate(**options)
    if action == 'build':
        return lecture.build(**options)
    if not options.pop('allow_upload'):
        raise ValueError('Model use requires --allow-upload')
    return {'generate': generate, 'review': review, 'polish': polish}[action](lecture, Agy(), **options)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    compact = '--json' in argv
    try:
        result = dispatch(vars(parser().parse_args(argv)))
    except _ERRORS as exc:
        message = {'error': str(exc), 'type': type(exc).__name__}
        print(json.dumps(message, ensure_ascii=False) if compact else f'error: {exc}', file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=None if compact else 2))
    return int(result.get('valid') is False or bool(result.get('failures')))
