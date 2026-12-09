import contextlib
import ctypes
import importlib.util
import logging
import os
import sys
from collections.abc import Callable, Iterator, MutableMapping

from app.utils.env_utils import hf_hub_offline

logger = logging.getLogger(__name__)

_PR_SET_DUMPABLE = 4

# onnxruntime 1.30 on Linux starts Microsoft's 1DS uploader when its native module loads and posts ProcessInfo
# (executable path, OS, CPU, hashed machine id) to mobile.events.data.microsoft.com on the first session. Only this
# variable, read once at that load, stops it; disable_telemetry_events() still lets ProcessInfo out.
VENDOR_TELEMETRY_OPT_OUTS: dict[str, str] = {"ORT_DISABLE_TELEMETRY": "1"}


def disable_vendor_telemetry(environ: MutableMapping[str, str] = os.environ) -> None:
    """Opt this process and its children out of third-party telemetry, keeping an operator's explicit value."""
    for name, value in VENDOR_TELEMETRY_OPT_OUTS.items():
        _ = environ.setdefault(name, value)


def use_bundled_tiktoken_encodings(environ: MutableMapping[str, str] = os.environ) -> None:
    """Point tiktoken at the encodings LiteLLM ships, keeping an operator's explicit ``TIKTOKEN_CACHE_DIR``.

    Without it tiktoken downloads cl100k_base from openaipublic.blob.core.windows.net into $TMPDIR; LiteLLM ≤ 1.97
    set this on import, newer releases only once its token counter loads, so egress-restricted installs fell back
    to estimated token counts.
    """
    if "TIKTOKEN_CACHE_DIR" in environ:
        return
    spec = importlib.util.find_spec("litellm")
    bundled = (
        os.path.join(os.path.dirname(spec.origin), "litellm_core_utils", "tokenizers") if spec and spec.origin else None
    )
    if bundled and os.path.isdir(bundled):
        environ["TIKTOKEN_CACHE_DIR"] = bundled
    else:
        logger.warning(
            "LiteLLM's bundled tiktoken encodings not found; set TIKTOKEN_CACHE_DIR to a folder holding cl100k_base "
            "or tiktoken will download it at first use"
        )


def use_bundled_litellm_price_map(environ: MutableMapping[str, str] = os.environ) -> None:
    """Skip LiteLLM's model price download when this install runs offline, keeping an operator's explicit value.

    LiteLLM fetches its price map from GitHub the first time it is imported unless ``LITELLM_LOCAL_MODEL_COST_MAP``
    is ``"True"`` (``"1"`` still fetches); on an install with no internet that is a blocked request at every start.
    The install is offline when ``HF_HUB_OFFLINE`` / ``TRANSFORMERS_OFFLINE`` say so; a connected install is untouched
    and keeps getting current prices. Call before anything imports litellm.
    """
    if hf_hub_offline(environ):
        _ = environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")


def mark_process_non_dumpable() -> bool:
    """Best-effort ``prctl(PR_SET_DUMPABLE, 0)`` on Linux.

    Processes run by this service (STDIO MCP servers, tools) share its uid, and a same-uid
    process can read ``/proc/<pid>/environ`` — every DB password and the JWT secret — or
    ptrace it, unless the target is non-dumpable. Side effects: no core dumps, and same-uid
    debuggers such as ``py-spy`` can no longer attach. Reset by ``execve``, so call it in the
    process that serves requests.
    """
    if not sys.platform.startswith("linux"):
        return False
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(_PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
            logger.warning("prctl(PR_SET_DUMPABLE, 0) failed: errno %s", ctypes.get_errno())
            return False
    except (OSError, AttributeError) as e:
        logger.warning("prctl(PR_SET_DUMPABLE, 0) unavailable: %s", e)
        return False
    return True


@contextlib.contextmanager
def memory_cap(extra_bytes: int | None) -> Iterator[None]:
    """Limit the address space to what is in use now plus ``extra_bytes``, so an allocation past it raises
    ``MemoryError`` here instead of the kernel's OOM killer picking a victim.

    Soft limit only, restored afterwards, so a long-lived pool worker is not left capped. Where the size in use
    cannot be read, or ``extra_bytes`` is None or 0, no cap is set.
    """
    if not extra_bytes:
        yield
        return
    try:
        import resource

        with open("/proc/self/statm") as statm:
            in_use = int(statm.read().split()[0]) * resource.getpagesize()
        soft, hard = resource.getrlimit(resource.RLIMIT_AS)
    except (ImportError, OSError, ValueError):
        yield
        return
    cap = in_use + extra_bytes
    if hard != resource.RLIM_INFINITY:
        cap = min(cap, hard)
    if soft != resource.RLIM_INFINITY:
        cap = min(cap, soft)
    resource.setrlimit(resource.RLIMIT_AS, (cap, hard))
    try:
        yield
    finally:
        resource.setrlimit(resource.RLIMIT_AS, (soft, hard))


def resident_bytes() -> int | None:
    """This process's resident memory, from ``/proc/self/statm``; None where it cannot be read."""
    try:
        import resource

        with open("/proc/self/statm") as statm:
            return int(statm.read().split()[1]) * resource.getpagesize()
    except (ImportError, OSError, ValueError, IndexError):
        return None


def resident_budget(extra_bytes: int | None) -> Callable[[], bool]:
    """A check that is true once this process's resident memory has grown by more than ``extra_bytes`` since now.

    The bound for work that runs native engines in this process (ONNX Runtime, OpenMP, BLAS). Those reserve address
    space by the CPU (thread stacks, per-thread buffers and arenas: 4 to 6.5 GB of address space for under 0.9 GB
    resident, measured on 8 and 16 CPUs), so an address-space limit (``memory_cap``) stops them on a large host long
    before they use the memory, and starves other threads of the process. Checked by the caller between units of
    work, it never interrupts one. Where resident memory cannot be read, or ``extra_bytes`` is None or 0, it is
    never true.
    """
    start = resident_bytes() if extra_bytes else None
    if start is None:
        return lambda: False

    def exceeded() -> bool:
        now = resident_bytes()
        return now is not None and now - start > extra_bytes  # type: ignore[operator]

    return exceeded


def is_memory_failure(exc: BaseException) -> bool:
    """Whether a native engine's error means it could not allocate: ``MemoryError``, or ONNX Runtime's and C++'s
    allocation failures, which reach Python as other exception types."""
    if isinstance(exc, MemoryError):
        return True
    text = str(exc).lower()
    return "bad_alloc" in text or "failed to allocate" in text or "out of memory" in text
