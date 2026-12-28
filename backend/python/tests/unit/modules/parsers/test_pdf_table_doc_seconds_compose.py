"""A Compose install gets each table mode's own document budget: Compose leaves PDF_TABLE_MODEL_DOC_SECONDS blank
unless the operator sets it, so the shadow run keeps its 300 s and a hybrid parse its 600 s."""
from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from app.modules.parsers.pdf import table_hybrid_emit, table_hybrid_flow

COMPOSE_DIR = Path(__file__).resolve().parents[6] / "deployment" / "docker-compose"
NAME = "PDF_TABLE_MODEL_DOC_SECONDS"


class _ComposeLoader(yaml.SafeLoader):
    """Reads Compose's own tags (``!reset``, ``!override``) as their plain value."""


_ComposeLoader.add_multi_constructor("!", lambda loader, _suffix, node: (
    loader.construct_scalar(node) if isinstance(node, yaml.ScalarNode)
    else loader.construct_sequence(node) if isinstance(node, yaml.SequenceNode) else loader.construct_mapping(node)
))


def compose_defaults() -> dict[str, str]:
    """The value each Compose file gives the variable when the operator sets nothing, by file and service."""
    found: dict[str, str] = {}
    for path in sorted(COMPOSE_DIR.glob("docker-compose*.yml")):
        services = (yaml.load(path.read_text(encoding="utf-8"), Loader=_ComposeLoader) or {}).get("services") or {}
        for service, spec in services.items():
            env = (spec.get("environment") if isinstance(spec, dict) else None) or []
            entries = env if isinstance(env, list) else [f"{k}={v}" for k, v in env.items()]
            for entry in entries:
                key, _, value = str(entry).partition("=")
                if key == NAME:
                    unset = re.fullmatch(r"\$\{" + NAME + r":-([^}]*)\}", value)
                    found[f"{path.name}:{service}"] = unset.group(1) if unset else value
    return found


def test_compose_passes_the_variable_somewhere() -> None:
    assert compose_defaults(), "no Compose file passes the variable; this test no longer checks anything"


@pytest.mark.parametrize(("where", "value"), sorted(compose_defaults().items()))
def test_each_mode_keeps_its_own_budget_under_compose(monkeypatch: pytest.MonkeyPatch, where: str, value: str) -> None:
    monkeypatch.setenv(NAME, value)
    assert table_hybrid_flow.doc_seconds() == table_hybrid_flow.DEFAULT_DOC_SECONDS, where
    assert table_hybrid_emit.emit_doc_seconds() == table_hybrid_emit.EMIT_DOC_SECONDS_DEFAULT, where
