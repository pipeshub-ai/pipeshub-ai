"""Async LibreOffice document conversion.

DocParser, PPTParser and XLSParser each convert legacy Office formats
(.doc/.ppt/.xls), and OpenDocument text and RTF, to their OOXML equivalents via headless LibreOffice before
handing off to the OOXML-capable parser. The conversion uses
``asyncio.create_subprocess_exec`` so LibreOffice's ~seconds-long runtime
neither blocks the event loop nor occupies a slot in a bounded thread pool.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import os
import signal
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from app.core.org_context import spawn_detached, spawn_in_request
from app.exceptions.indexing_exceptions import DocumentProcessingError
from app.services.llm_gateway.limiter import CrossLoopSemaphore
from app.services.parsing.interface import (
    ParseError,
    ParseErrorCode,
    UnsupportedFormatError,
)
from app.utils.env_config import env_int
from app.utils.untrusted_process import bare_environment
from app.utils.user_errors import unsupported_file_type

if TYPE_CHECKING:
    from collections.abc import Iterator

LIBREOFFICE_CONVERT_TIMEOUT_SECONDS = 60
_STOP_GRACE_SECONDS = 5.0
# Each LibreOffice process takes a few hundred MB; callers without their own
# gate (agent file tools, Gmail and Drive PDF previews) would otherwise start
# one per concurrent request. Shared by every event loop and by both
# conversion paths (here and pdf_stream_conversion) in the process.
conversion_slots = CrossLoopSemaphore(
    max(1, env_int("LIBREOFFICE_MAX_CONCURRENT_CONVERSIONS", max(1, (os.cpu_count() or 2) // 2)))
)
# A document of a user is opened with no macros, and nothing it links to is loaded: neither an address the service can
# reach nor a file of its host. The release we ship follows no link in a headless run anyway; another one may.
_SETTINGS = (
    ("Common/Security/Scripting", "DisableMacrosExecution", "true"),
    ("Common/Security/Scripting", "MacroSecurityLevel", "3"),  # signed macros of trusted places only
    ("Common/Security/Scripting", "BlockUntrustedRefererLinks", "true"),
    ("Writer/Content/Update", "Link", "0"),  # never
    ("Calc/Content/Update", "Link", "1"),  # never
)
_PROFILE = (
    '<?xml version="1.0" encoding="UTF-8"?>\n<oor:items xmlns:oor="http://openoffice.org/2001/registry">'
    + "".join(
        f'<item oor:path="/org.openoffice.Office.{path}"><prop oor:name="{name}" oor:op="fuse">'
        f"<value>{value}</value></prop></item>"
        for path, name, value in _SETTINGS
    )
    + "</oor:items>\n"
)
# Printed by LibreOffice (desktop/source/app/dispatchwatcher.cxx) when loading
# the input leaves no document: a damaged file, but also a missing import filter
# or an I/O error, so it only blames the file once the probe below passes.
_SOURCE_NOT_LOADED = "source file could not be loaded"

logger = logging.getLogger(__name__)

_FLAT_ODF = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<office:document xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
    'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" '
    'xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0" '
    'xmlns:draw="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0" '
    'office:version="1.2" office:mimetype="application/vnd.oasis.opendocument.{kind}">'
    "<office:body>{body}</office:body></office:document>"
)
_FODT = _FLAT_ODF.format(kind="text", body="<office:text><text:p>probe</text:p></office:text>")
_FODS = _FLAT_ODF.format(
    kind="spreadsheet",
    body='<office:spreadsheet><table:table table:name="S"><table:table-row><table:table-cell>'
    "<text:p>probe</text:p></table:table-cell></table:table-row></table:table></office:spreadsheet>",
)
_FODP = _FLAT_ODF.format(
    kind="presentation", body='<office:presentation><draw:page draw:name="p1"/></office:presentation>'
)

# A known-good file of each input format is made by exporting a flat ODF sample
# to it, so the probe needs no binary fixtures and exercises the same component.
_PROBE_SAMPLES: dict[str, tuple[str, str]] = {
    "doc": ("fodt", _FODT),
    "xls": ("fods", _FODS),
    "ppt": ("fodp", _FODP),
    "odt": ("fodt", _FODT),
    "rtf": ("fodt", _FODT),
}
# Formats previewed as PDF that indexing does not convert with LibreOffice.
_PREVIEW_PROBE_SAMPLES: dict[str, tuple[str, str]] = {
    "docx": ("fodt", _FODT),
    "pptx": ("fodp", _FODP),
}
# Formats LibreOffice can write but not open, in any release (its only EPUB
# filter is export-only). Converting from them is refused before LibreOffice
# runs, as an unsupported format rather than a retryable failure.
_IMPORT_UNSUPPORTED = frozenset({"epub"})

# A passing probe is kept for the life of the process. A failing one is retried
# after a while, so one bad moment does not keep every file of that type retrying.
_PROBE_FAILURE_TTL_SECONDS = 300.0
# A refusal that is final for the caller needs a recent answer: the host may have failed since.
_RECENT_PROBE_SECONDS = 60.0
_format_probe_results: dict[tuple[str, str], tuple[bool, float]] = {}
_probes_in_flight: dict[tuple[str, str], asyncio.Task[bool]] = {}
# The known-good file a probe made of each input format, so a probe of a kept profile needs one run, not two.
_probe_samples: dict[str, bytes] = {}


class LibreOfficeCouldNotReadFileError(DocumentProcessingError):
    """LibreOffice ran but could not open or convert this particular file."""


class LibreOfficeLoadUnconfirmedError(DocumentProcessingError):
    """LibreOffice could not load this file, and the caller asked not to wait here for the probe that tells a
    damaged file from a broken install (``probe=False``): :func:`known_good_file_converts` answers that."""


class LibreOfficeNotInstalledError(DocumentProcessingError):
    """There is no ``libreoffice`` on this host (the native bundle, a from-source setup)."""


@contextmanager
def unreadable_file_as_parse_error(input_ext: str) -> Iterator[None]:
    """Report a file LibreOffice cannot read as a parse failure of that file.

    Left as a plain exception it reaches the parsing service as a 500, which
    the indexer retries and counts against its circuit breaker as an outage.
    Every other LibreOffice failure (not installed, timed out, killed, profile
    or disk errors) propagates unchanged: the parsing service answers it with
    a 500 and the indexer retries it, while an in-process caller sees a
    DocumentProcessingError, which the message error classifier treats as
    terminal.
    """
    try:
        yield
    except LibreOfficeCouldNotReadFileError as exc:
        raise ParseError(
            ParseErrorCode.PARSE_FAILED,
            f"LibreOffice could not read this .{input_ext} file. It may be damaged "
            f"or not really a .{input_ext} file. Open it in the app that made it, "
            "save a fresh copy, and upload it again.",
            details=exc.details,
        ) from exc


def _leads_own_group(process: asyncio.subprocess.Process) -> bool:
    # Group 0 is our own and group 1 is init's (a MagicMock pid indexes as 1):
    # killpg on either takes down far more than this conversion.
    pid = process.pid
    return type(pid) is int and pid > 1 and pid != os.getpgrp()


def _signal(process: asyncio.subprocess.Process, sig: signal.Signals, *, group: bool) -> None:
    with contextlib.suppress(ProcessLookupError):
        if group:
            os.killpg(process.pid, sig)
        elif sig == signal.SIGKILL:
            process.kill()
        else:
            process.terminate()


async def stop_process(process: asyncio.subprocess.Process) -> None:
    """Terminate, then kill, ``process`` and, when it was spawned with
    ``start_new_session=True``, its whole process group, never waiting without a bound.

    The launcher (oosplash) is not the converter: killing it alone leaves
    soffice.bin running, so a group is killed even when the launcher has
    already exited. A process without its own group is killed only if it
    outlives the grace period.

    Callers run this while handling a cancellation, then release the
    conversion slot and remove the temp dir. A further cancel must neither
    abort the stop between TERM and KILL nor let the caller move on before
    it ends, so it is waited out (bounded by two grace periods) and the
    cancellation is raised afterwards.
    """
    stop = spawn_in_request(_stop_process(process), name="libreoffice-stop")
    cancelled: asyncio.CancelledError | None = None
    while True:
        try:
            await asyncio.shield(stop)
            break
        except asyncio.CancelledError as exc:
            if stop.done():
                raise
            cancelled = exc
    if cancelled is not None:
        raise cancelled


async def _stop_process(process: asyncio.subprocess.Process) -> None:
    group = _leads_own_group(process)
    _signal(process, signal.SIGTERM, group=group)
    try:
        await asyncio.wait_for(process.wait(), timeout=_STOP_GRACE_SECONDS)
        if not group:
            return
    except asyncio.TimeoutError:
        pass
    _signal(process, signal.SIGKILL, group=group)
    with contextlib.suppress(asyncio.TimeoutError):
        await asyncio.wait_for(process.wait(), timeout=_STOP_GRACE_SECONDS)


def safe_profile(directory: Path) -> str:
    """The address of a LibreOffice profile in *directory* for opening untrusted files, made there when it is new."""
    settings = directory / "user" / "registrymodifications.xcu"
    if not settings.exists():
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text(_PROFILE)
    return directory.as_uri()


def office_environment() -> dict[str, str]:
    """What LibreOffice sees of the service's environment: none of its secrets."""
    return bare_environment("SAL_USE_VCLPLUGIN", "JAVA_HOME")


async def _run_subprocess(*args: str) -> tuple[int, bytes]:
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await proc.communicate()
    return proc.returncode or 0, stderr


@dataclass
class _Run:
    returncode: int | None
    stdout: str
    stderr: str
    output: bytes | None


async def _run_libreoffice(
    binary: bytes, input_ext: str, output_ext: str, stem: str = "input", profile_dir: Path | None = None,
) -> _Run:
    with tempfile.TemporaryDirectory() as temp_dir:
        input_path = os.path.join(temp_dir, f"{stem}.{input_ext}")
        output_path = os.path.join(temp_dir, f"{stem}.{output_ext}")

        await asyncio.to_thread(Path(input_path).write_bytes, binary)

        # A private profile per conversion: runs that share the default profile
        # lock each other out, and the loser fails or exits having written nothing.
        # A caller that never runs two at once may keep one (*profile_dir*): creating it costs seconds.
        profile_url = await asyncio.to_thread(safe_profile, profile_dir or Path(temp_dir, "lo-profile"))
        async with conversion_slots.slot():
            convert_proc = await asyncio.create_subprocess_exec(
                "libreoffice",
                f"-env:UserInstallation={profile_url}",
                "--headless",
                "--convert-to",
                output_ext,
                "--outdir",
                temp_dir,
                input_path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=office_environment(),
                start_new_session=True,
            )
            try:
                stdout, stderr = await asyncio.wait_for(
                    convert_proc.communicate(), timeout=LIBREOFFICE_CONVERT_TIMEOUT_SECONDS
                )
            except asyncio.TimeoutError as e:
                await stop_process(convert_proc)
                raise DocumentProcessingError(
                    f"LibreOffice conversion timed out after {LIBREOFFICE_CONVERT_TIMEOUT_SECONDS} seconds",
                    details={"timeout": f"{LIBREOFFICE_CONVERT_TIMEOUT_SECONDS}s"},
                ) from e
            except asyncio.CancelledError:
                # temp_dir is removed next; LibreOffice must not outlive it.
                await stop_process(convert_proc)
                raise

        output = None
        if os.path.exists(output_path):
            output = await asyncio.to_thread(Path(output_path).read_bytes)
        return _Run(
            returncode=convert_proc.returncode,
            stdout=(stdout or b"").decode("utf-8", errors="replace"),
            stderr=(stderr or b"").decode("utf-8", errors="replace"),
            output=output,
        )


def source_not_loaded(stderr: str) -> bool:
    """Whether LibreOffice said it could not load its input file."""
    return _SOURCE_NOT_LOADED in stderr


async def can_convert_known_good_file(input_ext: str, output_ext: str) -> bool:
    """Whether a failure to load is about the file: True only when LibreOffice on
    this host is seen, within the last minute, to convert a known-good *input_ext* file."""
    return await _libreoffice_can_convert(input_ext, output_ext, success_ttl=_RECENT_PROBE_SECONDS) is True


async def known_good_file_converts(input_ext: str, output_ext: str, *, profile_dir: Path | None = None) -> bool:
    """Whether LibreOffice on this host converts a known-good *input_ext* file to *output_ext*: the probe a
    ``probe=False`` caller runs on its own deadline, sharing its cached answer with every other caller.

    With *profile_dir*, whether it does so through that kept profile, whose own I/O error also reads as a load
    failure. That answer is about the profile, not the install, so it neither reads nor writes the shared cache;
    the caller must hold the profile, as for :func:`convert_with_libreoffice`."""
    if profile_dir is None:
        return await _libreoffice_can_convert(input_ext, output_ext) is True
    sample = _PROBE_SAMPLES.get(input_ext) or _PREVIEW_PROBE_SAMPLES.get(input_ext)
    if sample is None:
        return False
    return await _probe_profile(input_ext, output_ext, sample, profile_dir)


async def _libreoffice_can_convert(
    input_ext: str, output_ext: str, *, success_ttl: float = math.inf
) -> bool | None:
    """Whether LibreOffice on this host converts a known-good *input_ext* file
    to *output_ext*, or None when there is no sample to check that format with.
    Only run after a conversion has already failed."""
    sample = _PROBE_SAMPLES.get(input_ext) or _PREVIEW_PROBE_SAMPLES.get(input_ext)
    if sample is None:
        return None
    key = (input_ext, output_ext)
    now = time.monotonic()
    cached = _format_probe_results.get(key)
    if cached is not None and now - cached[1] < (success_ttl if cached[0] else _PROBE_FAILURE_TTL_SECONDS):
        return cached[0]

    # Files that fail together share one probe.
    loop = asyncio.get_running_loop()
    probe = _probes_in_flight.get(key)
    if probe is None or probe.done() or probe.get_loop() is not loop:
        # Detached: its answer serves every caller, so it runs in none of their contexts.
        probe = spawn_detached(_probe_format(key, sample), name="libreoffice-probe")
        _probes_in_flight[key] = probe
    return await asyncio.shield(probe)


async def _probe_format(key: tuple[str, str], sample: tuple[str, str]) -> bool:
    input_ext, output_ext = key
    sample_ext, sample_text = sample
    ok = False
    try:
        made = await _run_libreoffice(sample_text.encode("utf-8"), sample_ext, input_ext, stem="probe")
        if made.returncode == 0 and made.output:
            _probe_samples[input_ext] = made.output
            read = await _run_libreoffice(made.output, input_ext, output_ext, stem="probe")
            ok = read.returncode == 0 and read.output is not None
    # Any failure here, expected or not, means support could not be confirmed.
    except Exception:
        logger.debug("LibreOffice probe for .%s -> .%s raised", input_ext, output_ext, exc_info=True)
    _format_probe_results[key] = (ok, time.monotonic())
    return ok


async def _probe_profile(input_ext: str, output_ext: str, sample: tuple[str, str], profile_dir: Path) -> bool:
    sample_ext, sample_text = sample
    try:
        made = _probe_samples.get(input_ext)
        if made is None:
            run = await _run_libreoffice(
                sample_text.encode("utf-8"), sample_ext, input_ext, stem="probe", profile_dir=profile_dir,
            )
            if run.returncode != 0 or not run.output:
                return False
            made = run.output
        read = await _run_libreoffice(made, input_ext, output_ext, stem="probe", profile_dir=profile_dir)
        return read.returncode == 0 and read.output is not None
    except Exception:
        logger.debug("LibreOffice probe of a kept profile for .%s -> .%s raised", input_ext, output_ext, exc_info=True)
        return False


async def convert_with_libreoffice(
    binary: bytes, input_ext: str, output_ext: str, *, probe: bool = True, profile_dir: Path | None = None,
) -> bytes:
    """Convert *binary* from *input_ext* to *output_ext* via headless LibreOffice.

    Runs the LibreOffice subprocess without blocking the calling event loop.
    Temp-file I/O runs on the default executor so it doesn't block the loop
    either.

    *probe* False leaves the known-good-file probe after a load failure to the caller, for one (a chat upload) that
    must bound the wait for it by its own deadline: the failure is then ``LibreOfficeLoadUnconfirmedError``, and
    :func:`known_good_file_converts` tells whether the file is to blame. *profile_dir* reuses a LibreOffice profile; never pass one that two
    conversions can use at once.

    Raises:
        UnsupportedFormatError: *input_ext* is a format LibreOffice cannot open
            in any release (EPUB); LibreOffice is not started.
        LibreOfficeCouldNotReadFileError: LibreOffice could not load this file
            (its "could not be loaded" message, or a clean exit with no output
            and no other diagnostics), and it does load a known-good file of
            the same format on this host.
        LibreOfficeLoadUnconfirmedError: with *probe* False, LibreOffice
            could not load this file; it is not yet known whether it loads
            this format at all.
        DocumentProcessingError: LibreOffice is missing, times out, is killed,
            cannot load this format at all, or fails for any other reason.
    """
    if input_ext in _IMPORT_UNSUPPORTED:
        raise UnsupportedFormatError(input_ext, unsupported_file_type(input_ext))

    which_code, which_stderr = await _run_subprocess("which", "libreoffice")
    if which_code != 0:
        raise LibreOfficeNotInstalledError(
            "LibreOffice is not installed. Please install it using: sudo apt-get install libreoffice",
            details={"stderr": which_stderr.decode("utf-8", errors="replace")},
        )

    run = await _run_libreoffice(binary, input_ext, output_ext, profile_dir=profile_dir)
    returncode = run.returncode
    details = {"exit_code": returncode, "stdout": run.stdout, "stderr": run.stderr}
    if returncode is not None and returncode < 0:
        raise DocumentProcessingError(
            f"LibreOffice was stopped by signal {-returncode} while converting to .{output_ext}",
            details=details,
        )
    if returncode == 0 and run.output is not None:
        return run.output

    if returncode != 0:
        message = f"LibreOffice conversion to .{output_ext} failed (exit code {returncode})"
    else:
        message = f"{output_ext.upper()} conversion failed - output file not found"

    # Anything other than LibreOffice's own load-failure message (a profile or
    # disk problem, a crash, a failed export) is about the host, not the file.
    load_failed = source_not_loaded(run.stderr)
    if not load_failed and (returncode != 0 or run.stderr.strip()):
        raise DocumentProcessingError(message, details=details)

    if not probe:
        raise LibreOfficeLoadUnconfirmedError(message, details=details)
    can_convert = await _libreoffice_can_convert(input_ext, output_ext)
    if can_convert is None:
        raise DocumentProcessingError(
            f"{message}; there is no known-good .{input_ext} sample to tell a damaged file "
            "from a LibreOffice problem, so it is treated as retryable",
            details=details,
        )
    if not can_convert:
        logger.warning(
            "LibreOffice could not convert a known-good .%s sample to .%s on this server, "
            "so the LibreOffice component that reads .%s files looks missing or broken. "
            "These files will be retried instead of being marked damaged.",
            input_ext, output_ext, input_ext,
        )
        raise DocumentProcessingError(
            f"{message}; LibreOffice on this server could not convert a known-good .{input_ext} file either",
            details=details,
        )
    raise LibreOfficeCouldNotReadFileError(message, details=details)
