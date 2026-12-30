"""The development stacks publish their ports to the developer's own computer: Docker publishes past the host's firewall,
and these stores have a default password or none."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[5]
HOT_RELOAD = sorted((REPO / "deployment" / "docker-compose" / "hot-reload").glob("*.yml"))
MAKEFILE = (REPO / "scripts" / "Makefile").read_text(encoding="utf-8")
LOOPBACK = "${DEV_BIND_ADDRESS:-127.0.0.1}:"


class _Compose(yaml.SafeLoader):
    """Compose's own tags (``!reset``) read as nothing."""


_Compose.add_multi_constructor("!", lambda *_: None)


@pytest.mark.parametrize("path", HOT_RELOAD, ids=lambda p: p.name)
def test_a_hot_reload_stack_is_published_to_this_computer(path: Path) -> None:
    services = yaml.load(path.read_text(encoding="utf-8"), Loader=_Compose)["services"]  # a SafeLoader
    published = {name: [str(p) for p in service.get("ports") or []] for name, service in services.items()}
    assert sum(map(len, published.values())) > 10
    assert {n: [p for p in ports if not p.startswith(LOOPBACK)] for n, ports in published.items()} == dict.fromkeys(published, [])


def test_the_makefiles_containers_are_published_to_this_computer() -> None:
    assert re.search(r"^DEV_BIND_ADDRESS \?= 127\.0\.0\.1$", MAKEFILE, re.M)
    # An empty address in the environment or on the command line is the default too.
    assert re.search(r"^PUBLISH_ON := \$\(or \$\(strip \$\(DEV_BIND_ADDRESS\)\),127\.0\.0\.1\)$", MAKEFILE, re.M)
    runs = [line for line in MAKEFILE.splitlines() if "docker run" in line or re.search(r"-p \S*\d+:\d+", line)]
    ports = [port for line in runs for port in re.findall(r"-p (\S*\d+:\d+)", line)]
    assert len(ports) > 10
    assert [port for port in ports if not port.startswith("$(PUBLISH_ON):")] == []


def test_the_documented_commands_publish_to_this_computer() -> None:
    guides = [REPO / "CONTRIBUTING.md", REPO / "backend" / "python" / "README.md", *(REPO / "docs" / "i18n").glob("*/CONTRIBUTING.md")]
    ports = {(g.relative_to(REPO).as_posix(), port) for g in guides for port in re.findall(r"-p (\S*\d+:\d+)", g.read_text(encoding="utf-8"))}
    assert len({guide for guide, _ in ports}) > 10
    assert sorted((guide, port) for guide, port in ports if not port.startswith("127.0.0.1:")) == []
