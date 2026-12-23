"""Plan and extract local lecture media with ffprobe and ffmpeg."""

import json
import math
import re
import subprocess
import wave
from pathlib import Path
from tempfile import TemporaryDirectory


def _run(program: str, args: list[str], cwd: Path | None = None) -> str:
    try:
        result = subprocess.run(
            [program, "-v", "error", "-protocol_whitelist", "file", *args],
            cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True,
            encoding="utf-8", errors="replace",
        )
    except FileNotFoundError as exc:
        raise RuntimeError(f"{program} not found on PATH") from exc
    if result.returncode:
        detail = result.stderr.strip()[-1200:] or f"exit status {result.returncode}"
        raise RuntimeError(f"{program} failed: {detail}")
    return result.stdout


def _positive(name: str, value: int) -> None:
    if type(value) is not int or value < 1:
        raise ValueError(f"{name} must be a positive integer")


def _duration(value: float) -> float:
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("duration must be finite and positive")
    return seconds


def probe(source: Path) -> dict:
    """Return duration and displayed dimensions of a recording with sound."""
    if not source.is_file():
        raise ValueError(f"Not a local file: {source}")
    raw = _run("ffprobe", [
        "-show_entries", "format=duration:stream=codec_type,codec_name,width,height,sample_rate:"
        "stream_disposition=attached_pic:stream_side_data=rotation",
        "-of", "json", str(source.resolve()),
    ])
    try:
        data = json.loads(raw)
        streams = data["streams"]
        video = next(s for s in streams if s["codec_type"] == "video"
                     and not s.get("disposition", {}).get("attached_pic"))
        audio = next(s for s in streams if s["codec_type"] == "audio")
        if any(s.get("codec_name") in (None, "unknown") for s in (video, audio)):
            raise ValueError("unknown codec")
        _positive("sample rate", int(audio["sample_rate"]))
        width, height = int(video["width"]), int(video["height"])
        _positive("width", width)
        _positive("height", height)
        if any(side.get("rotation", 0) % 180 == 90 for side in video.get("side_data_list", [])):
            width, height = height, width
        duration = _duration(data["format"]["duration"])
    except (StopIteration, KeyError, TypeError, ValueError) as exc:
        raise ValueError("Expected a recording with supported video, audio and duration") from exc
    return {"duration": duration, "width": width, "height": height}


def _crop(crop: str | None, info: dict) -> str | None:
    if crop is None or crop == "none":
        return None
    if not isinstance(crop, str) or not re.fullmatch(r"[0-9]+(:[0-9]+){3}", crop):
        raise ValueError("crop must be W:H:X:Y or none")
    w, h, x, y = map(int, crop.split(":"))
    if not w or not h or x + w > info["width"] or y + h > info["height"]:
        raise ValueError(f"crop must fit inside {info['width']}x{info['height']}")
    return f"crop={w}:{h}:{x}:{y}:exact=1"


def plan(info: dict, *, chunk_seconds: int = 120, frame_interval: int = 5,
         crop: str | None = None, audio_rate: int = 8000) -> list[dict]:
    """Partition the entire recording into half-open segments, including any tail."""
    _positive("chunk_seconds", chunk_seconds)
    _positive("frame_interval", frame_interval)
    _positive("audio_rate", audio_rate)
    duration = _duration(info["duration"])
    _crop(crop, info)
    segments = []
    for index, start in enumerate(range(0, math.ceil(duration), chunk_seconds), 1):
        end = min(duration, float(start + chunk_seconds))
        directory = f"{index:03d}"
        segments.append({
            "index": index, "start": float(start), "end": end,
            "audio": f"{directory}/audio.wav",
            "frames": [
                {"seconds": float(t), "path": f"{directory}/board_{t:06d}.jpg"}
                for t in range(start, math.ceil(end), frame_interval)
            ],
        })
    return segments


def _valid_wav(path: Path, rate: int) -> bool:
    try:
        with wave.open(str(path), "rb") as wav:
            if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (1, 2, rate):
                return False
            if not wav.getnframes():
                return False
            wav.setpos(wav.getnframes() - 1)
            return len(wav.readframes(1)) == 2
    except (FileNotFoundError, EOFError, wave.Error):
        return False


def _valid_jpeg(path: Path) -> bool:
    try:
        with path.open("rb") as image:
            if image.read(3) != b"\xff\xd8\xff":
                return False
            image.seek(-2, 2)
            return image.read(2) == b"\xff\xd9"
    except FileNotFoundError:
        return False


def _overlay(start: float, crop_filter: str | None) -> str:
    stamp = (
        rf"drawtext=text='%{{pts\:hms\:{start}}}':fontcolor=white:"
        "fontsize='max(1,min(22,min(h/6,w/10)))':x=4:y=h-th-4:"
        "box=1:boxcolor=black@0.75:boxborderw=3"
    )
    return f"{crop_filter},{stamp}" if crop_filter else stamp


def _ffmpeg(source: Path, stage: Path, start: float, outputs: list[str],
            end: float | None = None) -> None:
    args = ["-nostdin", "-xerror", "-ss", f"{start:.6f}"]
    if end is not None:
        args += ["-t", f"{end - start:.6f}"]
    _run("ffmpeg", [*args, "-i", str(source.resolve()), *outputs], stage)


def _publish(files: list[tuple[Path, Path]], rate: int = 0) -> None:
    for temp, _ in files:
        valid = _valid_wav(temp, rate) if temp.suffix == ".wav" else _valid_jpeg(temp)
        if not valid:
            raise RuntimeError(f"ffmpeg produced missing or invalid output: {temp.name}")
    for temp, target in files:
        target.parent.mkdir(parents=True, exist_ok=True)
        temp.replace(target)


def extract(source: Path, root: Path, segment: dict, *, crop: str | None = None,
            audio_rate: int = 8000) -> None:
    """Ensure the planned WAV and timestamped JPEGs exist under the media root."""
    _positive("audio_rate", audio_rate)
    root = root.resolve()

    def target(relative: str) -> Path:
        path = root / relative
        if Path(relative).is_absolute() or not path.resolve().is_relative_to(root):
            raise ValueError("Media paths must be relative to the media root")
        return path

    audio = target(segment["audio"])
    need_audio = not _valid_wav(audio, audio_rate)
    frames = segment["frames"]
    missing = {i: path for i, frame in enumerate(frames)
               if not _valid_jpeg(path := target(frame["path"]))}
    if not need_audio and not missing:
        return

    root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=root) as folder:
        stage = Path(folder)
        outputs = []
        files = []
        start = segment["start"]
        if need_audio:
            outputs += ["-map", "0:a:0", "-ac", "1", "-ar", str(audio_rate),
                        "-c:a", "pcm_s16le", "audio.wav"]
            files.append((stage / "audio.wav", audio))
        if missing:
            # Decode the segment once. Rounding up selects the frame at or just
            # before each sample, rather than the frame at the end of its interval.
            first = 0 if need_audio else min(missing)
            start = frames[first]["seconds"]
            count = max(missing) - first + 1
            crop_filter = None if crop in (None, "none") else _crop(crop, probe(source))
            filters = _overlay(start, crop_filter)
            if count > 1:
                step = int(frames[1]["seconds"] - frames[0]["seconds"])
                filters = f"fps=1/{step}:start_time=0:round=up,{filters}"
            outputs += ["-map", "0:V:0", "-vf", filters, "-frames:v", str(count),
                        "-q:v", "3", "-start_number", str(first), "frame_%06d.jpg"]
            files.extend((stage / f"frame_{i:06d}.jpg", path) for i, path in missing.items())
        _ffmpeg(source, stage, start, outputs, segment["end"])
        _publish(files, audio_rate)


def preview(source: Path, root: Path, *, crop: str | None = None) -> list[str]:
    """Sample original and optionally cropped views without decoding the lecture."""
    info = probe(source)
    crop_filter = _crop(crop, info)
    root = root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    times = sorted({int(info["duration"] * f) for f in (0.15, 0.35, 0.55, 0.75, 0.9)})
    files = []
    with TemporaryDirectory(dir=root) as folder:
        stage = Path(folder)
        for t in times:
            name = f"full_{t:06d}.jpg"
            outputs = ["-map", "0:V:0", "-frames:v", "1", "-q:v", "3", name]
            files.append((stage / name, root / name))
            if crop_filter:
                name = f"cropped_{t:06d}.jpg"
                outputs += ["-map", "0:V:0", "-vf", _overlay(t, crop_filter),
                            "-frames:v", "1", "-q:v", "3", name]
                files.append((stage / name, root / name))
            _ffmpeg(source, stage, t, outputs)
        _publish(files)
    return [str(path) for _, path in files]
