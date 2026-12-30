"""Every pdfium touch of the OCR path (classify, pre-flight, page images) runs in a process of its own: the pdfium
process. A page can decode far more than its size shows (a soft mask, a JPEG 2000 codestream larger than its
dictionary, a content stream or ICC profile that inflates when the page loads), up to 3.5 GB for one page, measured.
Such a page ends that process only; the worker that asked, the engine's model and the other pages are untouched.

Its memory is the one budget of the container, measured before each page, not assumed (``memory_budget``): the
cgroup's limit less what the container holds now, less a reserve, and never more than ``OCR_RENDER_MEMORY_MB``. The
pdfium process is held to that with an address-space limit (it runs pdfium alone, on one thread, so its address space
follows its memory), and a resident-memory poll as a backstop. Before a page is rendered its decode is estimated from
the PDF's objects (``preflight.page_cost``):
- over the ceiling: the page is ``image_too_large``, never rendered;
- over what is free now: it waits until the engine has finished the page before (no overlap), and if it still does
  not fit, it is ``memory_limit``;
- otherwise, and while the engine reads one page, the next is rendered beside it: the overlap only when both fit.
The process is the kernel's first choice when memory still runs out (``oom_score_adj`` 1000, above the parse
worker's), gets a minimal environment, is not dumpable, dies with its worker, and is stopped at the job's deadline.
The document reaches it through a pipe: no copy is written to disk.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import signal
import struct
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from typing import IO, TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

    from PIL.Image import Image

    from app.modules.ocr.limits import OcrLimits

RENDER_DPI: Final = 300
MIN_DPI: Final = 150
MAX_DPI: Final = 400
IMAGE_TOO_LARGE: Final = "image_too_large"
MEMORY_LIMIT: Final = "memory_limit"
UNREADABLE_PAGE: Final = "unreadable_page"
# A line crop that the page pixel cap would leave too small to read: nothing is rendered.
PAGE_TOO_LARGE: Final = "page_too_large"
_MIB: Final = 1 << 20
# Left free under every budget: the service's own growth and the worker's between two polls.
RESERVE_BYTES: Final = 128 * _MIB
# What an OCR engine adds while it reads one page, so a page rendered beside that read leaves it room (measured:
# OnnxTR's worker went from 0.47 to 0.82 GB reading a 200 dpi A4 page).
ENGINE_READ_BYTES: Final = 384 * _MIB
# Below this no page is worth starting.
MIN_BUDGET_BYTES: Final = 48 * _MIB
# The pdfium process's address space: what it maps now plus the page's budget and this (measured: its address
# space grew 8-10 MB more than its resident memory rendering JPEG 2000, JPEG and Flate pages of 30 MB to 2 GB).
ADDRESS_SPACE_SLACK: Final = 32 * _MIB
# A render whose resident peak came this close to its address-space limit may have had an allocation refused.
_SUSPECT_MARGIN: Final = 48 * _MIB
# The resident-memory poll stops the process only this far past its budget: the address-space limit acts first.
_POLL_SLACK: Final = 64 * _MIB
_POLL_S: Final = 0.01
# What rendering a page holds besides the images it decodes: pdfium's page and caches.
_PAGE_BASE_BYTES: Final = 32 * _MIB
# The pdfium process could not open the file at all.
_OPEN_FAILED: Final = 3
_OPEN_OUT_OF_MEMORY: Final = 4  # opening the document passed the memory it was given
# The only variables the pdfium process gets: it parses untrusted files, so none of the service's secrets.
_ENV_KEYS: Final = ("PATH", "LANG", "LC_ALL", "TZ")


@dataclass(frozen=True)
class RenderRefused:
    """In place of a page image: the page was not rendered, and why."""

    reason: str


class PageNotRead(Exception):
    """The pdfium process could not do this page: it ran out of its budget, crashed, or ran out of time."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def memory_budget(ceiling: int, *, busy: bool = False) -> int:
    """What one pdfium job may take now: the memory the container can still give (``memory_headroom``) less the
    reserve, and less what an engine adds while it reads when one is reading (``busy``); never over ``ceiling``."""
    free = memory_headroom()
    if free is None:
        return ceiling
    return max(0, min(ceiling, free - RESERVE_BYTES - (ENGINE_READ_BYTES if busy else 0)))


def memory_headroom() -> int | None:
    """Bytes this process's container can still give: for each cgroup from this process's up, its limit less what it
    holds (page cache it can drop does not count), the least of them, and never more than the host's MemAvailable.
    None when none can be read."""
    free = [value for value in (_cgroup_headroom(), _mem_available()) if value is not None]
    return min(free) if free else None


def memory_total() -> int | None:
    """The memory this process's container may use: the least cgroup limit from its cgroup up, else the host's
    MemTotal. None when neither can be read."""
    limits = [value for value in (_cgroup_limit(), _meminfo("MemTotal:")) if value is not None]
    return min(limits) if limits else None


def _v1_memory_folders(root: str) -> list[str]:
    """Under cgroup v1, this process's memory cgroup (``4:memory:/jobs/a`` in /proc/self/cgroup) and each one above
    it up to the controller's root, where they are mounted: a limit on any of them holds this process."""
    try:
        with open("/proc/self/cgroup") as lines:
            path = next((parts[2] for line in lines if len(parts := line.strip().split(":", 2)) == 3
                         and "memory" in parts[1].split(",")), "/")
    except OSError:
        path = "/"
    parts = [p for p in path.split("/") if p]
    return ["/".join([root, "memory", *parts[:depth]]) for depth in range(len(parts), -1, -1)]


def _cgroup_limit(root: str = "/sys/fs/cgroup") -> int | None:
    try:
        with open("/proc/self/cgroup") as lines:
            path = next((line.strip().split("::", 1)[1] for line in lines if line.startswith("0::")), None)
    except OSError:
        path = None
    folders = _v1_memory_folders(root) if path is None else [
        "/".join([root, *[p for p in path.split("/") if p][:depth]]) for depth in range(path.count("/") + 1)]
    best = _least_limit(folders)
    if best is None and path is not None:  # a hybrid host: the memory controller is v1 beside the v2 tree
        best = _least_limit(_v1_memory_folders(root))
    return best


def _least_limit(folders: list[str]) -> int | None:
    best: int | None = None
    for folder in folders:
        for name in ("memory.max", "memory.limit_in_bytes"):
            try:
                with open(f"{folder}/{name}") as fh:
                    raw = fh.read().strip()
            except OSError:
                continue
            if raw != "max" and raw.isdigit() and int(raw) < 1 << 60:
                best = int(raw) if best is None else min(best, int(raw))
    return best


def _cgroup_headroom(root: str = "/sys/fs/cgroup") -> int | None:
    try:
        with open("/proc/self/cgroup") as lines:
            path = next((line.strip().split("::", 1)[1] for line in lines if line.startswith("0::")), None)
    except OSError:
        path = None
    if path is None:  # cgroup v1
        return _v1_headroom(root)
    best: int | None = None
    parts = [p for p in path.split("/") if p]
    for depth in range(len(parts), -1, -1):
        free = _limit_less_used("/".join([root, *parts[:depth]]), "memory.max", "memory.current", "inactive_file")
        if free is not None:
            best = free if best is None else min(best, free)
    return best if best is not None else _v1_headroom(root)  # a hybrid host: the v1 memory controller


def _v1_headroom(root: str) -> int | None:
    free = [value for folder in _v1_memory_folders(root) if (value := _limit_less_used(
        folder, "memory.limit_in_bytes", "memory.usage_in_bytes", "total_inactive_file")) is not None]
    return min(free) if free else None


def _limit_less_used(folder: str, limit_file: str, used_file: str, cache_key: str) -> int | None:
    try:
        with open(f"{folder}/{limit_file}") as fh:
            raw = fh.read().strip()
        if raw == "max" or int(raw) >= 1 << 60:
            return None
        with open(f"{folder}/{used_file}") as fh:
            used = int(fh.read())
        cache = 0
        with open(f"{folder}/memory.stat") as fh:
            for line in fh:
                key, _, value = line.partition(" ")
                if key == cache_key:
                    cache = int(value)
        return int(raw) - max(0, used - cache)
    except (OSError, ValueError):
        return None


def _mem_available() -> int | None:
    return _meminfo("MemAvailable:")


def _meminfo(key: str) -> int | None:
    try:
        with open("/proc/meminfo") as fh:
            for line in fh:
                if line.startswith(key):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def render_scale(width_pt: float, height_pt: float, max_mpixels: float, image_dpi: float | None = None) -> float:
    """pdfium's scale for a page: the resolution of its largest picture (a scan is read at the resolution it was
    scanned at; resampling it costs Tesseract words), else 300 DPI. Within 150..400 DPI, and lower when the raster
    would pass ``max_mpixels``."""
    dpi = RENDER_DPI if image_dpi is None else min(MAX_DPI, max(MIN_DPI, image_dpi))
    area = max(width_pt, 1.0) * max(height_pt, 1.0)
    cap = math.sqrt(max_mpixels * 1_000_000 / area)
    return min(dpi / 72.0, cap)


def image_dpi(page: object) -> float | None:
    """The resolution of the page's largest picture, from its pixel size over its drawn size; None without one."""
    import pypdfium2.raw as pdfium_c

    best: tuple[int, float] | None = None
    for obj in page.get_objects(filter=[pdfium_c.FPDF_PAGEOBJ_IMAGE], max_depth=4):  # type: ignore[attr-defined]
        width_px, height_px = obj.get_px_size()
        left, _, right, _ = obj.get_bounds()
        if right - left <= 0 or width_px <= 0:
            continue
        pixels = int(width_px) * int(height_px)
        if best is None or pixels > best[0]:
            best = (pixels, width_px / (right - left) * 72.0)
    return best[1] if best else None


# The least time a pdfium process is given to start and open its document (``PdfiumProcess._start``).
_STARTUP_FLOOR_S = 10.0


class PdfiumProcess:
    """The pdfium process for one document (module docstring), started again after a page ends it. ``call`` runs one
    job on one page within a budget and returns the reply; ``send``/``receive`` split it, so the worker can run the
    engine while the pdfium process works."""

    def __init__(self, pdf: bytes, deadline_s: float, page_timeout_s: float) -> None:
        self._pdf = pdf
        self._stop_at = time.monotonic() + max(0.0, deadline_s) + page_timeout_s
        self._process: subprocess.Popen[bytes] | None = None
        self._poll_limit = 0
        self._baseline = 0
        self._out_of_time = False
        self._failed: str | None = None
        self._job_stop_at = math.inf
        # Starting this interpreter and opening the document is not a page: under a short page time-out every open
        # would end as a backend error. A stalled open still ends within this, or the document's deadline.
        self._startup_s = max(page_timeout_s, _STARTUP_FLOOR_S)
        self.page_count = 0
        # The document was opened once (a page count is known).
        self.started = False

    def _start(self, budget: int) -> subprocess.Popen[bytes]:
        if self._process is not None:
            if self._process.poll() is None:
                return self._process
            self._end()  # ended after its last reply (a time-out that fell just after it): a new one for this job
        env = {key: os.environ[key] for key in _ENV_KEYS if key in os.environ}
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
        path = [root, *(os.path.abspath(p) for p in sys.path if p)]
        env.update(PYTHONPATH=os.pathsep.join(dict.fromkeys(path)), PYTHONDONTWRITEBYTECODE="1",
                   OMP_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1")
        left = self._stop_at - time.monotonic()
        if left <= 0:  # past the document's stop time: no process is started for it
            from app.modules.ocr.result import TIMED_OUT

            raise PageNotRead(TIMED_OUT)
        try:
            process = subprocess.Popen(  # this interpreter, a fixed module
                [sys.executable, "-m", "app.modules.ocr.render", str(os.getpid())],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env, cwd="/",
            )
        except OSError as exc:  # no process (EAGAIN, ENOMEM): before the first open a backend error, after it the page
            raise PageNotRead(UNREADABLE_PAGE) from exc
        self._process = process
        # The watch starts once the document is open: until then a stalled open is ended by this timer, so the
        # caller never waits on it past a page's time-out.
        killed: list[bool] = []

        def kill() -> None:
            killed.append(True)  # the timer ended it, not a signal from elsewhere
            process.kill()

        stalled = threading.Timer(min(self._startup_s, left), kill)
        stalled.daemon = True
        stalled.start()
        try:
            # The document's size and the memory its open may take come first: the process holds itself to them
            # before it reads the document (``_main``).
            process.stdin.write(struct.pack(">QQ", len(self._pdf), budget) + self._pdf)  # type: ignore[union-attr]
            process.stdin.flush()  # type: ignore[union-attr]
            ready = json.loads(process.stdout.readline() or b"{}")  # type: ignore[union-attr]
        except (OSError, ValueError):
            ready = {}
        finally:
            stalled.cancel()
        if "ready" not in ready:
            code = self._end()
            if killed:
                from app.modules.ocr.result import TIMED_OUT

                raise PageNotRead(TIMED_OUT)
            if code == _OPEN_FAILED:
                from app.modules.ocr.provider import OcrBackendError

                raise OcrBackendError("pdfium could not open the PDF for OCR")
            raise PageNotRead(MEMORY_LIMIT if code == _OPEN_OUT_OF_MEMORY else UNREADABLE_PAGE)
        self._baseline, self.page_count = int(ready["ready"]), int(ready["pages"])
        self.started = True
        threading.Thread(target=self._watch, args=(process,), name="ocr-pdfium-watch", daemon=True).start()
        return process

    def _watch(self, process: subprocess.Popen[bytes]) -> None:
        """The backstop to the address-space limit, and the deadline."""
        while process.poll() is None:
            if time.monotonic() > min(self._stop_at, self._job_stop_at):
                self._out_of_time = True
                process.kill()
                return
            resident = _resident(process.pid)
            if self._poll_limit and resident is not None and resident - self._baseline > self._poll_limit:
                process.kill()
                return
            time.sleep(_POLL_S)

    def send(self, job: dict[str, object], budget: int, *, timeout_s: float | None = None) -> None:
        self._job_stop_at = math.inf if timeout_s is None else time.monotonic() + timeout_s
        try:
            process = self._start(budget)
        except PageNotRead as exc:
            self._failed = exc.reason
            return
        self._poll_limit = budget + _POLL_SLACK
        try:
            request = {**job, "budget": budget, "address_space": budget + ADDRESS_SPACE_SLACK}
            process.stdin.write(json.dumps(request).encode() + b"\n")  # type: ignore[union-attr]
            process.stdin.flush()  # type: ignore[union-attr]
        except OSError:
            pass  # gone: ``receive`` says why

    def receive(self, *, timeout_s: float | None = None) -> tuple[dict[str, object], bytes | None]:
        """The reply to the job sent last, waiting at most ``timeout_s`` from now when given (a job sent ahead, whose
        time-out starts when it is waited for). Raises ``PageNotRead`` when the process ended during it: ``timed_out``
        past the deadline, else ``memory_limit`` (the caller knows whether the page or the machine was short)."""
        if timeout_s is not None:
            self._job_stop_at = min(self._job_stop_at, time.monotonic() + timeout_s)
        if self._failed is not None:
            reason, self._failed = self._failed, None
            raise PageNotRead(reason)
        process = self._process
        try:
            line = process.stdout.readline() if process is not None else b""  # type: ignore[union-attr]
            header = json.loads(line) if line else None
            data = None
            if header is not None and "bytes" in header:
                data = process.stdout.read(int(header["bytes"]))  # type: ignore[union-attr]
                if len(data) < int(header["bytes"]):
                    header = None
        except (OSError, ValueError):
            header = None
        if header is None:
            self._end()
            from app.modules.ocr.result import TIMED_OUT

            # The next job starts a new process, its own time-out unspent.
            out_of_time, self._out_of_time, self._job_stop_at = self._out_of_time, False, math.inf
            raise PageNotRead(TIMED_OUT if out_of_time else MEMORY_LIMIT)
        # The job answered (a memory reply too): its time-out no longer runs, and a kill for it that came after the
        # reply is not the next job's time-out.
        self._job_stop_at, self._out_of_time = math.inf, False
        if header.get("memory"):
            raise PageNotRead(MEMORY_LIMIT)
        return header, data

    def call(
        self, job: dict[str, object], budget: int, *, timeout_s: float | None = None,
    ) -> tuple[dict[str, object], bytes | None]:
        self.send(job, budget, timeout_s=timeout_s)
        try:
            return self.receive()
        finally:
            self._job_stop_at = math.inf

    def _end(self) -> int:
        process, self._process = self._process, None
        if process is None:
            return 0
        if process.poll() is None:
            process.kill()
        code = process.wait()
        for stream in (process.stdin, process.stdout):
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()
        return code

    def close(self) -> None:
        self._end()

    def __enter__(self) -> PdfiumProcess:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


def _resident(pid: int) -> int | None:
    try:
        with open(f"/proc/{pid}/statm") as statm:
            return int(statm.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, IndexError):
        return None


class ContainedPages:
    """One job of the pdfium process ("classify", "inspect") page by page: ``pages(number)`` is its reply, or the
    reason it could not do the page: ``image_too_large`` when the page passed the ceiling, ``memory_limit`` when it
    passed what was free, ``timed_out``. A page that ends the process is named and a new one does the next. Entering
    raises ``OcrBackendError`` when pdfium cannot open the file."""

    def __init__(self, pdf: bytes | str, job: str, limits: OcrLimits) -> None:
        if isinstance(pdf, str):
            with open(pdf, "rb") as fh:
                pdf = fh.read()
        self._job = job
        self._ceiling = limits.render_memory_mb * _MIB
        self._pdfium = PdfiumProcess(pdf, limits.document_timeout_s or 86_400.0, limits.page_timeout_s)
        self._page_timeout_s = limits.page_timeout_s
        self._max_ocr_mpixels = limits.max_ocr_mpixels
        self.page_count = 0
        # Why the pre-flight's hidden-pixel count is not exact for this file, when it is not.
        self.problem: dict[str, object] | None = None

    def __enter__(self) -> ContainedPages:
        # Starts it, so the page count is known; for the pre-flight, also what its object count saw.
        # Bounded as a page is: the pre-flight's object walk of a file whose page tree the readers number differently
        # runs here.
        self._pdfium.send({"job": "count", "page": 1, "costs": self._job == "inspect"}, memory_budget(self._ceiling),
                          timeout_s=self._page_timeout_s)
        try:
            reply, _ = self._pdfium.receive()
            self.problem = reply.get("problem")  # type: ignore[assignment]
        except PageNotRead as exc:
            if not self._pdfium.started:
                # The process never opened the document: nothing was inspected, which must not read as "no page
                # needs OCR".
                from app.modules.ocr.provider import OcrBackendError

                self._pdfium.close()
                raise OcrBackendError(f"the pdfium process did not open the PDF ({exc.reason})") from exc
        self.page_count = self._pdfium.page_count
        return self

    def __exit__(self, *_: object) -> None:
        self._pdfium.close()

    def __call__(self, number: int) -> dict[str, object] | str:
        budget = memory_budget(self._ceiling)
        if budget < MIN_BUDGET_BYTES:
            return MEMORY_LIMIT
        try:
            reply, _ = self._pdfium.call({"job": self._job, "page": number}, budget, timeout_s=self._page_timeout_s)
        except PageNotRead as exc:
            return _named(exc.reason, budget, self._ceiling)
        return reply


    def crops(
        self, number: int, boxes: Sequence[tuple[float, float, float, float]], *, line_px: float, min_line_px: float,
    ) -> list[Image] | str:
        """The "crops" job: each of ``boxes`` (normalized, top-left origin) of page ``number``, grey, rendered so its
        line is about ``line_px`` high within ``max_ocr_mpixels``; or why not. ``page_too_large`` when that cap would
        leave a line under ``min_line_px`` (nothing is rendered); otherwise refused as ``page_images`` refuses a page."""
        from PIL import Image

        budget = memory_budget(self._ceiling)
        if budget < MIN_BUDGET_BYTES:
            return MEMORY_LIMIT
        job = {"job": "crops", "page": number, "boxes": [list(box) for box in boxes], "line_px": line_px,
               "min_line_px": min_line_px, "max_ocr_mpixels": self._max_ocr_mpixels, "ceiling": self._ceiling}
        try:
            header, data = self._pdfium.call(job, budget, timeout_s=self._page_timeout_s)
        except PageNotRead as exc:
            return _named(exc.reason, budget, self._ceiling)
        if header.get("too_small"):
            return PAGE_TOO_LARGE
        if header.get("refused"):
            return str(header["refused"])
        if header.get("deferred") or header.get("suspect"):
            # Nothing reads beside the check, so the budget it had is all there is: as ``page_images`` with the
            # engine idle.
            return _named(MEMORY_LIMIT, budget, self._ceiling)
        if header.get("error") or header.get("missing") or data is None:
            return UNREADABLE_PAGE
        images, at = [], 0
        for width, height in header["crops"]:  # type: ignore[union-attr]
            images.append(Image.frombytes("L", (width, height), data[at:at + width * height]))
            at += width * height
        return images


def _named(reason: str, budget: int, ceiling: int) -> str:
    """A page that ran out of a full budget is too large; one that ran out of a budget the machine had cut is not."""
    if reason == MEMORY_LIMIT and budget >= ceiling:
        return IMAGE_TOO_LARGE
    return reason


_RETRY: Final = object()


def page_images(
    pdf: bytes, page_numbers: Sequence[int], limits: OcrLimits, deadline_s: float, *, grayscale: bool = False
) -> Iterator[tuple[int, Image | RenderRefused | None, int]]:
    """``(page number, image, dpi)`` for each page asked for, rendered by the pdfium process (module docstring). The
    image is None for a page that does not exist, and a ``RenderRefused`` for a page that was not rendered, with why
    (``timed_out`` for one that came after ``deadline_s`` or ran past its page time-out). The next page is rendered while the caller reads this one only when both
    fit. Raises ``OcrBackendError`` when pdfium cannot open the file."""
    from app.modules.ocr.result import TIMED_OUT
    from app.utils.memory_release import release_freed_memory

    started = time.monotonic()
    ceiling = limits.render_memory_mb * _MIB
    numbers = list(page_numbers)
    with PdfiumProcess(pdf, deadline_s, limits.page_timeout_s) as pdfium:
        job = {"job": "render", "max_ocr_mpixels": limits.max_ocr_mpixels, "grayscale": grayscale,
               "ceiling": ceiling}

        def late() -> bool:
            return time.monotonic() - started > deadline_s

        def result(number: int, budget: int, *, busy: bool) -> object:
            try:
                # A render sent ahead gets its page time-out from when it is waited for.
                header, data = pdfium.receive(timeout_s=limits.page_timeout_s if busy else None)
            except PageNotRead as exc:
                if not pdfium.started:  # the process never opened the document: a backend error, never "unread"
                    from app.modules.ocr.provider import OcrBackendError

                    raise OcrBackendError(f"the pdfium process did not open the PDF ({exc.reason})") from exc
                if exc.reason == UNREADABLE_PAGE:  # a new process for it ended before it opened the file
                    return RenderRefused(UNREADABLE_PAGE)
                if exc.reason == MEMORY_LIMIT and (busy or budget < ceiling):
                    return _RETRY  # the machine was short, not the page: once more, with the engine idle
                if exc.reason == TIMED_OUT:
                    return RenderRefused(TIMED_OUT)
                return None if exc.reason != MEMORY_LIMIT else RenderRefused(_named(exc.reason, budget, ceiling))
            if header.get("missing"):
                return None
            if header.get("refused"):
                return RenderRefused(str(header["refused"]))
            if header.get("error"):  # pdfium raised on the page: it cannot be read, whatever the memory
                return RenderRefused(UNREADABLE_PAGE)
            if header.get("deferred"):
                return _RETRY if busy else RenderRefused(MEMORY_LIMIT)
            if header.get("suspect"):  # may have hit the limit: never handed to the engine
                if busy or budget < ceiling:
                    return _RETRY
                return RenderRefused(IMAGE_TOO_LARGE)
            return _image(header, data, grayscale=grayscale), int(header["dpi"])

        def now(number: int) -> object:
            budget = memory_budget(ceiling)
            if budget < ceiling:
                release_freed_memory()  # what the engine freed reading the page before goes back first
                budget = memory_budget(ceiling)
            if budget < MIN_BUDGET_BYTES:
                return RenderRefused(MEMORY_LIMIT)
            pdfium.send({**job, "page": number}, budget, timeout_s=limits.page_timeout_s)
            got = result(number, budget, busy=False)
            return RenderRefused(MEMORY_LIMIT) if got is _RETRY else got

        ahead: tuple[int, int] | None = None
        for index, number in enumerate(numbers):
            if late():
                yield number, RenderRefused(TIMED_OUT), 0
                continue
            got: object = _RETRY
            if ahead is not None and ahead[0] == number:
                got = result(number, ahead[1], busy=True)
            ahead = None
            if got is _RETRY:
                got = None if late() else now(number)  # a page deferred past the deadline is not rendered again
            if index + 1 < len(numbers) and not late():
                budget = memory_budget(ceiling, busy=True)
                if budget >= MIN_BUDGET_BYTES:
                    # Its page time-out starts when it is waited for (``result``): it may finish long before the engine
                    # asks for it, and an idle process past a time-out would be ended.
                    pdfium.send({**job, "page": numbers[index + 1]}, budget)
                    ahead = (numbers[index + 1], budget)
            if late() and not isinstance(got, RenderRefused):
                got = RenderRefused(TIMED_OUT)  # finished past the deadline: no engine reads it
            if got is None:
                yield number, None, 0
            elif isinstance(got, RenderRefused):
                yield number, got, 0
            else:
                image, dpi = got  # type: ignore[misc]
                yield number, image, dpi


def _image(header: dict[str, object], data: bytes | None, *, grayscale: bool) -> Image:
    from PIL import Image

    mode, size = str(header["mode"]), (int(header["width"]), int(header["height"]))  # type: ignore[arg-type]
    image = Image.frombytes(mode, size, data, "raw", mode, int(header["stride"]), 1)  # type: ignore[arg-type]
    return image if grayscale or image.mode == "RGB" else image.convert("RGB")


def _main(parent: int) -> int:
    """The pdfium process: the document comes on stdin, then one JSON job a line; each reply is a JSON line, followed
    by the raw pixels for a rendered page."""
    _harden(parent)
    import pypdfium2

    source = sys.stdin.buffer
    size, budget = struct.unpack(">QQ", source.read(16))
    # Reading and opening the document are held to its size and the budget it was given, as each job is.
    _cap(size + budget + ADDRESS_SPACE_SLACK)
    try:
        data = source.read(size)
        document = pypdfium2.PdfDocument(data)
    except MemoryError:
        return _OPEN_OUT_OF_MEMORY
    except Exception as exc:
        return _OPEN_OUT_OF_MEMORY if "memory" in str(exc).lower() else _OPEN_FAILED
    finally:
        _uncap()
    from app.modules.ocr.preflight import HiddenPixels

    costs = _Lazy(lambda: HiddenPixels(data, len(document)))
    out = sys.stdout.buffer
    _reply(out, {"ready": _resident(os.getpid()) or 0, "pages": len(document)})
    jobs: dict[str, Callable[..., tuple[dict[str, object], object]]] = {
        "classify": _classify, "inspect": _inspect, "render": _render, "count": _count, "crops": _crops,
    }
    for line in source:
        job = json.loads(line)
        number = int(job["page"])
        if not 1 <= number <= len(document):
            _reply(out, {"missing": True})
            continue
        _cap(int(job["address_space"]))
        try:
            reply, payload = jobs[str(job["job"])](document, number, job, costs)
        except MemoryError:
            reply, payload = {"memory": True}, None
        except Exception as exc:
            reply, payload = {"error": type(exc).__name__}, None
        _reply(out, reply, payload)
        del payload
        _uncap()
        _trim()
    return 0


class _Lazy:
    """The pre-flight's object count, read only for a job that needs it (classify does not)."""

    def __init__(self, make: Callable[[], object]) -> None:
        self._make, self._value = make, None

    def __getattr__(self, name: str) -> object:
        if self._value is None:
            self._value = self._make()
        return getattr(self._value, name)


def _count(document: object, number: int, job: dict[str, object], costs: object) -> tuple[dict[str, object], None]:
    return ({"problem": costs.problem} if job.get("costs") else {}), None  # type: ignore[attr-defined]


def _harden(parent: int) -> None:
    """First choice of the kernel's OOM killer, not dumpable, no core file, and gone with the worker that started it."""
    import ctypes
    import resource

    try:
        with open("/proc/self/oom_score_adj", "w") as adj:
            adj.write("1000")
    except OSError:
        pass
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        libc.prctl(4, 0, 0, 0, 0)  # PR_SET_DUMPABLE: environ and memory unreadable by other same-uid processes
        libc.prctl(1, signal.SIGKILL)  # PR_SET_PDEATHSIG
    except (OSError, AttributeError):
        pass
    with contextlib.suppress(ValueError, OSError):
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    if os.getppid() != parent:
        os._exit(1)


def _cap(allowance: int) -> None:
    """The address space this job may reach: what is mapped now plus its allowance (module docstring)."""
    import resource

    try:
        with open("/proc/self/statm") as statm:
            mapped = int(statm.read().split()[0]) * resource.getpagesize()
    except OSError:
        return  # no /proc (macOS, where an address-space limit is not enforced anyway): the parent's watch remains
    soft, hard = _inherited_as()
    limit = mapped + allowance
    if hard != resource.RLIM_INFINITY:
        limit = min(limit, hard)
    if soft != resource.RLIM_INFINITY:
        limit = min(limit, soft)
    resource.setrlimit(resource.RLIMIT_AS, (limit, hard))  # the inherited hard limit kept: raising it is refused


def _uncap() -> None:
    """Back to the address space this process started with (a hard limit it inherited cannot be raised)."""
    import resource

    resource.setrlimit(resource.RLIMIT_AS, _inherited_as())


_inherited: list[tuple[int, int]] = []


def _inherited_as() -> tuple[int, int]:
    """The address-space limits this process started with, read once, before it caps itself."""
    import resource

    if not _inherited:
        _inherited.append(resource.getrlimit(resource.RLIMIT_AS))
    return _inherited[0]


def _trim() -> None:
    """Freed pages back to the system between jobs: the engine reads beside this process."""
    import ctypes

    with contextlib.suppress(OSError, AttributeError):
        ctypes.CDLL("libc.so.6").malloc_trim(0)


def _reply(out: IO[bytes], header: dict[str, object], payload: object = None) -> None:
    out.write(json.dumps(header).encode() + b"\n")
    if payload is not None:
        out.write(payload)  # type: ignore[arg-type]
    out.flush()


def _classify(document: object, number: int, job: dict[str, object], costs: object) -> tuple[dict[str, object], None]:
    from app.modules.ocr.detector import _read_page

    verdict = _read_page(document, number - 1)
    return {"kind": verdict.kind, "reason": verdict.reason, "script": verdict.script}, None


def _inspect(document: object, number: int, job: dict[str, object], costs: object) -> tuple[dict[str, object], None]:
    import pypdfium2.raw as pdfium_c

    from app.modules.ocr.preflight import MAX_FORM_DEPTH, _annotation_pixels, _pixels

    page = document[number - 1]  # type: ignore[index]
    try:
        pixels = sum(_pixels(obj) for obj in page.get_objects(
            filter=[pdfium_c.FPDF_PAGEOBJ_IMAGE], max_depth=MAX_FORM_DEPTH,
        ))
        pixels += _annotation_pixels(document, page)
    finally:
        page.close()
    return {"pixels": pixels + costs.pixels(number - 1)}, None  # type: ignore[attr-defined]


def _render(document: object, number: int, job: dict[str, object], costs: object) -> tuple[dict[str, object], object]:
    page = document[number - 1]  # type: ignore[index]
    try:
        width_pt, height_pt = page.get_size()
        scale = render_scale(width_pt, height_pt, float(job["max_ocr_mpixels"]), image_dpi(page))  # type: ignore[arg-type]
        grayscale = bool(job["grayscale"])
        estimate = page_estimate(page, scale, costs.decoded_bytes(number - 1), grayscale=grayscale)  # type: ignore[attr-defined]
        if estimate > int(job["ceiling"]):  # type: ignore[arg-type]
            return {"refused": IMAGE_TOO_LARGE, "estimate": estimate}, None
        if estimate > int(job["budget"]):  # type: ignore[arg-type]
            return {"deferred": True, "estimate": estimate}, None
        allowance = int(job["address_space"])  # type: ignore[arg-type]
        start = _peak_reset()
        # RGB byte order from pdfium, sent from its own buffer: the raster is held once, not copied.
        bitmap = page.render(scale=scale, grayscale=grayscale, rev_byteorder=True)
        doubt = _suspect(bitmap, start, allowance, has_images=image_dpi(page) is not None)
        if doubt == "near_limit":
            return {"suspect": True, "estimate": estimate}, None
        if doubt == "black":
            # All black far below the limit: a black picture, or an allocation refused at once. Drawn again with no
            # address-space limit, the budget held by the resident-memory poll alone (which ends the process past
            # it): a refused allocation now either draws or ends the page by its reason, and a black picture comes
            # back black, and is kept.
            del bitmap
            _uncap()
            bitmap = page.render(scale=scale, grayscale=grayscale, rev_byteorder=True)
    finally:
        page.close()
    data = memoryview(bitmap.buffer).cast("B")
    return {"mode": bitmap.mode, "width": bitmap.width, "height": bitmap.height, "stride": bitmap.stride,
            "dpi": round(scale * 72), "bytes": len(data), "estimate": estimate}, data


def crop_scale(
    size: tuple[float, float], box: tuple[float, float, float, float], *, rotated: bool, max_mpixels: float,
    line_px: float, min_line_px: float,
) -> float | None:
    """The scale that renders ``box`` (normalized, top-left origin) of a page of ``size`` points so its line is about
    ``line_px`` high, within ``max_mpixels`` (the cap pre-flight puts on a page), never past ``MAX_DPI``; None when the
    cap would leave the line under ``min_line_px``. A rotated page is rendered whole (its margins are in the unrotated
    page's units), so its whole area counts: a huge rotated page is never rendered whole for one line."""
    width, height = size
    x0, y0, x1, y1 = box
    line_pt = max(1.0, (y1 - y0) * height)
    pad = 0.2 * line_pt
    area_pt = width * height if rotated else max(1.0, (x1 - x0) * width + 2 * pad) * (line_pt + 2 * pad)
    scale = min(line_px / line_pt, MAX_DPI / 72.0, math.sqrt(max_mpixels * 1_000_000 / max(area_pt, 1.0)))
    return None if line_pt * scale < min_line_px else scale


def _crops(document: object, number: int, job: dict[str, object], costs: object) -> tuple[dict[str, object], object]:
    """The "crops" job (``ContainedPages.crops``): held to the budget as ``_render`` holds a page, the estimate at the
    largest scale any crop takes."""
    page = document[number - 1]  # type: ignore[index]
    try:
        size = page.get_size()
        rotated = bool(page.get_rotation())
        boxes = [tuple(box) for box in job["boxes"]]  # type: ignore[attr-defined]
        scales = [crop_scale(size, box, rotated=rotated, max_mpixels=float(job["max_ocr_mpixels"]),  # type: ignore[arg-type]
                             line_px=float(job["line_px"]), min_line_px=float(job["min_line_px"]))  # type: ignore[arg-type]
                  for box in boxes]
        if not boxes or None in scales:
            return {"too_small": True}, None
        estimate = page_estimate(page, max(scales), costs.decoded_bytes(number - 1), grayscale=True)  # type: ignore[attr-defined, type-var]
        if estimate > int(job["ceiling"]):  # type: ignore[arg-type]
            return {"refused": IMAGE_TOO_LARGE, "estimate": estimate}, None
        if estimate > int(job["budget"]):  # type: ignore[arg-type]
            return {"deferred": True, "estimate": estimate}, None
        allowance = int(job["address_space"])  # type: ignore[arg-type]
        has_images = image_dpi(page) is not None
        crops = []
        for box, scale in zip(boxes, scales):
            start = _peak_reset()
            crop = _line_crop(page, size, box, scale, rotated=rotated)  # type: ignore[arg-type]
            doubt = _suspect(_Pil(crop), start, allowance, has_images=has_images)
            if doubt == "near_limit":
                return {"suspect": True, "estimate": estimate}, None
            if doubt == "black":  # as in ``_render``: drawn again with only the resident-memory poll holding it
                _uncap()
                try:
                    crop = _line_crop(page, size, box, scale, rotated=rotated)  # type: ignore[arg-type]
                finally:
                    _cap(allowance)  # the limit is back for the crops after this one, and on an error
            crops.append(crop)
    finally:
        page.close()
    data = b"".join(crop.tobytes() for crop in crops)
    return {"crops": [[crop.width, crop.height] for crop in crops], "bytes": len(data), "estimate": estimate}, data


def _line_crop(
    page: object, size: tuple[float, float], box: tuple[float, float, float, float], scale: float, *, rotated: bool,
) -> Image:
    width, height = size
    x0, y0, x1, y1 = box
    pad = 0.2 * max(1.0, (y1 - y0) * height)
    if rotated:
        image = page.render(scale=scale, grayscale=True).to_pil()  # type: ignore[attr-defined]
        return image.crop((
            max(0, int((x0 * width - pad) * scale)), max(0, int((y0 * height - pad) * scale)),
            int((x1 * width + pad) * scale), int((y1 * height + pad) * scale),
        ))
    crop = (max(0.0, x0 * width - pad), max(0.0, (1 - y1) * height - pad),
            max(0.0, (1 - x1) * width - pad), max(0.0, y0 * height - pad))
    return page.render(scale=scale, crop=crop, grayscale=True).to_pil()  # type: ignore[attr-defined]


class _Pil:
    """A PIL image where ``_suspect`` takes a pdfium bitmap."""

    def __init__(self, image: Image) -> None:
        self._image = image

    def to_pil(self) -> Image:
        return self._image


def _peak_reset() -> int:
    """Resident memory now, with the peak reset to it (``/proc/self/clear_refs``), so the next job's peak is its own."""
    try:
        with open("/proc/self/clear_refs", "w") as refs:
            refs.write("5")
    except OSError:
        pass
    return _status_kb("VmRSS")


def _status_kb(key: str) -> int:
    try:
        with open("/proc/self/status") as status:
            return next(int(line.split()[1]) for line in status if line.startswith(key + ":")) * 1024
    except (OSError, StopIteration, ValueError, IndexError):
        return 0


def _suspect(bitmap: object, start: int, allowance: int, *, has_images: bool) -> str | None:
    """Why a render may have run into the address-space limit, or None. pdfium gives up an image it cannot allocate,
    or a JPEG whose decoder runs out, without an error, and draws the page without it (measured: a progressive JPEG
    under a budget between its estimate and its cost came back all black). ``near_limit``: the render's peak came
    within ``_SUSPECT_MARGIN`` of the limit. ``black``: a page with images came back all black."""
    peak = _status_kb("VmHWM")
    if peak and start and peak - start >= allowance - _SUSPECT_MARGIN:
        return "near_limit"
    if not has_images:
        return None
    # 4,096 pixels picked across the page: an all-black page is black in all of them, a page with anything on it is not.
    extrema = bitmap.to_pil().resize((64, 64), resample=0).getextrema()  # type: ignore[attr-defined]
    bands = [extrema] if isinstance(extrema[0], int) else list(extrema)
    return "black" if all(high == 0 for _low, high in bands) else None


def page_estimate(page: object, scale: float, decoded: tuple[int, int] | None, *, grayscale: bool) -> int:
    """What rendering ``page`` at ``scale`` takes: the images it decodes (``preflight.page_cost``; when pikepdf could
    not read the file, its largest page object at 4 bytes a pixel: a page draws one image many times), the raster,
    and pdfium's own. pdfium decodes a JPEG 2000 drawn at half its size or less one resolution level lower, a quarter
    of the pixels, per halving (measured: a 49 MP RGB scan at 715 dpi rendered to 300 dpi took 0.23 GB, not 0.77)."""
    import pypdfium2.raw as pdfium_c

    from app.modules.ocr.preflight import MAX_FORM_DEPTH, _pixels

    width_pt, height_pt = page.get_size()  # type: ignore[attr-defined]
    raster = int(width_pt * scale) * int(height_pt * scale) * (1 if grayscale else 4)
    objects = list(page.get_objects(filter=[pdfium_c.FPDF_PAGEOBJ_IMAGE], max_depth=MAX_FORM_DEPTH))  # type: ignore[attr-defined]
    if decoded is None:
        return 4 * max((_pixels(obj) for obj in objects), default=0) + raster + _PAGE_BASE_BYTES
    total, jpx = decoded
    if jpx:
        total -= jpx - jpx // 4 ** _jpx_levels_skipped(objects, scale)
    return total + raster + _PAGE_BASE_BYTES


def _jpx_levels_skipped(objects: list[object], scale: float) -> int:
    """The resolution levels pdfium skips for every JPEG 2000 on the page: the fewest of any (each from its
    dictionary's size over its drawn size), so the estimate never falls below what one of them takes."""
    levels: list[int] = []
    for obj in objects:
        try:
            if "JPXDecode" not in obj.get_filters():  # type: ignore[attr-defined]
                continue
            width_px, height_px = obj.get_px_size()  # type: ignore[attr-defined]
            left, bottom, right, top = obj.get_bounds()  # type: ignore[attr-defined]
        except Exception:
            return 0
        drawn = min(width_px / max(1.0, (right - left) * scale), height_px / max(1.0, (top - bottom) * scale))
        levels.append(max(0, min(5, int(math.floor(math.log2(drawn))) if drawn >= 1 else 0)))
    return min(levels) if levels else 0


if __name__ == "__main__":
    sys.exit(_main(int(sys.argv[1])))
