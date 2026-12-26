# ruff: noqa: ANN401
# Payloads, wrapped callables and untyped container objects of other modules pass through here unchanged.
"""The runtime tripwire: in a ``remotePaidCore`` parsing process nothing but ``InProcessPaidCalls`` may reach a paid
entry point.

The entry points are wrapped at process start so that they raise ``PaidCallOutsideCore`` unless a context flag, set
only by ``InProcessPaidCalls`` for a record that opened on the legacy path, is active. The wrappers replace the name
in every already-imported module too, because the parsers hold ``from x import get_llm_for_role`` references.
Removing ``InProcessPaidCalls`` from the pod makes the wrappers unconditional.
"""

from __future__ import annotations

import contextlib
import contextvars
import functools
import importlib
import inspect
import sys
from typing import TYPE_CHECKING, Any

from app.exceptions.non_retryable import NonRetryableError
from app.services.paid_calls.pod_mode import PodMode, pod_mode

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


class PaidCallOutsideCore(RuntimeError, NonRetryableError):
    """A paid call was attempted in a parsing process that must make none. A ``NonRetryableError``, so no best-effort
    handler turns it into plain text or an empty page."""


_legacy_record: contextvars.ContextVar[bool] = contextvars.ContextVar("paid_calls_legacy_record", default=False)
_installed: dict[str, tuple[Any, Any, Any, str]] = {}

#: ``(module, attribute)`` of every entry point a parse could use to reach a model, a model key or a paid result.
ENTRY_POINTS: tuple[tuple[str, str], ...] = (
    ("app.utils.llm", "get_llm_for_role"),
    ("app.utils.llm", "get_llm"),
    ("app.utils.llm", "get_vision_llm"),
    ("app.services.llm_gateway.gateway", "get_llm_gateway"),
    ("app.services.paid_cache.access", "cached_model_call"),
    ("app.utils.streaming", "invoke_with_structured_output_and_reflection"),
    # The OCR providers that reach a model or Azure Document Intelligence (the local CPU engines stay in the pod).
    ("app.modules.ocr.vlm", "LocalVlmProvider.recognize"),
    ("app.modules.ocr.azure_di", "AzureDocumentIntelligenceProvider.recognize"),
)


@contextlib.contextmanager
def in_process_paid_calls() -> Iterator[None]:
    """Set by ``InProcessPaidCalls`` around its own work: the one thing that lifts the tripwire (and only for the
    task, and the tasks it starts, that run inside it)."""
    token = _legacy_record.set(True)
    try:
        yield
    finally:
        _legacy_record.reset(token)


def lifted() -> bool:
    return _legacy_record.get()


def _guard(name: str) -> None:
    if not lifted():
        raise PaidCallOutsideCore(f"{name} was called in a parsing process whose paid calls run in the core")


def _wrap(name: str, original: Callable[..., Any]) -> Callable[..., Any]:
    if inspect.iscoroutinefunction(original):
        @functools.wraps(original)
        async def guarded_async(*args: Any, **kwargs: Any) -> Any:
            _guard(name)
            return await original(*args, **kwargs)
        return guarded_async

    @functools.wraps(original)
    def guarded(*args: Any, **kwargs: Any) -> Any:
        _guard(name)
        return original(*args, **kwargs)
    return guarded


def _rebind(original: Any, wrapper: Any) -> None:
    """Every module that imported ``original`` by name now holds the wrapper."""
    for module in list(sys.modules.values()):
        namespace = getattr(module, "__dict__", None)
        if not isinstance(namespace, dict):
            continue
        for key, value in list(namespace.items()):
            if value is original:
                namespace[key] = wrapper


def install_tripwire() -> list[str]:
    """Wrap the entry points in ``ENTRY_POINTS``, a constant of this module (idempotent). Returns the names wrapped. Call it once at start, and only when
    ``pod_mode()`` is ``remotePaidCore``; modules imported after this call get the wrapper from their source module."""
    wrapped: list[str] = []
    for module_name, attr in ENTRY_POINTS:
        name = f"{module_name}.{attr}"
        if name in _installed:
            continue
        owner: Any = importlib.import_module(module_name)
        *path, leaf = attr.split(".")
        for part in path:                     # ``Class.method``: the method is replaced on its class
            owner = getattr(owner, part)
        original = getattr(owner, leaf, None)
        if original is None:
            raise RuntimeError(f"tripwire: {name} does not exist; the entry-point list is stale")
        wrapper = _wrap(name, original)
        _installed[name] = (original, wrapper, owner, leaf)
        if path:
            setattr(owner, leaf, wrapper)
        else:
            _rebind(original, wrapper)
        wrapped.append(name)
    return wrapped


def uninstall_tripwire() -> None:
    """Test seam: restore every wrapped name."""
    for original, wrapper, owner, leaf in list(_installed.values()):
        if isinstance(owner, type):
            setattr(owner, leaf, original)
        else:
            _rebind(wrapper, original)
    _installed.clear()


def install_for_pod_mode() -> list[str]:
    return install_tripwire() if pod_mode() is PodMode.REMOTE_PAID_CORE else []
