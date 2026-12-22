"""PowerPoint decks attached to a chat message: checked when they arrive, read in a worker pool of their own.

The query service must keep answering everyone else while a deck is read, so nothing heavy runs here:

* :func:`preflight` runs on the event loop before the bytes are stored. It reads the first bytes and the zip's central
  directory only (milliseconds whatever the size) and refuses what will never be read: a file that is not a deck, a
  password-protected one, one past the slide cap or the package bounds.
* A legacy .ppt is first converted to .pptx by LibreOffice, one conversion at a time per process (each takes about
  half a gigabyte), as a subprocess the deadline or a cancel kills.
* :func:`read_presentation` reads the deck in a worker of ``_POOL``, a pool kept for decks, so a deck never queues
  another user's PDF and is never queued behind one. A gate in front of it bounds how long a deck waits for a worker,
  and the upload's deadline bounds the whole read: when either runs out, or the upload is cancelled, the worker is
  killed and the user is told what happened.

The limits are constants (a decision each, not a setting). Logs carry the record id and the request's correlation
id, never the file's name or content.
"""
from __future__ import annotations

import asyncio
import atexit
import logging
import os
import shutil
import tempfile
import time
import weakref
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from app.config import file_types
from app.modules.parsers import parse_pool
from app.modules.parsers.encryption import ole_stream_names
from app.modules.parsers.parse_pool import DedicatedPool, ParseWorkerError
from app.modules.parsers.pptx.chat_presentation import (
    PresentationCaps,
    PresentationRefused,
    package_facts,
    presentation_to_blocks,
)
from app.modules.transformers.image_description import DEFAULT_MAX_IMAGES_PER_RECORD
from app.services.resource_governor.kinds import ParseKind
from app.utils.libreoffice_convert import (
    LibreOfficeCouldNotReadFileError,
    LibreOfficeLoadUnconfirmedError,
    LibreOfficeNotInstalledError,
    convert_with_libreoffice,
    known_good_file_converts,
)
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
# LibreOffice conversions of chat decks at once in each query process; a conversion holds about 0.5 GB.
_CONVERSIONS = 1
# Left of the upload's deadline when a conversion must have ended, so the converted deck can still be read.
_CONVERT_RESERVE_S = 5.0
# The least a conversion is given to run: a .ppt that would get its turn later is told the service is busy.
_CONVERT_MIN_S = 5.0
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


def unavailable(file_name: str) -> str:
    return (
        f"{file_name} wasn't attached because presentations can't be read on this server right now. "
        "Try again later, or attach it as a PDF."
    )


def legacy_unsupported(file_name: str) -> str:
    return (
        f"{file_name} is an older PowerPoint (.ppt) file, which this server can't read. "
        "Save it as .pptx in PowerPoint and attach that."
    )


def legacy_unreadable(file_name: str) -> str:
    return (
        f"Couldn't read {file_name}. It may be damaged or password-protected. "
        "Open it in PowerPoint, save it as .pptx, and attach that."
    )


def _legacy_facts(content: bytes) -> None:
    """Refuse an OLE2 file that is not a readable, unencrypted PowerPoint 97-2003 deck, from its directory alone."""
    streams = ole_stream_names(content)
    if streams is None:
        raise PresentationRefused("malformed")
    # A password turns a .pptx into an OLE2 file holding an EncryptedPackage; a .ppt saved with one may also
    # encrypt its properties into EncryptedSummary. A password that hides neither is LibreOffice's load failure.
    if "EncryptedPackage" in streams or "EncryptedSummary" in streams:
        raise PresentationRefused("encrypted")
    if "PowerPoint Document" not in streams:
        raise PresentationRefused("not_presentation")


def preflight(content: bytes, file_name: str, *, record_id: str) -> int | None:
    """The deck's slide count (None for a .ppt, whose slides are counted once converted); raises
    :class:`PresentationAttachmentError` for a deck that will never be read.

    On the event loop, before the bytes are stored: the first bytes and the zip or OLE2 directory only. The bytes
    decide which reader runs, whatever the file is called.
    """
    started = time.monotonic()
    container = sniff(content)
    slides: int | None = None
    try:
        if container == "ppt":
            _legacy_facts(content)
        elif container == "pptx":
            slides = package_facts(content, CAPS)
        else:
            raise PresentationRefused("not_presentation")
    except PresentationRefused as refused:
        _log_phase("preflight", record_id, started, len(content), outcome=refused.reason, container=container)
        raise _refusal_message(file_name, refused) from refused
    _log_phase("preflight", record_id, started, len(content), outcome="ok", container=container, slides=slides)
    return slides


# Gates per event loop: an asyncio semaphore belongs to the loop it is first used on.
_gates: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, asyncio.Semaphore]] = weakref.WeakKeyDictionary()


def _gate(name: str = "parse") -> asyncio.Semaphore:
    gates = _gates.setdefault(asyncio.get_running_loop(), {})
    if name not in gates:
        gates[name] = asyncio.Semaphore(_POOL.workers if name == "parse" else _CONVERSIONS)
    return gates[name]


_PROFILE_PREFIX = "pipeshub-chat-lo-"


class _Profile:
    """One LibreOffice profile per event loop, whose convert gate runs its chat conversions one at a time: two loops
    must not share one, as two runs at once lock each other out of it.

    Creating a profile costs a conversion seconds (4 s with one kept against 9 s fresh, measured), so it is kept,
    and dropped after any conversion that did not end cleanly: a killed LibreOffice can leave it locked. Every
    profile this process made is removed when it exits, and the first one it makes sweeps away those of a process
    that died without exiting cleanly (their names carry the owner's pid).
    """

    _paths: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Path] = weakref.WeakKeyDictionary()
    # Every profile made here, kept after its loop is gone: the weak map above loses the entry, not the folder.
    _made: set[Path] = set()
    _exit_registered = False

    @classmethod
    def current(cls) -> Path | None:
        return cls._paths.get(asyncio.get_running_loop())

    @classmethod
    def get(cls) -> Path:
        loop = asyncio.get_running_loop()
        path = cls._paths.get(loop)
        if path is None or not path.exists():
            if not cls._exit_registered:
                cls._exit_registered = True
                atexit.register(cls.drop)
                cls._sweep_dead_owners()
            path = cls._paths[loop] = Path(tempfile.mkdtemp(prefix=f"{_PROFILE_PREFIX}{os.getpid()}-"))
            cls._made.add(path)
        return path

    @classmethod
    def drop(cls) -> None:
        """This loop's profile; every profile this process made when called outside a loop (at exit)."""
        try:
            paths = [cls._paths.pop(asyncio.get_running_loop(), None)]
        except RuntimeError:
            paths, cls._paths = list(cls._made), weakref.WeakKeyDictionary()
        for path in paths:
            if path is not None:
                cls._made.discard(path)
                shutil.rmtree(path, ignore_errors=True)

    @staticmethod
    def _sweep_dead_owners() -> None:
        for path in Path(tempfile.gettempdir()).glob(f"{_PROFILE_PREFIX}*"):
            owner = path.name.removeprefix(_PROFILE_PREFIX).split("-", 1)[0]
            if owner.isdigit() and not _alive(int(owner)):
                shutil.rmtree(path, ignore_errors=True)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:  # PermissionError: someone else's process, alive
        return True
    return True


async def _convert_legacy(content: bytes, file_name: str, *, deadline: float, record_id: str) -> bytes:
    """The .ppt as a .pptx, converted by LibreOffice before *deadline* (less the time reading it needs)."""
    loop = asyncio.get_running_loop()
    started = time.monotonic()
    end = deadline - _CONVERT_RESERVE_S
    gate = _gate("convert")

    def too_late() -> PresentationAttachmentError:
        _log_phase("convert", record_id, started, len(content), outcome="busy")
        return PresentationAttachmentError(503, busy(file_name))

    # A free gate admits without suspending, so the timeout below never fires there: the time left is
    # checked on both sides of the admission.
    if end - loop.time() < _CONVERT_MIN_S:
        raise too_late()
    try:
        async with asyncio.timeout_at(end - _CONVERT_MIN_S):
            await gate.acquire()
    except TimeoutError as exc:
        raise too_late() from exc
    if end - loop.time() < _CONVERT_MIN_S:
        gate.release()
        raise too_late()
    clean = False
    try:
        profile = _Profile.get()
        async with asyncio.timeout_at(end):
            converted = await convert_with_libreoffice(content, "ppt", "pptx", probe=False, profile_dir=profile)
        clean = True
    except LibreOfficeNotInstalledError as exc:
        clean = True
        _log_phase("convert", record_id, started, len(content), outcome="not_installed")
        raise PresentationAttachmentError(400, legacy_unsupported(file_name)) from exc
    except LibreOfficeCouldNotReadFileError as exc:
        clean = True
        _log_phase("convert", record_id, started, len(content), outcome="unreadable")
        raise PresentationAttachmentError(400, legacy_unreadable(file_name)) from exc
    except LibreOfficeLoadUnconfirmedError as exc:
        # Still holding the gate: the probe reads this profile, which no other conversion may use meanwhile.
        refused, clean = await _not_loaded(
            file_name, profile=profile, end=end, record_id=record_id, started=started, size=len(content),
        )
        raise refused from exc
    except TimeoutError as exc:
        _log_phase("convert", record_id, started, len(content), outcome="timed_out")
        raise PresentationAttachmentError(422, too_slow(file_name)) from exc
    except asyncio.CancelledError:
        _log_phase("convert", record_id, started, len(content), outcome="cancelled")
        raise
    except Exception as exc:
        # LibreOffice killed or crashed, or its profile not made: the server failed, not the file.
        _log_phase("convert", record_id, started, len(content), outcome="failed", error=type(exc).__name__)
        raise PresentationAttachmentError(503, unavailable(file_name)) from exc
    finally:
        if not clean:
            _Profile.drop()
        gate.release()
    _log_phase("convert", record_id, started, len(content), outcome="ok", converted_bytes=len(converted))
    return converted


async def _not_loaded(
    file_name: str, *, profile: Path, end: float, record_id: str, started: float, size: int,
) -> tuple[PresentationAttachmentError, bool]:
    """The answer to a deck LibreOffice did not load, and whether *profile* is fit to keep.

    A broken Impress filter or an I/O error in the kept profile also reads as a load failure, so the deck is blamed
    only once a known-good .ppt converts here, through that same profile. The install's half of the probe is cached
    for the process, and one still running at *end* goes on to answer the next deck; the profile's half is this
    deck's own, and a profile it fails, or cuts short at *end*, is dropped."""
    keep = True
    try:
        async with asyncio.timeout_at(end):
            if not await known_good_file_converts("ppt", "pptx"):
                outcome = "probe_failed"
            else:
                # A run on the profile cut short may leave it locked.
                keep = False
                keep = await known_good_file_converts("ppt", "pptx", profile_dir=profile)
                outcome = "unreadable" if keep else "profile_failed"
    except TimeoutError:
        outcome = "probe_timed_out"
    except asyncio.CancelledError:
        _log_phase("convert", record_id, started, size, outcome="cancelled")
        raise
    _log_phase("convert", record_id, started, size, outcome=outcome)
    if outcome == "unreadable":
        return PresentationAttachmentError(400, legacy_unreadable(file_name)), keep
    return PresentationAttachmentError(503, unavailable(file_name)), keep


async def read_presentation(
    content: bytes, file_name: str, *, deadline: float, record_id: str,
) -> BlocksContainer:
    """The deck's blocks, read in a worker of the deck pool before *deadline* (the loop's clock); a .ppt is converted
    first.

    Raises :class:`PresentationAttachmentError`. A cancelled call kills the worker reading the deck, or LibreOffice.
    """
    from app.services.messaging.consumer_concurrency import ParseAdmissionTimeout

    loop = asyncio.get_running_loop()
    if sniff(content) == "ppt":
        content = await _convert_legacy(content, file_name, deadline=deadline, record_id=record_id)
        # The converted deck faces the same limits as one attached as .pptx.
        if len(content) > CHAT_PRESENTATION_MAX_BYTES:
            raise PresentationAttachmentError(422, too_heavy(file_name))
        try:
            package_facts(content, CAPS)
        except PresentationRefused as refused:
            raise _refusal_message(file_name, refused) from refused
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
            raise PresentationAttachmentError(503, unavailable(file_name)) from exc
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
