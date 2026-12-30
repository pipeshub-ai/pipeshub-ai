"""etcd keeps every old version of a key until it is compacted, those of a deleted connector's credentials too, and refuses writes once its
file is full. Nothing in the code compacts it, so each etcd a shipped manifest starts must be told to. Static, no Docker."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

import pytest

from tests.cohesion.compose_files import compose_services, effective_service
from tests.cohesion.test_ops1_stateful_file_limits import (
    HELM_DIR,
    SHIPPED,
    _id,
    repository,
)

if TYPE_CHECKING:
    from pathlib import Path

RETENTION = re.compile(r"--auto-compaction-retention[=\s-]+(\S+)")
ETCDS = [
    (path, name) for path in SHIPPED for name in compose_services(path)
    if repository(str(effective_service(path, name).get("image"))) == "quay.io/coreos/etcd"
]


def _kept(command: str) -> str | None:
    found = RETENTION.search(command)
    return found.group(1) if found else None


@pytest.mark.parametrize(("path", "name"), ETCDS, ids=_id)
def test_a_compose_etcd_keeps_a_bounded_history(path: Path, name: str) -> None:
    command = effective_service(path, name)["command"]
    kept = _kept(command if isinstance(command, str) else " ".join(command))
    assert kept not in (None, "0"), f"{_id(path)}: service {name} never compacts its history"


def test_the_charts_etcd_keeps_a_bounded_history() -> None:
    kept = _kept((HELM_DIR / "templates" / "etcd-deployment.yaml").read_text(encoding="utf-8"))
    assert kept not in (None, "0")


def test_the_check_sees_the_main_compose_file() -> None:
    assert any(path.name == "docker-compose.yml" for path, _ in ETCDS)
