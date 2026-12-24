import json
import shutil
import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path

from chalk import Workspace, generate, handoff, polish
from chalk import media, prompts, render
from chalk.agy import Reply, _parse
from chalk.pipeline import _preserve


class Contracts(unittest.TestCase):
    def test_tail_and_crop(self):
        meta = dict(width=640, height=360, duration=122.25)
        first, last = media.plan(meta)
        self.assertEqual([f['seconds'] for f in first['frames']], list(range(0, 120, 5)))
        self.assertEqual((last['start'], last['end'], last['frames'][0]['seconds']), (120, 122.25, 120))
        with self.assertRaises(ValueError):
            media.plan(meta, crop='600:360:50:0')
        with self.assertRaises(ValueError):
            media.plan(meta, frame_interval=0)

    def test_cross_segment_lists_and_refs(self):
        parts = [(1, '', r'\begin{enumerate}\item A \eqref{eq:y}'),
                 (2, '', r'\item B \label{eq:y}\end{enumerate}')]
        self.assertEqual(render.validate(parts), [])
        self.assertEqual(render.validate(parts[:1], complete=False), [])
        errors = render.validate([(1, '', parts[0][2] + r'\end{enumerate}'), parts[1]])
        self.assertTrue(any('orphan' in e and '2' in e for e in errors))
        self.assertTrue(any('missing reference' in e for e in render.validate(parts[:1])))
        self.assertTrue(any('forbidden' in e for e in render.validate([(1, '', r'\input{secrets}')])) )

    def test_protocol_requires_continuity(self):
        response = '<!-- TEX_START -->$x$<!-- TEX_END -->'
        with self.assertRaises(ValueError):
            prompts.unpack(response)
        previous = '<!-- REPLACE_PREV_START -->$y$<!-- REPLACE_PREV_END -->'
        state = '<!-- STATE_START -->next: $z$<!-- STATE_END -->'
        self.assertEqual(prompts.unpack(previous + response + state), ('$y$', '$x$', 'next: $z$'))
        with self.assertRaises(ValueError):
            prompts.polished('<!-- SEGMENT 2 -->a<!-- END --><!-- SEGMENT 2 -->b<!-- END -->')

    def test_same_basename_is_not_read_evidence(self):
        root = Path.cwd()
        event = {'event': 'step_update', 'step_update': {'step_type': 'tool', 'state': 'DONE',
                 'tool_name': 'read_file', 'tool_info': {'parameters': {'Path': '001/audio.wav'}}}}
        result = {'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'valid'}}
        stream = '\n'.join(map(json.dumps, (event, result))).encode()
        self.assertEqual(_parse(stream, root, {root / '001/audio.wav'}, False).text, 'valid')
        with self.assertRaisesRegex(RuntimeError, 'skipped'):
            _parse(stream, root, {root / '001/audio.wav', root / '002/audio.wav'}, False)
        with self.assertRaisesRegex(RuntimeError, 'checkpoint'):
            _parse(stream, root, {root / '001/audio.wav'}, True)

    def test_upload_requires_opt_in(self):
        with tempfile.TemporaryDirectory() as folder:
            for action in ('generate', 'review', 'polish'):
                proc = subprocess.run([sys.executable, '-m', 'chalk', action, '1', '--json'],
                                      cwd=folder, capture_output=True, text=True)
                self.assertEqual(proc.returncode, 2)
                self.assertIn('--allow-upload', json.loads(proc.stderr)['error'])
                self.assertEqual(proc.stdout, '')

    def test_preserve_timestamps(self):
        # Cross-segment merge can extend a timestamp range, expand a point, or switch MM:SS <-> HH:MM:SS.
        _preserve(r'\ts{01:09--02:00} A', r'\ts{01:09--02:25} A+', extend=True, max_end=240)
        _preserve(r'\ts{01:55} A', r'\ts{01:55--02:25} A+', extend=True, max_end=240)
        _preserve(r'\ts{59:10--60:00} A', r'\ts{00:59:10--01:00:35} A+', extend=True, max_end=3720)
        # Bipartite 1-to-1 matching handles nested ranges regardless of order.
        _preserve(r'\ts{03:35--04:00} B \ts{02:25--04:00} A',
                  r'\ts{02:25--04:20} A \ts{03:35--04:20} B', extend=True, max_end=360)
        # Polish (extend=False) allows identical seconds across formats but rejects range changes.
        _preserve(r'\ts{01:09--02:00} A', r'\ts{00:01:09--00:02:00} A')
        with self.assertRaisesRegex(ValueError, 'timestamps'):
            _preserve(r'\ts{01:09--02:00} A', r'\ts{01:09--02:25} A+')
        # Collapsing two timestamps into one wider range must still fail.
        with self.assertRaisesRegex(ValueError, 'timestamps'):
            _preserve(r'\ts{00:10--01:00} A \ts{01:00--02:00} B',
                      r'\ts{00:10--02:25} AB', extend=True, max_end=240)
        # Shrinking, moving start later, or extending far beyond the current segment must fail.
        for bad in (r'\ts{01:09--01:50} A', r'\ts{01:15--02:25} A', r'\ts{01:09--30:00} A'):
            with self.assertRaisesRegex(ValueError, 'timestamps'):
                _preserve(r'\ts{01:09--02:00} A', bad, extend=True, max_end=240)
        # Non-clock tokens fall back to exact matching.
        _preserve(r'\ts{intro} A', r'\ts{intro} A', extend=True, max_end=240)
        with self.assertRaisesRegex(ValueError, 'timestamps'):
            _preserve(r'\ts{intro} A', r'\ts{intro-2} A', extend=True, max_end=240)

    def test_generate_replace_prev_allows_extended_timestamp(self):
        with tempfile.TemporaryDirectory() as folder:
            ws = Workspace.init(Path(folder) / 'course', title='测试')
            manifest = ws.root / 'lectures' / '001' / 'lecture.json'
            manifest.parent.mkdir(parents=True, exist_ok=True)
            manifest.write_text(json.dumps({
                'version': 1, 'sha256': '0' * 64, 'title': '测试 · 第 1 讲',
                'duration': 240.0, 'width': 640, 'height': 360,
                'chunk_seconds': 120, 'frame_interval': 60, 'crop': None, 'audio_rate': 8000,
            }), encoding='utf-8')
            lecture = ws.lecture(1)
            lecture.extract = lambda seg: None
            replies = iter([
                '<!-- TEX_START -->\\ts{01:09--02:00} 第一段。<!-- TEX_END -->'
                '<!-- STATE_START -->未完<!-- STATE_END -->',
                '<!-- REPLACE_PREV_START -->\\ts{01:09--02:25} 第一段补完。<!-- REPLACE_PREV_END -->'
                '<!-- TEX_START -->\\ts{02:25--04:00} 第二段。<!-- TEX_END -->'
                '<!-- STATE_START -->完成<!-- STATE_END -->',
            ])

            class FakeProvider:
                def ask(self, prompt, *, cwd, model, conversation, timeout, files):
                    return Reply(next(replies), 'conv-1', {'input_tokens': 10}, 10)

                def compact(self, *, cwd, model, conversation, timeout):
                    raise AssertionError('unexpected compact')

            result = generate(lecture, FakeProvider())
            self.assertEqual(result['generated'], [1, 2])
            self.assertIn(r'\ts{01:09--02:25}', lecture.body_path(1).read_text(encoding='utf-8'))

    def test_generate_falls_back_to_fresh_conversation_when_compact_fails(self):
        with tempfile.TemporaryDirectory() as folder:
            ws = Workspace.init(Path(folder) / 'course', title='测试')
            manifest = ws.root / 'lectures' / '001' / 'lecture.json'
            manifest.parent.mkdir(parents=True, exist_ok=True)
            manifest.write_text(json.dumps({
                'version': 1, 'sha256': '0' * 64, 'title': '测试 · 第 1 讲',
                'duration': 240.0, 'width': 640, 'height': 360,
                'chunk_seconds': 120, 'frame_interval': 60, 'crop': None, 'audio_rate': 8000,
            }), encoding='utf-8')
            lecture = ws.lecture(1)
            lecture.extract = lambda seg: None
            seen_conversations = []
            replies = iter([
                '<!-- TEX_START -->\\ts{00:01--02:00} 第一段。<!-- TEX_END --><!-- STATE_START -->s1<!-- STATE_END -->',
                '<!-- TEX_START -->\\ts{02:00--04:00} 第二段。<!-- TEX_END --><!-- STATE_START -->s2<!-- STATE_END -->',
            ])

            class FailingCompactProvider:
                def ask(self, prompt, *, cwd, model, conversation, timeout, files):
                    seen_conversations.append(conversation)
                    return Reply(next(replies), 'conv-1', {'input_tokens': 10}, 200_000)

                def compact(self, *, cwd, model, conversation, timeout):
                    raise RuntimeError('agy exited with status 3')

            result = generate(lecture, FailingCompactProvider(), compact_threshold=190_000)
            self.assertEqual(result['generated'], [1, 2])
            self.assertEqual(seen_conversations, [None, None])

    def test_generate_rotates_session_on_media_budget(self):
        with tempfile.TemporaryDirectory() as folder:
            ws = Workspace.init(Path(folder) / 'course', title='测试')
            manifest = ws.root / 'lectures' / '001' / 'lecture.json'
            manifest.parent.mkdir(parents=True, exist_ok=True)
            manifest.write_text(json.dumps({
                'version': 1, 'sha256': '0' * 64, 'title': '测试 · 第 1 讲',
                'duration': 360.0, 'width': 640, 'height': 360,
                'chunk_seconds': 120, 'frame_interval': 120, 'crop': None, 'audio_rate': 8000,
            }), encoding='utf-8')
            lecture = ws.lecture(1)
            for seg in lecture.segments:
                audio = lecture.media / seg['audio']
                audio.parent.mkdir(parents=True, exist_ok=True)
                audio.write_bytes(b'\0' * (8 * 1024 * 1024))
            lecture.extract = lambda seg: None
            seen_conversations = []
            replies = iter([
                '<!-- TEX_START -->\\ts{00:01--02:00} 一。<!-- TEX_END --><!-- STATE_START -->s1<!-- STATE_END -->',
                '<!-- TEX_START -->\\ts{02:00--04:00} 二。<!-- TEX_END --><!-- STATE_START -->s2<!-- STATE_END -->',
                '<!-- TEX_START -->\\ts{04:00--06:00} 三。<!-- TEX_END --><!-- STATE_START -->s3<!-- STATE_END -->',
            ])

            class MediaLimitProvider:
                def __init__(self):
                    self.tripped = False

                def ask(self, prompt, *, cwd, model, conversation, timeout, files):
                    seen_conversations.append(conversation)
                    if len(seen_conversations) == 2 and conversation is not None and not self.tripped:
                        self.tripped = True
                        raise RuntimeError('agy exited with status 3: request inline media budget exceeded')
                    return Reply(next(replies), f'conv-{len(seen_conversations)}', {'input_tokens': 10}, 10)

                def compact(self, *, cwd, model, conversation, timeout):
                    raise AssertionError('unexpected compact')

            result = generate(lecture, MediaLimitProvider())
            self.assertEqual(result['generated'], [1, 2, 3])
            # Seg 1: None (8 MiB); Seg 2: 16 MiB > 15 MiB -> rotated to None; Seg 3: 16 MiB > 15 MiB -> rotated to None.
            self.assertEqual(seen_conversations, [None, None, None])

            # Also verify reactive retry when a reused conversation hits inline media budget exceeded.
            ws2 = Workspace.init(Path(folder) / 'course2', title='测试2')
            m2 = ws2.root / 'lectures' / '001' / 'lecture.json'
            m2.parent.mkdir(parents=True, exist_ok=True)
            m2.write_text(manifest.read_text(encoding='utf-8'), encoding='utf-8')
            lec2 = ws2.lecture(1)
            lec2.extract = lambda seg: None
            seen2 = []
            replies2 = iter([
                '<!-- TEX_START -->\\ts{00:01--02:00} 一。<!-- TEX_END --><!-- STATE_START -->s1<!-- STATE_END -->',
                '<!-- TEX_START -->\\ts{02:00--04:00} 二。<!-- TEX_END --><!-- STATE_START -->s2<!-- STATE_END -->',
                '<!-- TEX_START -->\\ts{04:00--06:00} 三。<!-- TEX_END --><!-- STATE_START -->s3<!-- STATE_END -->',
            ])

            class RetryProvider:
                def __init__(self):
                    self.failed_once = False

                def ask(self, prompt, *, cwd, model, conversation, timeout, files):
                    seen2.append(conversation)
                    if conversation is not None and not self.failed_once:
                        self.failed_once = True
                        raise RuntimeError('agy exited with status 3: request inline media budget exceeded')
                    return Reply(next(replies2), 'conv-a', {'input_tokens': 10}, 10)

                def compact(self, *, cwd, model, conversation, timeout):
                    raise AssertionError('unexpected compact')

            self.assertEqual(generate(lec2, RetryProvider())['generated'], [1, 2, 3])
            self.assertEqual(seen2, [None, 'conv-a', None, 'conv-a'])

    def test_generate_retries_skipped_media_and_stops_on_quota(self):
        with tempfile.TemporaryDirectory() as folder:
            ws = Workspace.init(Path(folder) / 'course', title='测试')
            manifest = ws.root / 'lectures' / '001' / 'lecture.json'
            manifest.parent.mkdir(parents=True, exist_ok=True)
            manifest.write_text(json.dumps({
                'version': 1, 'sha256': '0' * 64, 'title': '测试 · 第 1 讲',
                'duration': 120.0, 'width': 640, 'height': 360,
                'chunk_seconds': 120, 'frame_interval': 120, 'crop': None, 'audio_rate': 8000,
            }), encoding='utf-8')
            lecture = ws.lecture(1)
            lecture.extract = lambda seg: None
            prompts_seen = []

            class FlakyProvider:
                def ask(self, prompt, *, cwd, model, conversation, timeout, files):
                    prompts_seen.append(prompt)
                    if len(prompts_seen) == 1:
                        raise RuntimeError('agy skipped 11 required media file(s)')
                    return Reply('<!-- TEX_START -->\\ts{00:01--02:00} 好。<!-- TEX_END -->'
                                 '<!-- STATE_START -->ok<!-- STATE_END -->', 'c1', {'input_tokens': 10}, 10)

                def compact(self, *, cwd, model, conversation, timeout):
                    raise AssertionError('unexpected compact')

            self.assertEqual(generate(lecture, FlakyProvider())['generated'], [1])
            self.assertEqual(len(prompts_seen), 2)
            self.assertIn('skipped 11 required media', prompts_seen[1])

            ws2 = Workspace.init(Path(folder) / 'course2', title='测试2')
            m2 = ws2.root / 'lectures' / '001' / 'lecture.json'
            m2.parent.mkdir(parents=True, exist_ok=True)
            m2.write_text(manifest.read_text(encoding='utf-8'), encoding='utf-8')
            lec2 = ws2.lecture(1)
            lec2.extract = lambda seg: None
            calls = 0

            class QuotaProvider:
                def ask(self, prompt, *, cwd, model, conversation, timeout, files):
                    nonlocal calls
                    calls += 1
                    raise RuntimeError('agy exited with status 3: quota exceeded')

                def compact(self, *, cwd, model, conversation, timeout):
                    raise AssertionError('unexpected compact')

            with self.assertRaisesRegex(RuntimeError, 'quota'):
                generate(lec2, QuotaProvider())
            self.assertEqual(calls, 1)

    def test_polish_allows_cross_segment_timestamp_move(self):
        with tempfile.TemporaryDirectory() as folder:
            ws = Workspace.init(Path(folder) / 'course', title='测试')
            manifest = ws.root / 'lectures' / '001' / 'lecture.json'
            manifest.parent.mkdir(parents=True, exist_ok=True)
            manifest.write_text(json.dumps({
                'version': 1, 'sha256': '0' * 64, 'title': '测试 · 第 1 讲',
                'duration': 240.0, 'width': 640, 'height': 360,
                'chunk_seconds': 120, 'frame_interval': 120, 'crop': None, 'audio_rate': 8000,
            }), encoding='utf-8')
            lec = ws.lecture(1)
            lec.commit({
                1: r'\ts{00:01--02:00} A.' + '\n',
                2: r'\ts{02:00--02:30} B. \ts{02:30--04:00} C.' + '\n',
            }, {})

            class PolishProvider:
                def ask(self, prompt, *, cwd, model, conversation, timeout, files):
                    return Reply(
                        '<!-- SEGMENT 1 -->\\ts{00:01--02:00} A. \\ts{02:00--02:30} B.<!-- END -->\n'
                        '<!-- SEGMENT 2 -->\\ts{02:30--04:00} C.<!-- END -->',
                        'c-pol', {'input_tokens': 50, 'output_tokens': 20}, 70,
                    )

                def compact(self, *, cwd, model, conversation, timeout):
                    raise AssertionError('unexpected compact')

            import chalk.pipeline as cp
            orig_proof = cp._proof
            cp._proof = lambda l, b, c, t: (l.check(b | c), l.commit(c, b))
            try:
                res = polish(lec, PolishProvider())
            finally:
                cp._proof = orig_proof
            self.assertEqual(res['changed'], [1, 2])


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'requires ffmpeg and ffprobe')
class OfflineLecture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.video = self.root / 'test clip.mp4'
        subprocess.run(['ffmpeg', '-loglevel', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=320x200:rate=10',
                        '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=8000', '-t', '3.4',
                        '-c:v', 'mpeg4', '-c:a', 'aac', str(self.video)], check=True)
        self.ws = Workspace.init(self.root / 'course', title='力学 & 波_1')
        self.lecture = self.ws.import_video(self.video, 1, chunk_seconds=3, frame_interval=1, crop='300:160:10:10')

    def test_cache_resume_and_rebind(self):
        clip = handoff(self.lecture, 1)
        audio = Path(clip['root']) / clip['audio']
        with wave.open(str(audio)) as wav:
            self.assertAlmostEqual(wav.getnframes() / wav.getframerate(), 3, delta=0.05)
        old = audio.stat().st_mtime_ns
        lost = Path(clip['root']) / clip['frames'][1]['path']
        lost.unlink()
        self.lecture.prepare()
        self.assertGreater(lost.stat().st_size, 200)
        self.assertEqual(audio.stat().st_mtime_ns, old)
        self.assertTrue((self.lecture.media / self.lecture.segment(2)['audio']).is_file())
        new_path = self.video.rename(self.root / 'renamed.mp4')
        with self.assertRaises(ValueError):
            self.lecture.source()
        self.assertEqual(self.ws.import_video(new_path, 1).source(), new_path)
        with new_path.open('ab') as f:
            f.write(b'changed')
        with self.assertRaisesRegex(ValueError, 'fingerprint'):
            self.ws.import_video(new_path, 1)

    def test_missing_body_stale_edit_and_portable_build(self):
        with self.assertRaisesRegex(ValueError, 'Missing'):
            self.lecture.build(tex_only=True)
        initial = self.lecture.submit(1, r'\section{波}\begin{enumerate}\item A', state='未闭列表')
        self.assertEqual(self.ws.lecture(1).status()['next'], 2)
        self.assertIn('未闭列表', handoff(self.lecture, 2)['prompt'])
        with self.assertRaisesRegex(ValueError, 'Revision'):
            self.lecture.submit(1, 'conflicting text')
        self.lecture.submit(2, '\\item B\\end{enumerate}\n% LECTURE_TODO: [图示] 波形')
        with self.assertRaisesRegex(ValueError, 'orphan'):
            self.lecture.submit(1, 'lost list', expected=initial['revision'])
        self.assertEqual(self.lecture.status()['pending'], 1)
        clone = self.root / 'clone'
        shutil.copytree(self.ws.root, clone, ignore=shutil.ignore_patterns('.chalk', 'notes'))
        other = Workspace(clone).lecture(1)
        output = Path(other.build(tex_only=True)['tex']).read_text(encoding='utf-8')
        self.assertIn(r'\begin{enumerate}', output)
        self.assertNotIn(str(self.root), output)
        self.assertNotIn(str(self.video), (other.path / 'lecture.json').read_text(encoding='utf-8'))

    def test_pdf_keeps_last_success(self):
        if not render.engine():
            self.skipTest('requires Chinese TeX')
        self.lecture.submit(1, r'\section{运动}\begin{example}{速度}{ex:v}\ts{00:01} $v=1$.\end{example}')
        self.lecture.submit(2, r'\begin{note}[title={老师提示}]参考例~\ref{ex:v}。\end{note}')
        pdf = Path(self.lecture.build()['pdf'])
        data = pdf.read_bytes()
        self.assertTrue(data.startswith(b'%PDF-'))
        with self.assertRaises(RuntimeError):
            render.compile_pdf(r'\documentclass{article}\begin{document}\BadCommand\end{document}', pdf)
        self.assertEqual(pdf.read_bytes(), data)
