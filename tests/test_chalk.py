import json
import shutil
import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path

from chalk import Workspace, handoff
from chalk import media, prompts, render
from chalk.agy import _parse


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
