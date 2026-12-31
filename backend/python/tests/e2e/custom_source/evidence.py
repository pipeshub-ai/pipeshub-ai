"""Writes every request and answer to a file, with secrets blanked out: the proof that goes with a live run."""

from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path

SECRET_FIELDS = (
    "password|access_?token|refresh_?token|client_?secret|token|authorization|contentRef|x-session-token"
)
_FIELD = re.compile(rf'("(?:{SECRET_FIELDS})"\s*:\s*")[^"]*"', re.IGNORECASE)
_SIGNED = re.compile(r"(https?://[^\s\"?]+)\?[^\s\"]*")
_JWT = re.compile(r"eyJ[\w-]+\.[\w-]+\.[\w-]+|phpat_[\w.-]+")
LONGEST = 6000

_file: Path | None = None
_lock = threading.Lock()


def blank(text: str) -> str:
    text = _FIELD.sub(r'\1***"', text)
    return _JWT.sub("***", _SIGNED.sub(r"\1?***", text))


def start(folder: str) -> Path:
    global _file  # noqa: PLW0603 - one run, one file
    Path(folder).mkdir(parents=True, exist_ok=True)
    _file = Path(folder) / f"requests-{time.strftime('%Y%m%d-%H%M%S')}.jsonl"
    _file.touch(mode=0o600)
    return _file


def note(who: str, method: str, path: str, body: object, status: object, answer: str) -> None:
    if _file is None:
        return
    sent = body if isinstance(body, str) else json.dumps(body, default=str)
    line = {"at": time.time(), "who": who, "method": method, "path": blank(path), "sent": blank(sent)[:LONGEST],
            "status": status, "answer": blank(answer)[:LONGEST]}
    with _lock, _file.open("a", encoding="utf-8") as out:
        out.write(json.dumps(line) + "\n")
