"""A read-only service takes only file secrets.

Compose writes an ``environment:`` (or ``content:``) secret into the container's filesystem when it starts, which a
read-only service cannot take: ``docker compose up`` fails with "`file` is the sole supported option", while
``docker compose config`` renders it without a word. The bundled local model server (``local-llm``) is read-only and
shipped that way once. This reads every Compose file under ``deployment/`` (anchors and merges resolved by the YAML
loader) and fails on a read-only service that names a secret defined by anything but ``file``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
import yaml

from tests.cohesion.support import PYTHON_ROOT

if TYPE_CHECKING:
    from pathlib import Path

DEPLOYMENT = PYTHON_ROOT.parent.parent / "deployment"


class _Loader(yaml.SafeLoader):
    """Compose's own tags: ``!reset`` empties a value, ``!override`` replaces it; either way the value given is kept."""


for _tag in ("!reset", "!override"):
    _Loader.add_constructor(
        _tag,
        lambda loader, node: (
            loader.construct_mapping(node) if isinstance(node, yaml.MappingNode)
            else loader.construct_sequence(node) if isinstance(node, yaml.SequenceNode)
            else loader.construct_scalar(node)
        ),
    )


def _load(text: str) -> dict[str, Any]:
    return yaml.load(text, Loader=_Loader) or {}


FILES = sorted(p for p in DEPLOYMENT.rglob("*.yml") if "docker-compose" in p.name)


def _secret_names(service: dict[str, Any]) -> list[str]:
    return [entry["source"] if isinstance(entry, dict) else str(entry) for entry in service.get("secrets") or []]


def non_file_secrets_of_read_only_services(document: dict[str, Any]) -> list[str]:
    secrets = document.get("secrets") or {}
    found = []
    for name, service in (document.get("services") or {}).items():
        if not isinstance(service, dict) or service.get("read_only") is not True:
            continue
        for secret in _secret_names(service):
            definition = secrets.get(secret)
            # A secret defined in another file is checked where it is defined.
            if isinstance(definition, dict) and "file" not in definition:
                found.append(f"{name}: {secret}")
    return found


def test_the_compose_files_are_found() -> None:
    assert any(p.name == "docker-compose.yml" and p.parent.name == "docker-compose" for p in FILES)
    assert any(p.parent.name == "model-server" for p in FILES)


@pytest.mark.parametrize("path", FILES, ids=lambda p: str(p.relative_to(DEPLOYMENT)))
def test_a_read_only_service_takes_only_file_secrets(path: Path) -> None:
    document = _load(path.read_text(encoding="utf-8"))
    assert non_file_secrets_of_read_only_services(document) == []


def test_the_rule_sees_each_shape() -> None:
    base = {"services": {"s": {"read_only": True, "secrets": ["k", {"source": "j"}]}}}
    assert non_file_secrets_of_read_only_services({**base, "secrets": {"k": {"file": "./k"}, "j": {"file": "./j"}}}) == []
    assert non_file_secrets_of_read_only_services({**base, "secrets": {"k": {"environment": "K"}, "j": {"file": "./j"}}}) == [
        "s: k"
    ]
    assert non_file_secrets_of_read_only_services({**base, "secrets": {"k": {"file": "./k"}, "j": {"content": "x"}}}) == [
        "s: j"
    ]
    writable = {"services": {"s": {"secrets": ["k"]}}, "secrets": {"k": {"environment": "K"}}}
    assert non_file_secrets_of_read_only_services(writable) == []
    merged = _load(
        "x: &ro {read_only: true}\nservices:\n  s:\n    <<: *ro\n    secrets: [k]\nsecrets:\n  k: {environment: K}\n"
    )
    assert non_file_secrets_of_read_only_services(merged) == ["s: k"]
