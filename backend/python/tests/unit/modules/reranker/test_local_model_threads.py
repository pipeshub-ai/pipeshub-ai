"""The built-in reranker's threads: EMBEDDING_SERVER_RERANK_THREADS (4 by default), never more than the CPUs the
process may use (its affinity mask and cgroup cpu.max quota)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

import app.services.resource_governor.probe as probe
from app.modules.reranker.local_model import LocalReranker

if TYPE_CHECKING:
    from collections.abc import Callable


@pytest.fixture
def usable_cpus(monkeypatch: pytest.MonkeyPatch) -> Callable[[int, float | None], None]:
    def _set(affinity: int, quota: float | None = None) -> None:
        monkeypatch.setattr(probe.os, "sched_getaffinity", lambda _pid: set(range(affinity)), raising=False)
        monkeypatch.setattr(probe, "_cgroup_v2_cpu_quota", lambda: quota)
        monkeypatch.setattr(probe, "_cgroup_v1_cpu_quota", lambda: None)
        monkeypatch.delenv("PIPESHUB_CONTAINER_CPUS", raising=False)
        probe._resolve_effective_cpus.cache_clear()

    yield _set
    probe._resolve_effective_cpus.cache_clear()


@pytest.mark.parametrize(
    ("setting", "affinity", "quota", "expected"),
    [(None, 64, None, 4), ("2", 64, None, 2), ("8", 4, None, 4), ("8", 64, 3.0, 3), ("2", 1, None, 1)],
    ids=["default", "setting", "cpuset", "cpu_max_quota", "one_cpu"],
)
def test_threads_follow_the_setting_within_the_usable_cpus(monkeypatch, usable_cpus, setting, affinity, quota, expected) -> None:
    if setting is None:
        monkeypatch.delenv("EMBEDDING_SERVER_RERANK_THREADS", raising=False)
    else:
        monkeypatch.setenv("EMBEDDING_SERVER_RERANK_THREADS", setting)
    usable_cpus(affinity, quota)
    assert LocalReranker()._threads == expected
