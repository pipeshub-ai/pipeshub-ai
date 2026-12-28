"""A custom source item's content, served from our own stored copy with secrets removed.

Never from anything the pusher sent: not ``url``, and not a signed link. Indexing, preview and
download all read through here, so a secret is removed for all three. PDF, Office, image and
archive files are relayed as they are.
"""

from __future__ import annotations

import asyncio
import codecs
import json
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING

from fastapi import HTTPException
from fastapi.responses import StreamingResponse

from app.config import file_types
from app.config.constants.arangodb import MimeTypes
from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.base.connector.stream_purpose import is_streaming_for_indexing
from app.modules.parsers.code_parser.secret_scan import (
    _SECRET_NAME,  # the shared one, so that both passes agree on what names a secret
    redact_secrets,
)
from app.modules.parsers.text_decoding import decode_text
from app.services.graph_db.common.utils import is_storage_document_id
from app.services.storage_documents import (
    BoundReadChanged,
    BoundReadOutOfRange,
    StorageDocuments,
    StorageUploadError,
)
from app.utils.untrusted_content import untrusted_content_headers

if TYPE_CHECKING:
    import logging
    from collections.abc import AsyncIterator

    from app.config.configuration_service import ConfigurationService
    from app.models.entities import Record

#: Text is held in memory to be scanned; a larger text file is refused rather than served unread.
MAX_TEXT_BYTES = 64 << 20
#: Parsed JSON takes many times its size in memory and time; above this it is scanned as text.
MAX_JSON_BYTES = 8 << 20
# One pattern match holds Python's lock for seconds on a large crafted text, so a thread alone would not let other
# requests go on: above this a text is scanned in a process of its own.
_APART_BYTES = 8 << 20
_APART_TIMEOUT_S = 600

_CHUNK = 64 * 1024
# PDF, zip (and Office), old Office, PNG, JPEG.
_SURE_BINARY = (b"%PDF-", b"PK\x03\x04", b"\xd0\xcf\x11\xe0", b"\x89PNG\r\n", b"\xff\xd8\xff")
# GIF, RIFF and gzip begin like words can.
_BINARY = (b"GIF87a", b"GIF89a", b"RIFF", b"\x1f\x8b")
#: How much of a file is read before its type is told.
_HEAD = 1024
_WIDE_BOMS = (b"\xff\xfe", b"\xfe\xff", b"\x00\x00\xfe\xff")
# The shared rules read `name = value` only at the start of a line. These read it anywhere: a list item, `ENV`,
# `-e`, one-line JSON, YAML in braces, a connection string. One start per name, so linear.
_INLINE = re.compile(
    r"""(?<![\w.\-])([\w.\-]+)(["']?[ \t]*(?::=|=|:)[ \t]*["'`]?)"""
    r"([A-Za-z0-9+/_\-.~]{10,}={0,2})(?![A-Za-z0-9+/_\-.~=(])"
)
_BEARER = re.compile(r"(?i)\b(bearer[ \t]+)([A-Za-z0-9._~+/\-]{16,}={0,2})")
# An id or a name of a credential is not the credential.
_IDENTIFIER_NAME = re.compile(r"(?:[_\-.](?i:id|ids|name|location)|(?<=[a-z])(?:Id|Ids|Name|Location))$")
_REDACTED = "«REDACTED:generic-secret»"
# A scan holds the file several times over and takes seconds: two at a time, the rest wait.
_SCANS = ThreadPoolExecutor(max_workers=2, thread_name_prefix="custom-source-scan")


def _reads_as_text(head: bytes) -> bool:
    if b"\0" in head:
        return False
    try:
        # Not final: a chunk may end inside a character.
        codecs.getincrementaldecoder("utf-8")().decode(head)
    except UnicodeDecodeError:
        return False
    return True


def _declares_text(mime: str) -> bool:
    if mime.startswith("text/") or mime.endswith(("json", "xml", "yaml", "toml")) or mime == MimeTypes.BLOCKS.value:
        return True
    kind = file_types.by_mime(mime)
    return kind is not None and (kind.kind == "text" or kind.plain_text or kind.route is file_types.Route.CODE)


def _is_binary(head: bytes, mime: str) -> bool:
    """Whether the file is relayed unscanned. A file declared as text must also not read as text: words can start
    like a PDF or a zip does."""
    if _declares_text(mime):
        return head.startswith(_SURE_BINARY) and not _reads_as_text(head)
    return head.startswith(_SURE_BINARY + _BINARY)


def _is_secret(name: str, value: str) -> bool:
    return redact_secrets(f"{name}={value}").count > 0


def _scan(text: str) -> str:
    """The shared rules, with the value of an id or a name of a credential left alone. Such a value is taken out
    for the scan and put back after; a value with a token's own shape is not."""
    if "\ue000" in text or not _SECRET_NAME.search(text):
        return redact_secrets(text).text
    kept: list[str] = []

    def hold(found: re.Match[str]) -> str:
        name, separator, value = found.groups()
        if not (_IDENTIFIER_NAME.search(name) and _SECRET_NAME.search(name)) or redact_secrets(value).count:
            return found[0]
        kept.append(value)
        return f"{name}{separator}\ue000{len(kept) - 1}\ue001"

    text = redact_secrets(_INLINE.sub(hold, text)).text
    return re.sub("\ue000(\\d+)\ue001", lambda m: kept[int(m[1])], text) if kept else text


def _inline(found: re.Match[str]) -> str:
    name, separator, value = found.groups()
    if not _SECRET_NAME.search(name) or _IDENTIFIER_NAME.search(name) or not _is_secret(name, value):
        return found[0]
    return name + separator + _REDACTED


def _bearer(found: re.Match[str]) -> str:
    return found[1] + _REDACTED if _is_secret("token", found[2]) else found[0]


def _redact_text(text: str) -> str:
    text = _scan(text)
    if _SECRET_NAME.search(text):
        text = _INLINE.sub(_inline, text)
    return _BEARER.sub(_bearer, text)


def _redact_value(value: object) -> object:
    """Every string of a parsed JSON document, each read with its key so ``{"password": …}`` is caught."""
    if isinstance(value, str):
        # An inline image is not text, and a changed one could not be shown.
        return value if value.startswith("data:image/") else _redact_text(value)
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    if not isinstance(value, dict):
        return value
    out: dict[str, object] = {}
    seen: dict[str, int] = {}
    for key, item in value.items():
        name = base = _redact_text(key)
        # Two keys that were both secrets read the same once redacted: both stay.
        while name in out:
            seen[base] = seen.get(base, 1) + 1
            name = f"{base} ({seen[base]})"
        if isinstance(item, str) and not item.startswith("data:image/"):
            prefix = f"{key}: "
            named = _redact_text(prefix + item)
            if named != prefix + item and named.startswith(prefix):
                out[name] = _redact_value(named[len(prefix):])
                continue
        out[name] = _redact_value(item)
    return out


def _redact(content: bytes, mime: str) -> bytes:
    """``content`` itself when it holds no secret, or is a binary file."""
    if _is_binary(content, mime):
        return content
    if content.startswith(_WIDE_BOMS):
        text = decode_text(content)
    else:
        # Bytes that are not UTF-8 come back as they were.
        text = content.decode("utf-8", errors="surrogateescape")
    if (mime == MimeTypes.BLOCKS.value or mime.endswith("json")) and len(content) <= MAX_JSON_BYTES:
        try:
            parsed = json.loads(text.removeprefix("\ufeff"))
            redacted = _redact_value(parsed)
            if redacted == parsed:
                return content
            # Raises on what JSON cannot say (a number too large, half a character): scanned as text instead.
            return json.dumps(redacted, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (ValueError, RecursionError):
            pass
    redacted_text = _redact_text(text)
    if redacted_text == text:
        return content
    return redacted_text.encode("utf-8", errors="surrogateescape")


# What importing this module prints goes to stderr, so that stdout carries the content alone.
_SCAN_CHILD = """import os, sys
out = os.fdopen(os.dup(1), "wb")
os.dup2(2, 1)
from app.connectors.sources.custom_source.stream import _redact
out.write(_redact(sys.stdin.buffer.read(), sys.argv[1]))
out.flush()
"""


def _redact_apart(content: bytes, mime: str) -> bytes:
    """``_redact``, without holding up the rest of the service for a large text."""
    if len(content) <= _APART_BYTES or _is_binary(content, mime):
        return _redact(content, mime)
    done = subprocess.run(
        [sys.executable, "-c", _SCAN_CHILD, mime],
        input=content, capture_output=True, timeout=_APART_TIMEOUT_S, check=True,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)},
    )
    return done.stdout


async def _in_chunks(content: bytes) -> AsyncIterator[bytes]:
    for start in range(0, len(content), _CHUNK):
        yield content[start:start + _CHUNK]


def _too_large_to_search(record: Record, mime: str) -> bytes:
    """What indexing is given for a text over the limit, so that an earlier version leaves search."""
    text = f"The text of item {record.id} is larger than {MAX_TEXT_BYTES >> 20} MB and cannot be searched."
    if mime != MimeTypes.BLOCKS.value:
        return text.encode()
    block = {"index": 0, "type": "text", "format": "txt", "data": text}
    return json.dumps({"blocks": [block], "block_groups": []}).encode()


def _respond(body: AsyncIterator[bytes], mime: str, length: int | None = None) -> StreamingResponse:
    # The indexer decodes an answer labelled JSON instead of taking the file's own bytes.
    media_type = "application/octet-stream" if not mime or "application/json" in mime else mime
    headers = untrusted_content_headers(mime)
    if length is not None:
        headers["Content-Length"] = str(length)
    return StreamingResponse(body, media_type=media_type, headers=headers)


async def stream_stored_content(
    record: Record, *, config_service: ConfigurationService, logger: logging.Logger
) -> StreamingResponse:
    """The stored content of ``record``. The caller has checked that the reader may see it."""
    document_id = record.storage_document_id
    if not record.org_id or not is_storage_document_id(document_id):
        raise HTTPException(HttpStatusCode.NOT_FOUND.value, "This item has no stored content")
    storage = StorageDocuments(config_service, logger)
    try:
        info = await storage.info(record.org_id, document_id)
        if info is None or info.is_deleted:
            raise HTTPException(HttpStatusCode.NOT_FOUND.value, "This item has no stored content")
        # Not bound to a fingerprint: a content version's document is written once and never changed.
        read = await storage.open_bound(record.org_id, document_id, info, verified=False)
        mime = (record.mime_type or "").split(";")[0].strip().lower()
        chunks = read.chunks()
        try:
            first = b""
            # Storage may hand over its first bytes in pieces shorter than what names a file's type.
            while len(first) < _HEAD and (chunk := await anext(chunks, b"")):
                first += chunk
            if _is_binary(first, mime):
                async def relay() -> AsyncIterator[bytes]:
                    try:
                        yield first
                        async for chunk in chunks:
                            yield chunk
                    finally:
                        await read.close()

                return _respond(relay(), mime)
            held = bytearray(first)
            async for chunk in chunks:
                held += chunk
                if len(held) > MAX_TEXT_BYTES:
                    if is_streaming_for_indexing():
                        break
                    raise HTTPException(HttpStatusCode.PAYLOAD_TOO_LARGE.value, "This text file is too large to read")
        except BaseException:
            await read.close()
            raise
        await read.close()
    except (StorageUploadError, BoundReadChanged, BoundReadOutOfRange) as e:
        logger.error("Could not read the stored content of record %s: %s", record.id, type(e).__name__)
        raise HTTPException(HttpStatusCode.BAD_GATEWAY.value, "The stored content could not be read") from e
    if len(held) > MAX_TEXT_BYTES:
        content = _too_large_to_search(record, mime)
    else:
        try:
            content = await asyncio.get_running_loop().run_in_executor(_SCANS, _redact_apart, bytes(held), mime)
        except subprocess.SubprocessError as e:
            # Never the unscanned bytes instead.
            logger.error("Could not scan the content of record %s: %s", record.id, type(e).__name__)
            raise HTTPException(HttpStatusCode.BAD_GATEWAY.value, "The stored content could not be read") from e
    return _respond(_in_chunks(content), mime, len(content))
