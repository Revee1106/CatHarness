"""Bounded, read-only presentation of local evidence. Never expose raw run metadata."""
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import re

from PIL import Image

if __package__:
    from .runtime import plain_file, is_link
else:
    from runtime import plain_file, is_link

LOGS = {"codex": "codex-new.stdout.jsonl", "agy": "agy.stdout.jsonl",
        "summary": "codex-resume.stdout.jsonl"}
MAX_LINES = 100
MAX_BYTES = 32768
MAX_IMAGE = 5 * 1024 * 1024
MAX_LINE = 65536
MIME = {".png": "image/png", ".jpg": "image/jpeg", ".webp": "image/webp"}
SENSITIVE = re.compile(
    r"(?i)x-host-token\s*[:=]|oauth|cookie|"
    r"token|password|passwd|api[ _-]?key|secret|credential|private[ _-]?key|"
    r"\b(?:env|environ|set-cookie)\b|[A-Z]:[\\/]|\\\\|(?:^|\s)/[A-Za-z0-9_.]+/|"
    r"[\w.-]+://|\b(?:sk-|gh[pousr]_|github_pat_|ya29\.|AKIA|eyJ)[A-Za-z0-9_.-]{5,}|"
    r"[A-Za-z0-9_+/=-]{24,}|[A-Z_][A-Z0-9_]{2,}\s*=\s*\S+")
HIDDEN = "[已脱敏]"


class Redactor:
    def __init__(self, token):
        self.secrets = {token} | {v for k, v in os.environ.items() if len(v) >= 8 or
                                  v and SENSITIVE.search(k)}

    def __call__(self, value, limit=2048):
        if not isinstance(value, str):
            return ""
        value = value.encode("utf-8", "replace").decode()
        value = re.sub(r"[\x00-\x09\x0b-\x1f\x7f\u202a-\u202e\u2066-\u2069]", "", value)
        if SENSITIVE.search(value) or any(s and s in value for s in self.secrets):
            return HIDDEN
        return value[:limit]


def tool_progress(step):
    name, state = step.get("tool_name"), step.get("state")
    if state not in ("ACTIVE", "DONE", "ERROR", "TOOL_ERROR"):
        return None
    return (name if name in ("write_file", "read_file", "replace_file_content", "view_file", "run_command")
            else "tool") + " · " + state


def display(line, log_id, redact):
    """Project complete events only. No raw tool arguments, deltas, stderr or environment."""
    try:
        data = json.loads(line)
        if not isinstance(data, dict):
            return None
        if log_id == "agy":
            if data.get("event") == "init":
                return "agy · 已启动"
            if data.get("event") == "result":
                result = data["result"]
                return "agy · " + ("SUCCESS" if result.get("status") == "SUCCESS" else "FAILED") + " " + redact(result.get("response"))
            step = data["step_update"]
            state = step["state"]
            if state not in ("ACTIVE", "DONE", "ERROR", "TOOL_ERROR"):
                return None
            if step.get("step_type") == "tool":
                return tool_progress(step)
            return "agy · " + state if state != "ACTIVE" else None
        kind = data.get("type")
        if kind in ("thread.started", "turn.started", "turn.completed", "turn.failed", "error", "item.started"):
            return kind
        if kind == "item.completed":
            item = data["item"]
            if item.get("type") == "agent_message":
                if log_id == "codex":
                    return "规划 · " + redact(json.loads(item["text"]).get("summary"))
                return redact(item.get("text"), 4096)
            return "item.completed"
    except (KeyError, AttributeError, ValueError, TypeError, RecursionError):
        return None


class Tail:
    """Incremental binary reads preserve UTF-8 and incomplete line boundaries."""
    def __init__(self, base, log_id, redact):
        self.base, self.log_id, self.redact = base, log_id, redact
        self.path = base / LOGS[log_id]
        self.offset = 0
        self.partial = b""
        self.skipping = False
        self.more = False

    def poll(self, final=False):
        self.more = False
        if not plain_file(self.base, self.path, 128 * 1024 * 1024):
            return []
        with self.path.open("rb") as f:
            if os.fstat(f.fileno()).st_size < self.offset:
                self.offset, self.partial, self.skipping = 0, b"", False
            f.seek(self.offset)
            data = f.read(4 * MAX_LINE)
            self.offset += len(data)
            self.more = len(data) == 4 * MAX_LINE
        parts = (self.partial + data).split(b"\n")
        self.partial = parts.pop()
        if final and len(data) < 4 * MAX_LINE and self.partial:
            parts.append(self.partial)
            self.partial = b""
        output = []
        for line in parts:
            if not self.skipping and len(line) <= MAX_LINE:
                text = display(line, self.log_id, self.redact)
                if text:
                    output.append(text)
            self.skipping = False
        if len(self.partial) > MAX_LINE:
            self.skipping = True
            self.partial = b""
        return output[-MAX_LINES:]


def log_text(base, log_id, lines, redact):
    path = base / LOGS[log_id]
    if not plain_file(base, path, 128 * 1024 * 1024):
        raise ValueError
    with path.open("rb") as f:
        start = max(0, path.stat().st_size - 4 * MAX_LINE)
        f.seek(start)
        data = f.read(4 * MAX_LINE)
    rows = data.split(b"\n")[1 if start else 0:]
    text = "\n".join(s for line in rows[-500:] if len(line) <= MAX_LINE and (s := display(line, log_id, redact)))
    return "\n".join(text.splitlines()[-min(lines, MAX_LINES):]).encode()[-MAX_BYTES:].decode("utf-8", "ignore")


def raster(path, base):
    ext = path.suffix.lower()
    if ext not in MIME or not plain_file(base, path, MAX_IMAGE):
        raise ValueError
    with path.open("rb") as f:
        data = f.read(MAX_IMAGE + 1)
    if len(data) > MAX_IMAGE or not (
        ext == ".png" and data.startswith(b"\x89PNG\r\n\x1a\n") and data[12:16] == b"IHDR"
        or ext == ".jpg" and data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9")
        or ext == ".webp" and data[:4] == b"RIFF" and data[8:12] == b"WEBP" and data[12:16] in (b"VP8 ", b"VP8L", b"VP8X")
    ):
        raise ValueError
    # Validate the image, reject animations, remove metadata and appended bytes.
    fmt = {".jpg": "JPEG", ".png": "PNG", ".webp": "WEBP"}[ext]
    try:
        with Image.open(io.BytesIO(data), formats=[fmt]) as img:
            if (img.width * img.height > 12_000_000 or max(img.size) > 8192
                    or getattr(img, "n_frames", 1) != 1):
                raise ValueError
            img.verify()
        with Image.open(io.BytesIO(data), formats=[fmt]) as img:
            pixels = img.convert("RGB" if fmt == "JPEG" else "RGBA")
        pixels.info.clear()
        output = io.BytesIO()
        pixels.save(output, format=fmt)
        if output.tell() > MAX_IMAGE:
            raise ValueError
        return MIME[ext], output.getvalue()
    except (OSError, SyntaxError, Image.DecompressionBombError, OverflowError) as exc:
        raise ValueError from exc


def artifacts(base: Path, wanted=None):
    """Only host-staged images, scoped by both run and content. No arbitrary path API."""
    folder = base / "artifacts"
    ids = []
    if folder.is_dir() and not is_link(folder) and folder.resolve() == folder:
        for i, p in enumerate(folder.iterdir()):
            if i >= 32 or len(ids) >= 8:
                break
            try:
                mime, data = raster(p, base)
            except (ValueError, OSError):
                continue
            digest = hashlib.sha256(base.name.encode() + b"\0" + p.name.encode() + b"\0" + data)
            aid = "img-" + digest.hexdigest()[:24]
            if aid == wanted:
                return {"mime": mime, "data": base64.b64encode(data).decode("ascii")}
            ids.append(aid)
    if wanted is not None:
        raise ValueError
    return ids
