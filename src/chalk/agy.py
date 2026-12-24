"""Single-shot agy adapter. Stream validation audits tool use; it is not a sandbox."""

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path


@dataclass
class Reply:
    text: str
    conversation: str | None
    usage: dict[str, int]
    context: int
    compacted: bool = False


def _tokens(usage: dict) -> dict[str, int]:
    return {k: int(v) for k, v in usage.items() if k.endswith("_tokens")}


def _media_path(root: Path, name: str) -> Path:
    path = (root / name).resolve()
    if not path.is_relative_to(root):
        raise RuntimeError("agy file path outside the lecture cache")
    return path


def _read_path(root: Path, parameters: dict) -> Path:
    names = [v for k, v in parameters.items()
             if k.lower().replace("_", "") in {"path", "filepath", "absolutepath", "file", "targetfile"}]
    if len(names) != 1 or not isinstance(names[0], str) or not names[0]:
        raise RuntimeError("agy file read has no unambiguous path")
    return _media_path(root, names[0])


def _parse(stream: bytes, root: Path, missing: set[Path], compact: bool) -> Reply:
    allowed = missing.copy()
    result = None
    context = 0
    checkpoint = False
    for line in stream.splitlines():
        if not line.strip():
            continue
        event = json.loads(line)
        kind = event["event"]
        if kind == "result":
            result = event["result"]
            if result.get("status") != "SUCCESS" or result.get("error"):
                raise RuntimeError("agy session failed")
            continue
        if kind == "error" or event.get("error"):
            raise RuntimeError("agy reported an error")
        if kind != "step_update":
            continue

        step = event["step_update"]
        state = step.get("state")
        action = step.get("step_type")
        tool = step.get("tool_name")
        info = step.get("tool_info") or {}
        if (action == "error_message" or step.get("error") or info.get("error")
                or state in {"FAILED", "ERROR", "CANCELED", "CANCELLED", "BLOCKED", "REJECTED"}):
            raise RuntimeError("agy step failed")
        if tool and tool not in ("read_file", "view_file"):
            raise RuntimeError("agy used a non-read tool")
        if state != "DONE":
            continue
        if tool:
            path = _read_path(root, info["parameters"])
            if path not in allowed:
                raise RuntimeError("agy read an unrequested file")
            missing.discard(path)
        elif action == "tool":
            raise RuntimeError("agy used an unidentified tool")
        elif action == "checkpoint":
            checkpoint = True
            context = 0
        elif action == "agent_response" and step.get("usage"):
            tokens = _tokens(step["usage"])
            context = sum(tokens.get(k, 0) for k in ("input_tokens", "cache_read_tokens", "output_tokens"))

    if result is None:
        raise RuntimeError("agy returned no result")
    if missing:
        raise RuntimeError(f"agy skipped {len(missing)} required media file(s)")
    if compact and not checkpoint:
        raise RuntimeError("agy /compact produced no checkpoint")
    text = result.get("response", "").strip()
    if (not text and not compact) or "this request was blocked by gemini's filters" in text.lower():
        raise RuntimeError("agy response was empty or blocked")
    conversation = result.get("conversation_id") or None
    if conversation is not None and not isinstance(conversation, str):
        raise RuntimeError("agy returned an invalid conversation ID")
    return Reply(text, conversation, _tokens(result.get("usage", {})), context, checkpoint)


class Agy:
    """Report token deltas between calls; the first result per conversation is cumulative."""

    def __init__(self) -> None:
        self._totals: dict[str, dict[str, int]] = {}

    def ask(self, prompt: str, *, cwd: Path, model: str, conversation: str | None,
            timeout: int, files: list[str]) -> Reply:
        return self._run(prompt, cwd, model, conversation, timeout, files, compact=False)

    def compact(self, *, cwd: Path, model: str, conversation: str, timeout: int) -> Reply:
        return self._run("/compact", cwd, model, conversation, timeout, [], compact=True)

    def _run(self, prompt: str, cwd: Path, model: str, conversation: str | None,
             timeout: int, files: list[str], *, compact: bool) -> Reply:
        root = cwd.resolve()
        if any(Path(name).is_absolute() for name in files):
            raise ValueError("Expected relative media paths")
        missing = {_media_path(root, name) for name in files}
        cmd = ["agy", "--model", model, "--output-format", "stream-json", "--print-timeout", f"{timeout}s"]
        if not compact:
            cmd.append("--disable-slash-commands")
        if conversation:
            cmd.extend(["--conversation", conversation])
        cmd.append(f"-p={prompt}")
        try:
            proc = subprocess.run(cmd, cwd=root, timeout=timeout, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except subprocess.TimeoutExpired:
            raise RuntimeError("agy timed out") from None
        except (OSError, ValueError):
            raise RuntimeError("Could not start agy; check the executable and working directory") from None
        if proc.returncode:
            detail = (proc.stderr or proc.stdout or b"").decode("utf-8", errors="replace").strip()
            detail = " ".join(detail.splitlines()[-5:])[:400]
            msg = f"agy exited with status {proc.returncode}"
            raise RuntimeError(f"{msg}: {detail}" if detail else msg)
        try:
            reply = _parse(proc.stdout, root, missing, compact)
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError, OSError):
            raise RuntimeError("Invalid agy stream-json output") from None

        reply.conversation = reply.conversation or conversation
        if reply.conversation and reply.usage:
            previous = self._totals.get(reply.conversation, {}) if conversation else {}
            self._totals[reply.conversation] = reply.usage
            reply.usage = {k: n - previous[k] if k in previous and n >= previous[k] else n
                           for k, n in reply.usage.items()}
        return reply
