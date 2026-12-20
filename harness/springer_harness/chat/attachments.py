"""Files a person attaches in chat: screenshots, and text such as a log or a stack trace.

They are kept in the project's runs/_attachments/, which git ignores, so a screenshot that
shows private data never reaches the repository. The chat agent reads them there, and a
session building an item that names one is given the folder."""

import re
import secrets
from pathlib import Path

from ..errors import InvalidArgs, NotFound

FOLDER = "_attachments"
IMAGE_BYTES = 10 * 1024 * 1024
TEXT_BYTES = 1024 * 1024  # a text file is read whole into the agent's context
IMAGES = {b"\x89PNG\r\n\x1a\n": "png", b"\xff\xd8\xff": "jpeg", b"GIF87a": "gif", b"GIF89a": "gif"}
TEXT_SUFFIXES = {"", ".txt", ".log", ".json", ".jsonl", ".md", ".csv", ".tsv", ".yaml", ".yml", ".xml", ".html",
                 ".out", ".err", ".trace", ".har"}
ATTACHMENT_ID = re.compile(r"A-[0-9a-f]{8}")
REFUSED = "Chat takes images (PNG, JPEG, GIF, WebP) and text files such as logs."


def image_kind(data):
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return next((kind for magic, kind in IMAGES.items() if data.startswith(magic)), None)


def _safe(name):
    stem = re.sub(r"[^A-Za-z0-9._-]+", "-", Path(name).name).strip("-.") or "file"
    return stem[-60:]


class Attachments:
    def __init__(self, project_path):
        self.project = Path(project_path)
        self.root = self.project / "runs" / FOLDER

    def save(self, name, data):
        """Keep a file, and return what chat and the backlog record of it."""
        if not data:
            raise InvalidArgs("The file is empty.")
        kind = image_kind(data)
        if kind:
            if len(data) > IMAGE_BYTES:
                raise InvalidArgs(f"{name} is over {IMAGE_BYTES // 1024 // 1024} MB.")
        else:
            if Path(name).suffix.lower() not in TEXT_SUFFIXES:
                raise InvalidArgs(f"{name}: {REFUSED}")
            try:
                if b"\0" in data:
                    raise UnicodeDecodeError("utf-8", data, 0, 1, "a NUL byte")
                data.decode("utf-8")
            except UnicodeDecodeError:
                raise InvalidArgs(f"{name} is not text. {REFUSED}") from None
            if len(data) > TEXT_BYTES:
                raise InvalidArgs(f"{name} is over {TEXT_BYTES // 1024 // 1024} MB. Attach the part that matters.")
            kind = "text"
        attachment_id = f"A-{secrets.token_hex(4)}"
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = self.root / f"{attachment_id}-{_safe(name)}"
        path.write_bytes(data)
        path.chmod(0o600)
        return self._view(attachment_id, path, kind)

    def get(self, attachment_id):
        if not ATTACHMENT_ID.fullmatch(attachment_id or ""):
            raise NotFound(f"no attachment {attachment_id}")
        found = sorted(self.root.glob(f"{attachment_id}-*"))
        if not found:
            raise NotFound(f"no attachment {attachment_id}")
        path = found[0]
        return self._view(attachment_id, path, image_kind(path.read_bytes()[:16]) or "text")

    def resolve(self, attachment_ids):
        """Each id as its record. An id that is not here is refused, so an item never
        names a file a session cannot read."""
        try:
            return [self.get(a) for a in dict.fromkeys(attachment_ids)]
        except NotFound as exc:
            raise InvalidArgs(str(exc)) from None

    def _view(self, attachment_id, path, kind):
        return {"attachment_id": attachment_id, "name": path.name.split("-", 2)[2], "kind": kind,
                "bytes": path.stat().st_size, "path": path.relative_to(self.project).as_posix()}


def describe(record):
    size = record["bytes"]
    shown = f"{size // 1024} KB" if size >= 1024 else f"{size} bytes"
    return f"{record['attachment_id']}: {record['path']} ({'image' if record['kind'] != 'text' else 'text'}, {shown})"
