"""A change by a connected app limited to a folder sees the folder as it is now.

What a limit's folders hold is remembered for a while (``selection_scope``). Reads use that memory; a write, and the
folder check an upload makes before it stores anything, walk the graph again, so an item moved out of the folder is
refused at once and one just put in it is admitted at once. Real ``outside_connection``, fake graph.
"""

import contextlib
import json
from collections.abc import Iterable
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from app.api.connection_limit import (
    ids_outside_connection_on_restore,
    keep_path_inside_connection,
)
from app.connectors.sources.localKB.api.kb_router import move_record, update_record
from app.modules.retrieval import selection_scope
from app.modules.retrieval.selection_scope import (
    CONNECTION_OUTSIDE_MESSAGE,
    SelectionScope,
)
from app.services.graph_db.interface.graph_db_provider import AccessCheck

LIMIT = {"apps": [], "recordGroups": [], "records": ["picked"]}
NODES = ("picked", "sub", "other")


@pytest.fixture(autouse=True)
def _forget() -> None:
    selection_scope._memo.clear()


def _graph(inside: set[str]) -> AsyncMock:
    """``inside`` is what the picked folder holds; a test changes it to move a subfolder."""
    graph = AsyncMock()
    graph.get_user_by_user_id = AsyncMock(return_value={"_key": "ukey-1"})
    graph.get_document = AsyncMock(return_value={"connectorId": "kb-1"})

    async def get_selection_nodes(*_: object, **__: object) -> dict:
        return {"groups": [], "records": [{"id": i, "connectorId": "kb-1"} for i in sorted(inside)], "truncated": False}

    async def check_access(
        user_key: str, org_id: str, *, node_ids: Iterable[str] = (),
        scopes: Iterable[SelectionScope] = (), **_: object,
    ) -> AccessCheck:
        ids = frozenset(node_ids)
        return AccessCheck(
            node_ids=ids,
            node_ids_in_scope=frozenset(i for i in ids if all(s.admits({"id": i, "connectorId": "kb-1"}) for s in scopes)),
        )

    graph.get_selection_nodes = AsyncMock(side_effect=get_selection_nodes)
    graph.check_access = AsyncMock(side_effect=check_access)
    return graph


def _request(graph: AsyncMock, method: str = "GET", route: str = "", **path: str) -> MagicMock:
    request = MagicMock()
    request.method = method
    request.scope = {"route": SimpleNamespace(path=route)}
    request.path_params = path
    request.state.user = {"userId": "user-1", "orgId": "org-1", "isOAuth": True, "knowledgeLimit": LIMIT}
    request.app.state.graph_provider = graph
    return request


FOLDER = {"kb_id": "kb-1", "folder_id": "sub"}
RECORD = {"record_id": "sub"}
WRITES = [
    ("POST", "/api/v1/kb/{kb_id}/folder/{folder_id}/upload", FOLDER),
    ("POST", "/api/v1/kb/{kb_id}/folder/{folder_id}/subfolder", FOLDER),
    ("GET", "/api/v1/kb/{kb_id}/folder/{folder_id}/validate", FOLDER),
    ("PUT", "/api/v1/kb/record/{record_id}", RECORD),
    ("DELETE", "/api/v1/kb/record/{record_id}", RECORD),
]


async def _read(graph: AsyncMock) -> None:
    await keep_path_inside_connection(_request(graph, **RECORD))


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "route", "path"), WRITES)
async def test_a_subfolder_moved_out_takes_no_change_at_once(method: str, route: str, path: dict) -> None:
    inside = {"picked", "sub"}
    graph = _graph(inside)
    await _read(graph)
    inside.remove("sub")
    with pytest.raises(HTTPException) as refused:
        await keep_path_inside_connection(_request(graph, method, route, **path))
    assert refused.value.status_code == 403 and refused.value.detail == CONNECTION_OUTSIDE_MESSAGE


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "route", "path"), WRITES)
async def test_a_subfolder_just_put_in_takes_a_change_at_once(method: str, route: str, path: dict) -> None:
    inside = {"picked"}
    graph = _graph(inside)
    with pytest.raises(HTTPException):
        await _read(graph)
    inside.add("sub")
    await keep_path_inside_connection(_request(graph, method, route, **path))


@pytest.mark.asyncio
async def test_a_read_still_uses_the_memory() -> None:
    inside = {"picked", "sub"}
    graph = _graph(inside)
    await _read(graph)
    inside.remove("sub")
    await _read(graph)
    assert graph.get_selection_nodes.await_count == 1


@pytest.mark.asyncio
async def test_nothing_is_moved_into_a_folder_that_left_the_limit() -> None:
    inside = {"picked", "sub"}
    graph = _graph(inside)
    await _read(graph)
    inside.remove("sub")
    request = _request(graph, "PUT", record_id="picked")
    request.body = AsyncMock(return_value=b'{"newParentId": "sub"}')
    request.json = AsyncMock(return_value={"newParentId": "sub"})
    service = AsyncMock()
    with pytest.raises(HTTPException) as refused:
        await move_record(kb_id="kb-1", record_id="picked", request=request, kb_service=service)
    assert refused.value.status_code == 403 and refused.value.detail == CONNECTION_OUTSIDE_MESSAGE
    service.move_record.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_restore_judges_the_folder_as_it_is_now() -> None:
    inside = {"picked", "sub"}
    graph = _graph(inside)
    await _read(graph)
    inside.remove("sub")
    outside = await ids_outside_connection_on_restore(
        _request(graph, "POST"), graph, "org-1", "user-1", "kb-1", [], [{"record": {"_key": "gone"}, "parentId": "sub"}],
    )
    assert outside == {"gone"}


# A new version of a file, the check before its bytes are stored and the save after: the limit names folder "A" and file
# "F", which is in "A/B".
FILE_LIMIT = {"apps": [], "recordGroups": [], "records": ["A", "F"]}


CHECK = {"updates": {}, "checkOnly": True}
SAVE = {"updates": {"recordName": "F"}, "fileMetadata": {"extension": "md"}}


async def _new_version(
    graph: AsyncMock, limit: dict | None = FILE_LIMIT, body: dict = CHECK, service: AsyncMock | None = None,
) -> None:
    request = _request(graph, "PUT", "/api/v1/kb/record/{record_id}", record_id="F")
    request.state.user["knowledgeLimit"] = limit
    request.body = AsyncMock(return_value=json.dumps(body).encode())
    request.json = AsyncMock(return_value=body)
    service = service or AsyncMock()
    service.update_record.return_value = {"success": True}
    await keep_path_inside_connection(request)
    await update_record("F", request, kb_service=service, kafka_service=AsyncMock())


def _tree(inside: set[str], parent: str | None) -> AsyncMock:
    graph = _graph(inside)
    graph.get_record_parent_info = AsyncMock(return_value={"id": parent, "type": "record"} if parent else None)
    return graph


async def _refused(graph: AsyncMock) -> None:
    for body in (CHECK, SAVE):
        service = AsyncMock()
        with pytest.raises(HTTPException) as refused:
            await _new_version(graph, body=body, service=service)
        assert refused.value.status_code == 403 and refused.value.detail == CONNECTION_OUTSIDE_MESSAGE
        service.update_record.assert_not_awaited()  # its own refusals name what the folder holds


@pytest.mark.asyncio
async def test_a_new_version_is_refused_once_the_folder_above_left_the_limit() -> None:
    inside = {"A", "B", "F"}
    graph = _tree(inside, "B")
    await _new_version(graph)
    inside.remove("B")  # B moved out of A; the limit still names F, so F is still read
    await _refused(graph)


@pytest.mark.asyncio
async def test_a_new_version_is_refused_once_the_file_left_the_folder() -> None:
    graph = _tree({"A", "B", "F"}, "B")
    await _new_version(graph)
    graph.get_record_parent_info.return_value = {"id": "C", "type": "record"}
    await _refused(graph)


@pytest.mark.asyncio
@pytest.mark.parametrize("parent", [None, "kb-1"])
async def test_a_file_pick_adds_no_version_at_the_root(parent: str | None) -> None:
    graph = _tree({"F"}, parent)
    await _refused(graph)


@pytest.mark.asyncio
async def test_a_new_version_at_the_root_of_a_collection_in_the_limit() -> None:
    graph = _tree({"F"}, None)
    await _new_version(graph, {"apps": ["kb-1"], "recordGroups": [], "records": []})


@pytest.mark.asyncio
async def test_a_caller_without_a_limit_is_not_asked_where_the_file_is() -> None:
    graph = _tree(set(), "B")
    await _new_version(graph, None)
    graph.get_record_parent_info.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_rename_alone_is_not_asked_where_the_file_is() -> None:
    graph = _tree({"F"}, "B")
    service = AsyncMock()
    with contextlib.suppress(Exception):  # the answer needs a whole record; only the question matters here
        await _new_version(graph, body={"updates": {"recordName": "New"}}, service=service)
    graph.get_record_parent_info.assert_not_awaited()
    service.update_record.assert_awaited_once()
