"""PowerPoint decks attached to a chat message: checked when they arrive, read in a worker pool of their own.

The query service must keep answering everyone else while a deck is read, so nothing heavy runs here:

* :func:`preflight` runs on the event loop before the bytes are stored. It reads the first bytes and the zip's central
  directory only (milliseconds whatever the size) and refuses what will never be read: a file that is not a deck, a
  password-protected one, one past the slide cap or the package bounds.
* :func:`read_presentation` reads the deck in a worker of ``_POOL``, a pool kept for decks, so a deck never queues
  another user's PDF and is never queued behind one. A gate in front of it bounds how long a deck waits for a worker,
  and the upload's deadline bounds the whole read: when either runs out, or the upload is cancelled, the worker is
  killed and the user is told what happened.

The limits are constants (a decision each, not a setting). Logs carry the record id and the request's correlation
id, never the file's name or content.
"""
from __future__ import annotations

import asyncio
import logging
import time
import weakref
from concurrent.futures.process import BrokenProcessPool
from typing import TYPE_CHECKING, Literal

from app.config import file_types
from app.modules.parsers import parse_pool
from app.modules.parsers.encryption import has_encrypted_package
from app.modules.parsers.parse_pool import DedicatedPool, ParseWorkerError
from app.modules.parsers.pptx.chat_presentation import (
    PresentationCaps,
    PresentationRefused,
    package_facts,
    presentation_to_blocks,
)
from app.modules.transformers.image_description import DEFAULT_MAX_IMAGES_PER_RECORD
from app.services.resource_governor.kinds import ParseKind
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from app.models.blocks import BlocksContainer

logger = logging.getLogger(__name__)

_MIB = 1024 * 1024
# A deck carries its pictures and fonts, so it is allowed more than the 5 MiB other chat files are. From the registry.
CHAT_PRESENTATION_MAX_BYTES = max(
    ft.chat_max_bytes or 0 for ft in file_types.chat_attachment_types()
    if ft.route in (file_types.Route.PPTX, file_types.Route.PPT)
)
# A 200-slide deck reads in about a second; past it the render budget would cut most of it from the model's view.
CHAT_PRESENTATION_SLIDE_CAP = 200
# The image describer's own per-record ceiling: a picture past it would reach the model with no description.
CHAT_PRESENTATION_PICTURE_CAP = DEFAULT_MAX_IMAGES_PER_RECORD
# What the deck's kept pictures may add up to once downscaled; the result crosses a pipe and is replayed every turn.
CHAT_PRESENTATION_PICTURE_BYTES = 16 * _MIB
# A picture past this many pixels takes more memory to decode than a chat deck may use (a 10 000 x 10 000 photo).
CHAT_PRESENTATION_MAX_IMAGE_PIXELS = 100_000_000
# How far the reading worker's data segment may grow (Linux). The pool also stops a worker that sits at it.
CHAT_PRESENTATION_MEMORY_LIMIT_BYTES = 1536 * _MIB
# Lanes for decks in each query process: two people's decks read at once, and one person's third deck waits.
_POOL = DedicatedPool("chat-presentation", workers=2)
# Left of the upload's deadline when a deck gets a worker; a deck that would get one later is told the service is busy.
_PARSE_RESERVE_S = 10.0
# The python-pptx walk holds the deck's XML trees and one decoded picture at a time: the text kind's charge (a base
# plus a multiple of the file's size) is that shape. Charged only where lane admission is on.
_PARSE_KIND = ParseKind.TEXT
# Same limits as the record copy of an attached image (``chatbot._RECORD_IMAGE_*``).
_PICTURE_LONG_EDGE_PX = 2048
_PICTURE_PART_BYTES = 1 * _MIB
_ZIP_MAGIC = b"PK\x03\x04"
_OLE_MAGIC = bytes.fromhex("D0CF11E0A1B11AE1")
_MAX_ENTRIES = 10_000
_MAX_UNCOMPRESSED_BYTES = 512 * _MIB

CAPS = PresentationCaps(
    max_slides=CHAT_PRESENTATION_SLIDE_CAP,
    max_pictures=CHAT_PRESENTATION_PICTURE_CAP,
    max_picture_bytes=CHAT_PRESENTATION_PICTURE_BYTES,
    max_image_pixels=CHAT_PRESENTATION_MAX_IMAGE_PIXELS,
    max_entries=_MAX_ENTRIES,
    max_uncompressed_bytes=_MAX_UNCOMPRESSED_BYTES,
    memory_limit_bytes=CHAT_PRESENTATION_MEMORY_LIMIT_BYTES,
    picture_long_edge_px=_PICTURE_LONG_EDGE_PX,
    picture_part_bytes=_PICTURE_PART_BYTES,
)

Container = Literal["pptx", "ppt", "other"]


class PresentationAttachmentError(Exception):
    """A deck that was not attached: *status* and the *message* the user reads."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def sniff(content: bytes) -> Container:
    """What the bytes are, whatever the file was called: a zip package, an OLE2 compound file, or neither."""
    if content.startswith(_ZIP_MAGIC):
        return "pptx"
    if content.startswith(_OLE_MAGIC):
        return "ppt"
    return "other"


def _refusal_message(file_name: str, refused: PresentationRefused) -> PresentationAttachmentError:
    reason = refused.reason
    if reason == "encrypted":
        return PresentationAttachmentError(
            400, f"{file_name} is password-protected, so it can't be read. Remove the password and attach it again.",
        )
    if reason == "not_presentation":
        return PresentationAttachmentError(
            400, f"{file_name} isn't a PowerPoint file. Attach a .pptx file, or export it as a PDF and attach that.",
        )
    if reason == "too_many_slides":
        return PresentationAttachmentError(
            400,
            f"{file_name} has {refused.count} slides, more than the {CHAT_PRESENTATION_SLIDE_CAP} slides a "
            "presentation can have when attached to a message. Attach a part of it, or add it to a knowledge base.",
        )
    if reason in ("too_complex", "too_heavy"):
        return PresentationAttachmentError(422, too_heavy(file_name))
    return PresentationAttachmentError(400, unreadable(file_name))


def unreadable(file_name: str) -> str:
    return f"Couldn't read {file_name}. It may be damaged. Open it in PowerPoint, save a fresh copy, and attach that."


def too_heavy(file_name: str) -> str:
    return (
        f"{file_name} is too large or complex to read right now, so it wasn't attached. "
        "Try again, or split it into smaller files and attach those."
    )


def too_slow(file_name: str) -> str:
    return (
        f"{file_name} took too long to read, so it wasn't attached. "
        "Try again, attach fewer slides, or add it to a knowledge base."
    )


def busy(file_name: str) -> str:
    return f"{file_name} wasn't attached because other presentations are being read right now. Try again in a minute."


def legacy_unsupported(file_name: str) -> str:
    return (
        f"{file_name} is an older PowerPoint (.ppt) file, which can't be attached. "
        "Save it as .pptx in PowerPoint and attach that."
    )


def preflight(content: bytes, file_name: str, *, record_id: str) -> int:
    """The deck's slide count; raises :class:`PresentationAttachmentError` for a deck that will never be read.

    On the event loop, before the bytes are stored: the first bytes and the zip directory only.
    """
    started = time.monotonic()
    container = sniff(content)
    try:
        if container == "ppt":
            # A password turns a .pptx into an OLE2 file: say so rather than call it an old deck.
            if has_encrypted_package(content):
                raise PresentationRefused("encrypted")
            raise PresentationAttachmentError(400, legacy_unsupported(file_name))
        if container != "pptx":
            raise PresentationRefused("not_presentation")
        slides = package_facts(content, CAPS)
    except PresentationRefused as refused:
        _log_phase("preflight", record_id, started, len(content), outcome=refused.reason)
        raise _refusal_message(file_name, refused) from refused
    except PresentationAttachmentError:
        _log_phase("preflight", record_id, started, len(content), outcome="legacy")
        raise
    _log_phase("preflight", record_id, started, len(content), outcome="ok", slides=slides)
    return slides


# One gate per event loop: an asyncio semaphore belongs to the loop it is first used on.
_gates: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = weakref.WeakKeyDictionary()


def _gate() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    gate = _gates.get(loop)
    if gate is None:
        gate = _gates[loop] = asyncio.Semaphore(_POOL.workers)
    return gate


async def read_presentation(
    content: bytes, file_name: str, *, deadline: float, record_id: str,
) -> BlocksContainer:
    """The deck's blocks, read in a worker of the deck pool before *deadline* (the loop's clock).

    Raises :class:`PresentationAttachmentError`. A cancelled call kills the worker reading the deck.
    """
    from app.services.messaging.consumer_concurrency import ParseAdmissionTimeout

    loop = asyncio.get_running_loop()
    started = time.monotonic()
    gate = _gate()
    try:
        async with asyncio.timeout_at(max(loop.time(), deadline - _PARSE_RESERVE_S)):
            await gate.acquire()
    except TimeoutError as exc:
        _log_phase("parse", record_id, started, len(content), outcome="busy")
        raise PresentationAttachmentError(503, busy(file_name)) from exc
    try:
        async with asyncio.timeout_at(deadline):
            blocks = await parse_pool.submit_dedicated(
                _POOL, presentation_to_blocks, content, CAPS,
                label=f"chat attachment {record_id}", size=len(content),
                timeout=max(1.0, deadline - loop.time()), kind=_PARSE_KIND,
                # Capacity gets what the worker gate gets: a deck that has not started by then is told "busy".
                admission_timeout=max(0.0, deadline - _PARSE_RESERVE_S - loop.time()),
            )
    except PresentationRefused as refused:
        _log_phase("parse", record_id, started, len(content), outcome=refused.reason, cause=refused.cause or "-")
        raise _refusal_message(file_name, refused) from refused
    except TimeoutError as exc:
        _log_phase("parse", record_id, started, len(content), outcome="timed_out")
        raise PresentationAttachmentError(422, too_slow(file_name)) from exc
    except ParseWorkerError as exc:
        _log_phase("parse", record_id, started, len(content), outcome=exc.cause)
        if exc.cause == "timed_out":
            raise PresentationAttachmentError(422, too_slow(file_name)) from exc
        if exc.cause in ("no_worker", "pool_closed", "unavailable"):
            raise PresentationAttachmentError(
                503, f"{file_name} wasn't attached because presentations can't be read on this server right now. "
                "Try again later, or attach it as a PDF.",
            ) from exc
        raise PresentationAttachmentError(422, too_heavy(file_name)) from exc
    except ParseAdmissionTimeout as exc:
        _log_phase("parse", record_id, started, len(content), outcome="no_capacity")
        raise PresentationAttachmentError(503, busy(file_name)) from exc
    except (MemoryError, BrokenProcessPool) as exc:
        _log_phase("parse", record_id, started, len(content), outcome="out_of_memory")
        raise PresentationAttachmentError(422, too_heavy(file_name)) from exc
    except asyncio.CancelledError:
        _log_phase("parse", record_id, started, len(content), outcome="cancelled")
        raise
    except Exception as exc:
        _log_phase("parse", record_id, started, len(content), outcome="failed", error=type(exc).__name__)
        raise PresentationAttachmentError(400, unreadable(file_name)) from exc
    finally:
        gate.release()
    images = sum(1 for block in blocks.blocks if block.type.value == "image")
    _log_phase("parse", record_id, started, len(content), outcome="ok", blocks=len(blocks.blocks), pictures=images)
    return blocks


def _log_phase(phase: str, record_id: str, started: float, size: int, *, outcome: str, **facts: object) -> None:
    log_event(
        logger, "chat_attachment.presentation",
        level=logging.DEBUG if outcome in ("ok", "cancelled") else logging.INFO,
        phase=phase, outcome=outcome, record_id=record_id, size_bytes=size,
        duration_ms=int((time.monotonic() - started) * 1000), **facts,
    )
