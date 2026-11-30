"""T3: the probe reads cgroup v2, v1 and the Kubernetes marker from a fake cgroup tree."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from app.services.graph_db.common.store_memory.budget import BudgetError, derive
from app.services.graph_db.common.store_memory.container import probe

if TYPE_CHECKING:
    from pathlib import Path

GIB = 1024**3


def tree(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def meminfo(root: Path, kb: int = 16 * 1024 * 1024) -> Path:
    path = root / "meminfo"
    path.write_text(f"MemTotal:       {kb} kB\nMemFree: 1 kB\n", encoding="utf-8")
    return path


def test_v2_number(tmp_path: Path) -> None:
    got = probe(tree(tmp_path, {"memory.max": f"{3 * GIB}\n"}), {}, meminfo(tmp_path), tmp_path / 'none')
    assert got.limit_bytes == 3 * GIB and "v2" in got.source and not got.kubernetes and got.host_bytes == 16 * GIB


def test_v2_max_is_unlimited(tmp_path: Path) -> None:
    assert probe(tree(tmp_path, {"memory.max": "max\n"}), {}, meminfo(tmp_path)).limit_bytes is None


def test_v1_number(tmp_path: Path) -> None:
    got = probe(tree(tmp_path, {"memory/memory.limit_in_bytes": f"{2 * GIB}\n"}), {}, meminfo(tmp_path))
    assert got.limit_bytes == 2 * GIB and "v1" in got.source


def test_v1_unlimited_sentinel(tmp_path: Path) -> None:
    got = probe(tree(tmp_path, {"memory/memory.limit_in_bytes": "9223372036854771712\n"}), {}, meminfo(tmp_path))
    assert got.limit_bytes is None


def test_v1_hierarchical_limit_wins_when_smaller(tmp_path: Path) -> None:
    root = tree(tmp_path, {"memory/memory.limit_in_bytes": "9223372036854771712\n", "memory/memory.stat": f"cache 0\nhierarchical_memory_limit {GIB}\n"})
    assert probe(root, {}, meminfo(tmp_path)).limit_bytes == GIB


def test_no_cgroup_files_is_unlimited(tmp_path: Path) -> None:
    got = probe(tmp_path / "nothing", {}, meminfo(tmp_path))
    assert got.limit_bytes is None


def test_kubernetes_marker(tmp_path: Path) -> None:
    got = probe(tree(tmp_path, {"memory.max": "max"}), {"KUBERNETES_SERVICE_HOST": "10.0.0.1"}, meminfo(tmp_path))
    assert got.kubernetes and got.limit_bytes is None


@pytest.mark.parametrize("content", ["", "garbage\n"])
def test_unreadable_v2_is_unlimited_not_a_crash(tmp_path: Path, content: str) -> None:
    assert probe(tree(tmp_path, {"memory.max": content}), {}, meminfo(tmp_path)).limit_bytes is None


# The container's own cgroup, found through /proc/self/cgroup, for both cgroup versions and both namespace modes.
def host_ns(tmp_path: Path, rel: str, limits: dict[str, str], *, version: int = 2) -> Path:
    """A cgroup mount with the host's namespace: the root has no limit file and the container is ``rel`` below it."""
    root = tmp_path / "cg"
    if version == 2:
        tree(root, {"cgroup.controllers": "cpu memory\n", **{f"{path}/memory.max".lstrip("/"): text for path, text in limits.items()}})
        (tmp_path / "proc").write_text(f"0::{rel}\n", encoding="utf-8")
    else:
        files = {"memory/.keep": ""}
        for path, text in limits.items():
            files[f"memory{path}/memory.limit_in_bytes"] = text
        tree(root, files)
        (tmp_path / "proc").write_text(f"12:memory:{rel}\n3:cpu,cpuacct:{rel}\n", encoding="utf-8")
    return root


def test_v2_host_namespace_reads_the_containers_own_group(tmp_path: Path) -> None:
    root = host_ns(tmp_path, "/system.slice/docker-abc.scope", {"/system.slice/docker-abc.scope": f"{3 * GIB}\n"})
    got = probe(root, {}, meminfo(tmp_path), tmp_path / "proc")
    assert got.limit_bytes == 3 * GIB and got.determined


def test_v2_host_namespace_takes_the_smallest_limit_up_to_the_root(tmp_path: Path) -> None:
    root = host_ns(tmp_path, "/kubepods/pod1/ctr", {"/kubepods/pod1/ctr": "max\n", "/kubepods/pod1": f"{2 * GIB}\n", "/kubepods": f"{8 * GIB}\n"})
    assert probe(root, {}, meminfo(tmp_path), tmp_path / "proc").limit_bytes == 2 * GIB


def test_v2_host_namespace_without_any_limit_file_fails_closed(tmp_path: Path) -> None:
    root = host_ns(tmp_path, "/system.slice/docker-abc.scope", {})
    got = probe(root, {}, meminfo(tmp_path), tmp_path / "proc")
    assert got.limit_bytes is None and got.determined is False  # never "unlimited, so a share of the host"
    with pytest.raises(BudgetError, match="cannot tell this container's memory limit"):
        derive(got)


def test_v2_limit_at_or_above_2_pow_62_is_unlimited(tmp_path: Path) -> None:
    assert probe(tree(tmp_path, {"memory.max": str(2**62)}), {}, meminfo(tmp_path), tmp_path / "none").limit_bytes is None
    assert probe(tree(tmp_path / "b", {"memory.max": str(2**62 - 1)}), {}, meminfo(tmp_path), tmp_path / "none").limit_bytes == 2**62 - 1


def test_v1_smaller_of_the_two_limits_wins_either_way_round(tmp_path: Path) -> None:
    both = {"memory/memory.limit_in_bytes": f"{4 * GIB}\n", "memory/memory.stat": f"hierarchical_memory_limit {2 * GIB}\n"}
    assert probe(tree(tmp_path / "a", both), {}, meminfo(tmp_path), tmp_path / "none").limit_bytes == 2 * GIB
    flipped = {"memory/memory.limit_in_bytes": f"{2 * GIB}\n", "memory/memory.stat": f"hierarchical_memory_limit {4 * GIB}\n"}
    assert probe(tree(tmp_path / "b", flipped), {}, meminfo(tmp_path), tmp_path / "none").limit_bytes == 2 * GIB


def test_v1_host_namespace_reads_the_containers_own_memory_group(tmp_path: Path) -> None:
    root = host_ns(tmp_path, "/docker/abc", {"/docker/abc": f"{3 * GIB}\n"}, version=1)
    assert probe(root, {}, meminfo(tmp_path), tmp_path / "proc").limit_bytes == 3 * GIB


def test_v1_host_namespace_without_the_group_fails_closed(tmp_path: Path) -> None:
    root = host_ns(tmp_path, "/docker/abc", {}, version=1)
    assert probe(root, {}, meminfo(tmp_path), tmp_path / "proc").determined is False


def test_a_group_that_does_not_resolve_is_not_read_through_its_ancestors(tmp_path: Path) -> None:
    """The leaf is missing but a parent says "max": that is no evidence the container is unlimited."""
    root = host_ns(tmp_path, "/system.slice/nope.scope", {"/system.slice": "max\n"})
    got = probe(root, {}, meminfo(tmp_path), tmp_path / "proc")
    assert got.determined is False and got.limit_bytes is None


def test_v1_with_the_hosts_hierarchy_visible_reads_the_containers_own_group(tmp_path: Path) -> None:
    root = tree(tmp_path / "cg", {"memory/memory.limit_in_bytes": str(2**63 - 4096), "memory/docker/abc/memory.limit_in_bytes": f"{3 * GIB}\n"})
    (tmp_path / "proc").write_text("12:memory:/docker/abc\n", encoding="utf-8")
    got = probe(root, {}, meminfo(tmp_path), tmp_path / "proc")
    assert got.limit_bytes == 3 * GIB and got.determined
