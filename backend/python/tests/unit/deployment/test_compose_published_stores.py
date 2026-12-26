"""Docker publishes a port past the host's firewall, so a store of a compose preset is published to this host only."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

COMPOSE = Path(__file__).resolve().parents[5] / "deployment" / "docker-compose"
PRESETS = sorted((COMPOSE / "beta").glob("*.yml"))


class _Compose(yaml.SafeLoader):
    """Compose's own tags (`!reset`, `!override`) read as their value."""


_Compose.add_multi_constructor("!", lambda loader, _tag, node: loader.construct_yaml_str(node) if isinstance(node, yaml.ScalarNode) else None)

APP = "pipeshub-ai"  # the product's own page and API are what is meant to be reached


@pytest.mark.parametrize("preset", PRESETS, ids=lambda path: path.name)
def test_no_store_is_published_beyond_this_host(preset: Path) -> None:
    services = yaml.load(preset.read_text(), Loader=_Compose)["services"]  # noqa: S506 - a SafeLoader
    open_ports = {
        name: [str(port) for port in service.get("ports") or [] if not str(port).startswith("127.0.0.1:")]
        for name, service in services.items()
        if name != APP
    }
    assert {name: ports for name, ports in open_ports.items() if ports} == {}
