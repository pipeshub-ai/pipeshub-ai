"""The store-clock switch (``attr_rev.ATTR_REV_WRITE``) is on, and nothing that reads the fields for an answer is on beside it.

The switch is store-wide: ArangoDB's computed values, PostgreSQL's trigger setting (the app's units and the migrator's
transactions), Neo4j's bumps and the deletion log all follow the one constant. Turning it on writes ``attrRev``,
``changedAt`` and deletion log rows; no answer reads them until a connector is on ``SOURCE_ATTRIBUTE_WRITERS`` (its claim
writer and coverage) or the record index projector is on.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import TYPE_CHECKING

from app.config.constants.arangodb import Connectors
from app.models import content_state, entities
from app.modules.record_index import projector
from app.services.graph_db import attr_rev

if TYPE_CHECKING:
    import pytest

RELEASE = Path(__file__).resolve().parents[4].parent / "db" / "lib" / "release.py"


def _migrator_switch() -> object:
    tree = ast.parse(RELEASE.read_text())
    return next(n.value.value for n in tree.body if isinstance(n, ast.Assign) and n.targets[0].id == "ATTR_REV_WRITE")


def test_the_store_clock_switch_is_on_for_the_app_and_the_migrator() -> None:
    assert attr_rev.ATTR_REV_WRITE is True
    assert _migrator_switch() is True


def test_the_readers_of_the_fields_stay_off() -> None:
    """The record index projector and the content state writes each turn on in a later, reviewed change."""
    assert projector.RECORD_INDEX_V2_WRITE is False
    assert not projector.switched_on()
    assert content_state.CONTENT_STATE_WRITE is False


def test_with_the_writers_list_empty_no_connector_writes_claims(monkeypatch: pytest.MonkeyPatch) -> None:
    """The switch alone sends no connector's values through the claim writer, so no key records coverage and none answers."""
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset())
    assert attr_rev.ATTR_REV_WRITE
    assert [c for c in Connectors if entities.writes_claims(c) or entities.writes_values(c)] == []
