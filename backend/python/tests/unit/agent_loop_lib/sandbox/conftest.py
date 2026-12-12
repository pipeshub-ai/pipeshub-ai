"""The sandbox tests build the harness's configuration service without its change watcher.

``ProcessBrokerClient.get`` and the provider registry open the sandbox provider with ``HarnessServices().config_service()``, which
builds a ``ConfigurationService`` over the default Redis store. That starts a change-watcher thread which keeps retrying a Redis that
is not there, for the rest of the worker's life, and writes a warning of its own to the log every few seconds: into whatever test runs
next on the worker (``test_run_child_logging`` read it as a second failure line).
"""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator


def _watchers() -> set[int]:
    return {
        t.ident for t in threading.enumerate()
        if t.ident is not None and getattr(getattr(t, "_target", None), "__name__", "") == "watch_worker"
    }


@pytest.fixture(autouse=True)
def _no_real_configuration_service(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    # Not ``HarnessServices.config_service``: that is a provider of a dependency-injector container, which every ``HarnessServices()`` instance
    # copies, so a class attribute set on it never reaches the instance the client builds. The service is the real one, without its watcher.
    monkeypatch.setattr("app.config.configuration_service.ConfigurationService._start_watch", lambda self: None)
    before = _watchers()
    yield
    leaked = _watchers() - before
    assert not leaked, "a test of the sandbox started a configuration service's change watcher and left it running"
