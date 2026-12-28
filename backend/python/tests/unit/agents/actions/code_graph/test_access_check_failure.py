"""A record_id check the graph could not answer asks to try again, never "not an indexed code file", and is logged
once, by the tool, without the graph's text."""
import logging

import pytest

from app.agents.actions.code_graph import code_graph as cg
from app.utils.error_class import mark_error
from tests.support.log_capture import failure_line

from .conftest import CONN, ORG, USER, FakeGraphProvider

pytestmark = pytest.mark.asyncio

_DRIVER_TEXT = "graph down at 10.0.0.7:8529"


def _down(stamped: bool) -> ConnectionError:
    exc = ConnectionError(_DRIVER_TEXT)
    if stamped:
        mark_error(exc, "unavailable")
    return exc


class _Down(FakeGraphProvider):
    """The graph read named by ``method`` fails."""

    def __init__(self, method: str, exc: Exception) -> None:
        super().__init__()

        async def fail(*_args: object, **_kwargs: object) -> None:
            raise exc

        setattr(self, method, fail)


@pytest.mark.parametrize("method", [
    "check_record_access_with_details", "get_nodes_by_filters", "get_document", "get_file_paths_for_records",
], ids=["access check", "connector check", "record read", "path lookup"])
@pytest.mark.parametrize("stamped", [False, True], ids=["unrecorded", "db_layer_recorded"])
async def test_a_failed_check_asks_to_try_again_in_one_text_free_line(
    caplog: pytest.LogCaptureFixture, method: str, stamped: bool,
) -> None:
    tool = cg.CodeGraph({"org_id": ORG, "user_id": USER, "graph_provider": _Down(method, _down(stamped)),
                         "blob_store": object()})
    with caplog.at_level(logging.DEBUG):
        path, _, error = await tool._anchor_path(CONN, None, "rec-b")

    assert path is None
    assert "not an indexed code file" not in error["error"]
    assert "try again" in error["error"].lower()
    fields = failure_line(caplog.records, "code_graph.record_check.failed", "unavailable", logging.WARNING, "10.0.0.7",
                          handler="_anchor_path")
    assert fields["record_id"] == "rec-b"


async def test_a_readable_record_id_still_resolves() -> None:
    tool = cg.CodeGraph({"org_id": ORG, "user_id": USER, "graph_provider": FakeGraphProvider(), "blob_store": object()})
    path, _, error = await tool._anchor_path(CONN, None, "rec-b")
    assert error is None and path == "src/b.py"


class _SwallowsUnlessAsked(FakeGraphProvider):
    """``method`` is down; like the Neo4j, ArangoDB and PostgreSQL stores it logs and answers empty unless asked to raise."""

    def __init__(self, method: str, empty: object) -> None:
        super().__init__()

        async def down(*_a: object, raise_on_error: bool = False, **_k: object) -> object:
            if raise_on_error:
                raise ConnectionError("graph down")
            return empty

        setattr(self, method, down)


@pytest.mark.parametrize(("method", "empty"), [("get_file_paths_for_records", {}), ("get_nodes_by_filters", [])],
                         ids=["path lookup", "connector check"])
async def test_a_down_lookup_that_answers_empty_unless_asked_to_raise_still_asks_to_try_again(method, empty) -> None:
    tool = cg.CodeGraph({"org_id": ORG, "user_id": USER, "graph_provider": _SwallowsUnlessAsked(method, empty),
                         "blob_store": object()})
    path, _, error = await tool._anchor_path(CONN, None, "rec-b")
    assert path is None
    assert "not an indexed code file" not in error["error"]
    assert "try again" in error["error"].lower()
