"""The PostgreSQL access check marks a chat file from the slim record document its statements return.

The behaviour itself is tested on a real database (tests/integration/graph_db/postgres/test_shared_chat_files.py)."""

from __future__ import annotations

import inspect
import re

import pytest

from app.services.graph_db.postgres import access

_SLIM = re.findall(r"/\* pipeshub:(graph\.\w+) \*/ SELECT [^\n]*?jsonb_build_object\(('accessRule'[^\n]*?)\) AS doc", inspect.getsource(access))


def test_every_statement_that_reads_the_asked_records_is_looked_at() -> None:
    assert {tag for tag, _ in _SLIM} == {"graph.records_by_virtual_id", "graph.access_targets", "graph.access_targets_vrid"}


@pytest.mark.parametrize(("tag", "fields"), _SLIM)
def test_the_slim_document_has_what_marks_a_chat_file(tag: str, fields: str) -> None:
    assert {"origin", "connectorId", "connectorName", "recordType"} <= set(re.findall(r"'(\w+)', ", fields)), tag
