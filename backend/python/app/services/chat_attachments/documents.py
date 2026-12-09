"""Word documents attached to a chat message: checked when they arrive, read by Docling in a worker pool of its own.

Before this a .docx was converted by Docling in a thread of the query service: the import and the conversion held
the GIL (the event loop stalled for everyone), nothing bounded how long it took, and every table in it was sent to an
LLM for a summary while the upload waited. Now the read runs in ``_POOL``, one Docling worker kept for documents (a
cold one imports torch, about a gigabyte), under the upload's deadline, which kills the worker when it runs out or
the upload is cancelled. Logs carry the record id and the request's correlation id, never the file's name or text.
"""
from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import functools
import logging
import time
import weakref
from concurrent.futures.process import BrokenProcessPool
from typing import TYPE_CHECKING

from app.modules.parsers import parse_pool
from app.modules.parsers.chat_docling import (
    DocumentCaps,
    DocumentRefused,
    docx_to_blocks,
    package_check,
)
from app.modules.parsers.encryption import has_encrypted_package
from app.modules.parsers.parse_pool import DedicatedPool, ParseWorkerError
from app.modules.transformers.image_description import DEFAULT_MAX_IMAGES_PER_RECORD
from app.services.resource_governor.kinds import (
    DOCLING_DOCX_GROWTH_LIMIT_BYTES,
    ParseKind,
)
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from app.models.blocks import BlocksContainer

logger = logging.getLogger(__name__)

_MIB = 1024 * 1024
# One Docling worker per query process: it holds about a gigabyte while it lives, and a person reading a second
# document waits for the first rather than starting another.
_POOL = DedicatedPool("chat-docling", workers=1)
# Left of the upload's deadline when a document gets the worker; one that would get it later is told it is busy.
_PARSE_RESERVE_S = 10.0
# Lane admission, where it is on, reserves this kind's charge: the converter plus the growth ``CAPS`` allows.
_PARSE_KIND = ParseKind.DOCLING_DOCX

CAPS = DocumentCaps(
    max_entries=10_000,
    max_uncompressed_bytes=512 * _MIB,
    max_pictures=DEFAULT_MAX_IMAGES_PER_RECORD,
    max_picture_bytes=16 * _MIB,
    memory_limit_bytes=DOCLING_DOCX_GROWTH_LIMIT_BYTES,
)

_THREAD_CAPS = dataclasses.replace(CAPS, memory_limit_bytes=0)


class DocumentAttachmentError(Exception):
    """A document that was not attached: *status* and the *message* the user reads."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def unreadable(file_name: str) -> str:
    return f"Couldn't read {file_name}. It may be damaged or password-protected. Save it again, or attach it as a PDF."


def too_heavy(file_name: str) -> str:
    return (
        f"{file_name} is too large or complex to read right now, so it wasn't attached. "
        "Try again, or split it into smaller files and attach those."
    )


def too_slow(file_name: str) -> str:
    return (
        f"{file_name} took too long to read, so it wasn't attached. "
        "Try again, attach a shorter document, or add it to a knowledge base."
    )


def _refusal(file_name: str, refused: DocumentRefused) -> DocumentAttachmentError:
    if refused.reason == "encrypted":
        return DocumentAttachmentError(
            400, f"{file_name} is password-protected, so it can't be read. Remove the password and attach it again.",
        )
    if refused.reason == "not_document":
        return DocumentAttachmentError(400, f"{file_name} isn't a Word (.docx) file. Attach a .docx or a PDF.")
    if refused.reason in ("too_complex", "too_heavy"):
        return DocumentAttachmentError(422, too_heavy(file_name))
    return DocumentAttachmentError(400, unreadable(file_name))


def preflight(content: bytes, file_name: str, *, record_id: str) -> None:
    """Refuse a document that will never be read, before its bytes are stored: the bytes and the zip directory only."""
    started = time.monotonic()
    try:
        if has_encrypted_package(content):
            raise DocumentRefused("encrypted")
        package_check(content, CAPS)
    except DocumentRefused as refused:
        _log("preflight", record_id, started, len(content), outcome=refused.reason)
        raise _refusal(file_name, refused) from refused
    _log("preflight", record_id, started, len(content), outcome="ok")


_gates: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = weakref.WeakKeyDictionary()


def _gate() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    if loop not in _gates:
        _gates[loop] = asyncio.Semaphore(_POOL.workers)
    return _gates[loop]


async def read_document(content: bytes, file_name: str, *, deadline: float, record_id: str) -> BlocksContainer:
    """The document's blocks, read in the Docling worker before *deadline* (the loop's clock).

    Raises :class:`DocumentAttachmentError`. A cancelled call kills the worker.
    """
    from app.services.messaging.consumer_concurrency import ParseAdmissionTimeout

    loop = asyncio.get_running_loop()
    started = time.monotonic()
    gate = _gate()
    try:
        async with asyncio.timeout_at(max(loop.time(), deadline - _PARSE_RESERVE_S)):
            await gate.acquire()
    except TimeoutError as exc:
        _log("parse", record_id, started, len(content), outcome="busy")
        raise DocumentAttachmentError(503, _busy(file_name)) from exc
    # Set when a conversion thread outlives the request: the thread, not the request, then gives the gate back.
    handed_off = False
    try:
        async with asyncio.timeout_at(deadline):
            if parse_pool.parse_pool_workers() > 0:
                blocks = await parse_pool.submit_dedicated(
                    _POOL, docx_to_blocks, content, CAPS, label=f"chat attachment {record_id}", size=len(content),
                    timeout=max(1.0, deadline - loop.time()), kind=_PARSE_KIND,
                    # Capacity gets what the worker gate gets: a document not started by then is told "busy".
                    admission_timeout=max(0.0, deadline - _PARSE_RESERVE_S - loop.time()),
                )
            else:
                # Workers off (PARSE_POOL_WORKERS=0, or no POSIX): read in a thread as before, with no memory limit
                # (it would bind the whole service) and no way to stop it past the deadline, only to stop waiting.
                # The thread keeps the gate until it ends, or a second document would convert beside it.
                conversion = loop.run_in_executor(
                    None, functools.partial(contextvars.copy_context().run, docx_to_blocks, content, _THREAD_CAPS),
                )
                try:
                    blocks = await asyncio.shield(conversion)
                finally:
                    if not conversion.done():
                        conversion.add_done_callback(functools.partial(_release_after_thread, gate, record_id))
                        handed_off = True
    except DocumentRefused as refused:
        _log("parse", record_id, started, len(content), outcome=refused.reason, cause=refused.cause or "-")
        raise _refusal(file_name, refused) from refused
    except TimeoutError as exc:
        _log("parse", record_id, started, len(content), outcome="timed_out")
        raise DocumentAttachmentError(422, too_slow(file_name)) from exc
    except ParseWorkerError as exc:
        _log("parse", record_id, started, len(content), outcome=exc.cause)
        if exc.cause == "timed_out":
            raise DocumentAttachmentError(422, too_slow(file_name)) from exc
        if exc.cause in ("no_worker", "pool_closed", "unavailable"):
            raise DocumentAttachmentError(503, _unavailable(file_name)) from exc
        raise DocumentAttachmentError(422, too_heavy(file_name)) from exc
    except ParseAdmissionTimeout as exc:
        _log("parse", record_id, started, len(content), outcome="no_capacity")
        raise DocumentAttachmentError(503, _busy(file_name)) from exc
    except (MemoryError, BrokenProcessPool) as exc:
        _log("parse", record_id, started, len(content), outcome="out_of_memory")
        raise DocumentAttachmentError(422, too_heavy(file_name)) from exc
    except asyncio.CancelledError:
        _log("parse", record_id, started, len(content), outcome="cancelled")
        raise
    except Exception as exc:
        _log("parse", record_id, started, len(content), outcome="failed", error=type(exc).__name__)
        raise DocumentAttachmentError(400, unreadable(file_name)) from exc
    finally:
        if not handed_off:
            gate.release()
    _log("parse", record_id, started, len(content), outcome="ok", blocks=len(blocks.blocks))
    return blocks


def _release_after_thread(gate: asyncio.Semaphore, record_id: str, conversion: asyncio.Future[object]) -> None:
    if not conversion.cancelled():
        # Retrieved so the loop does not report an exception nobody awaited; the request already answered.
        conversion.exception()
    gate.release()
    log_event(logger, "chat_attachment.document", level=logging.INFO, phase="parse", outcome="thread_ended_late",
              record_id=record_id)


def _busy(file_name: str) -> str:
    return f"{file_name} wasn't attached because other documents are being read right now. Try again in a minute."


def _unavailable(file_name: str) -> str:
    return (
        f"{file_name} wasn't attached because documents can't be read on this server right now. "
        "Try again later, or attach it as a PDF."
    )


def _log(phase: str, record_id: str, started: float, size: int, *, outcome: str, **facts: object) -> None:
    log_event(
        logger, "chat_attachment.document",
        level=logging.DEBUG if outcome in ("ok", "cancelled") else logging.INFO,
        phase=phase, outcome=outcome, record_id=record_id, size_bytes=size,
        duration_ms=int((time.monotonic() - started) * 1000), **facts,
    )
