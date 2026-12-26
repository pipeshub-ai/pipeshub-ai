"""Record fields follow folder visibility: the rule on its own, against a stand-in graph.

The real-store twins, with records written by the connector write path, are
``tests/integration/graph_permissions/connectors/test_record_parent_twins.py`` and
``tests/integration/graph_db/postgres/test_record_parent_twins_pg.py``.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.agents.actions.knowledge_graph.location import walk_ancestors
from app.api.record_parents import hide_record_parents_from_reader
from app.config.constants.arangodb import Connectors, OriginTypes
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.models import entities
from app.models.entities import (
    SOURCE_PATH_AS_STORED,
    FileRecord,
    RecordType,
    keeps_source_link,
    shown_web_url,
)
from tests.support.log_capture import failure_line

# app > drive > root > hidden > visible > file
NODES = {
    "app": {"id": "app", "type": "app", "name": "OneDrive"},
    "drive": {"id": "drive", "type": "recordGroup", "name": "Ops Drive", "groupType": "DRIVE"},
    "root": {"id": "root", "type": "record", "name": "root"},
    "hidden": {"id": "hidden", "type": "record", "name": "Hidden Name"},
    "visible": {"id": "visible", "type": "record", "name": "Visible"},
    "file": {"id": "file", "type": "record", "name": "report.docx", "connectorId": "app"},
}


def _up(child: str, parent: str) -> dict[str, str]:
    kind = NODES[parent]["type"]
    return {"parent_id": parent, "parent_type": kind, "via": "nodeRelations" if kind == "record" else "belongsTo"}


def _adjacency(*, hidden: bool = True) -> dict[str, Any]:
    above_visible = "hidden" if hidden else "root"
    parents = {"file": [_up("file", "visible"), _up("file", "drive")], "visible": [_up("visible", above_visible)],
               "hidden": [_up("hidden", "root")], "root": [_up("root", "drive")], "drive": [_up("drive", "app")]}
    nodes = {k: v for k, v in NODES.items() if hidden or k != "hidden"}
    return {"nodes": nodes, "parents": {k: v for k, v in parents.items() if k in nodes}}


def _details(connector: str = Connectors.ONEDRIVE.value) -> dict[str, Any]:
    return {
        "record": {
            "id": "file", "connectorId": "app", "connectorName": connector, "recordName": "report.docx",
            "parentNodeId": None, "externalParentId": "ext-visible", "recordGroupId": "drive", "externalGroupId": "ext-drive",
            "rootRecordGroupId": "drive", "webUrl": "https://acme-my.sharepoint.com/personal/ana/Documents/Hidden Name/Visible/report.docx",
            "fileRecord": {"id": "file", "path": "/drive/root:/Hidden Name/Visible", "localFsRelativePath": "Hidden Name/Visible",
                           "webUrl": "https://acme-my.sharepoint.com/personal/ana/Documents/Hidden Name/Visible/report.docx"},
        },
        "knowledgeBase": {"id": "drive", "name": "Ops Drive"},
        "folder": None,
    }


def _graph(readable: set[str], *, adjacency: dict | None = None, check: Exception | type[Exception] | None = None,
           app_type: str = "OneDrive") -> MagicMock:
    graph = MagicMock()
    # The record's app ("app"), which the link rule reads from the store.
    graph.get_document = AsyncMock(side_effect=lambda key, coll, *a, **k: {"_key": key, "type": app_type}
                                   if (key, coll) == ("app", "apps") else None)
    graph.get_user_by_user_id = AsyncMock(return_value={"id": "user-key", "userId": "user-1"})
    graph.get_record_parent_adjacency = AsyncMock(return_value=_adjacency() if adjacency is None else adjacency)
    source_of = {"visible": "ext-visible", "hidden": "ext-hidden", "root": "ext-root"}
    graph.get_records_by_record_ids = AsyncMock(side_effect=lambda ids, org_id, *a, **k: [
        {"id": i, "externalRecordId": source_of.get(i, f"ext-{i}")} for i in ids
    ])

    async def check_access(user_key: str, org_id: str, *, node_ids: list[str] = (), **_: object) -> MagicMock:
        if check is not None:
            raise check() if isinstance(check, type) else check   # a fresh error per call, as a store raises
        assert user_key == "user-key"
        return MagicMock(node_ids=frozenset(set(node_ids) & readable))

    graph.check_access = AsyncMock(side_effect=check_access)
    return graph


def _told(details: dict[str, Any]) -> dict[str, Any]:
    record = details["record"]
    return {**{k: record[k] for k in ("parentNodeId", "externalParentId", "recordGroupId", "externalGroupId", "rootRecordGroupId")},
            "path": record["fileRecord"]["path"], "localFsRelativePath": record["fileRecord"]["localFsRelativePath"],
            "knowledgeBase": details["knowledgeBase"]}


async def _run(graph: MagicMock, details: dict[str, Any]) -> dict[str, Any]:
    await hide_record_parents_from_reader(graph, "org-1", "user-1", details, containers=("knowledgeBase", "folder"))
    return _told(details)


@pytest.mark.asyncio
async def test_a_file_only_reader_is_told_no_parent_and_a_path_of_nothing_above() -> None:
    told = await _run(_graph({"file"}), _details())
    assert told == {"parentNodeId": None, "externalParentId": None, "recordGroupId": None, "externalGroupId": None,
                    "rootRecordGroupId": None, "path": "/", "localFsRelativePath": None, "knowledgeBase": None}


@pytest.mark.asyncio
async def test_a_reader_of_every_folder_keeps_every_parent_and_a_path_naming_them() -> None:
    told = await _run(_graph({"file", "visible", "hidden", "root", "drive"}), _details())
    assert told == {"parentNodeId": "visible", "externalParentId": "ext-visible", "recordGroupId": "drive",
                    "externalGroupId": "ext-drive", "rootRecordGroupId": "drive", "path": "/Ops Drive/Hidden Name/Visible",
                    "localFsRelativePath": None, "knowledgeBase": {"id": "drive", "name": "Ops Drive"}}


@pytest.mark.asyncio
async def test_a_hidden_folder_changes_nothing_a_reader_of_the_rest_is_told() -> None:
    readable = {"file", "visible", "root", "drive"}
    with_hidden = await _run(_graph(readable), _details())
    details = _details()
    for holder in (details["record"], details["record"]["fileRecord"]):
        holder["webUrl"] = holder["webUrl"].replace("Hidden Name/", "")
    details["record"]["fileRecord"]["path"] = "/drive/root:/Visible"
    without = await _run(_graph(readable, adjacency=_adjacency(hidden=False)), details)
    assert with_hidden == without
    assert with_hidden["path"] == "/Ops Drive/Visible"   # the library root left out, as the breadcrumbs show it


def _hidden_directly_above(hidden: bool) -> dict:
    # app > drive > root > visible > [hidden] > file: the reader reads visible, not hidden
    above_file = "hidden" if hidden else "visible"
    parents = {"file": [_up("file", above_file), _up("file", "drive")], "hidden": [_up("hidden", "visible")],
               "visible": [_up("visible", "root")], "root": [_up("root", "drive")], "drive": [_up("drive", "app")]}
    nodes = {k: v for k, v in NODES.items() if hidden or k != "hidden"}
    return {"nodes": nodes, "parents": {k: v for k, v in parents.items() if k in nodes}}


@pytest.mark.asyncio
async def test_a_hidden_folder_directly_above_changes_no_parent() -> None:
    """The parent is the last record of the reader's trail: a hidden folder right above the file is as if it were not
    there, so the reader is told the readable folder above it either way."""
    told = []
    for hidden in (False, True):
        details = _details()
        details["record"]["externalParentId"] = "ext-hidden" if hidden else "ext-visible"
        told.append(await _run(_graph({"file", "visible", "root", "drive"}, adjacency=_hidden_directly_above(hidden)), details))
    assert told[0] == told[1]
    assert (told[0]["parentNodeId"], told[0]["externalParentId"]) == ("visible", "ext-visible")


@pytest.mark.asyncio
async def test_every_parent_field_is_answered_whether_or_not_the_store_kept_it() -> None:
    """A store that keeps no null (Neo4j, PostgreSQL) leaves a file at the top of its drive without the keys; the
    reader is told the same keys either way."""
    stored, missing = _details(), _details()
    for key in ("parentNodeId", "externalParentId", "rootRecordGroupId"):
        missing["record"].pop(key)
    for details in (stored, missing):
        await _run(_graph({"file"}), details)
    keys = {"parentNodeId", "externalParentId", "recordGroupId", "externalGroupId", "rootRecordGroupId"}
    assert keys <= set(stored["record"]) and keys <= set(missing["record"])
    assert {k: stored["record"][k] for k in keys} == {k: missing["record"][k] for k in keys}


@pytest.mark.asyncio
async def test_a_failed_source_id_read_names_no_parent() -> None:
    graph = _graph({"file", "visible", "root", "drive"})
    graph.get_records_by_record_ids = AsyncMock(side_effect=TimeoutError)
    told = await _run(graph, _details())
    assert told["externalParentId"] is None and told["parentNodeId"] is None and told["path"] is None


@pytest.mark.asyncio
async def test_a_trail_cut_by_the_readable_step_bound_answers_no_path() -> None:
    """More readable folders than the walk takes: the trail does not reach the app, so no path claims to be whole."""
    nodes = {"app": NODES["app"], "file": NODES["file"]}
    parents: dict[str, list] = {}
    below = "file"
    for i in range(25):
        nodes[f"f{i}"] = {"id": f"f{i}", "type": "record", "name": f"Folder {i}"}
        parents[below] = [{"parent_id": f"f{i}", "parent_type": "record", "via": "nodeRelations"}]
        below = f"f{i}"
    parents[below] = [{"parent_id": "app", "parent_type": "app", "via": "belongsTo"}]
    details = _details()
    told = await _run(_graph(set(nodes), adjacency={"nodes": nodes, "parents": parents}), details)
    assert told["path"] is None and told["parentNodeId"] == "f0"


@pytest.mark.asyncio
async def test_a_trail_that_could_not_be_read_withholds_the_path() -> None:
    details = _details()
    told = await _run(_graph({"file", "visible", "root", "drive"}, adjacency={"nodes": {}, "parents": {}}), details)
    assert (told["path"], told["parentNodeId"], told["externalParentId"]) == (None, None, None)
    assert told["recordGroupId"] == "drive"     # judged on its own


@pytest.mark.asyncio
async def test_an_access_check_that_cannot_answer_drops_every_parent_and_says_so_once(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        told = await _run(_graph({"file", "visible", "hidden", "root", "drive"}, check=PermissionVerificationUnavailableError),
                          _details())
    assert told == {"parentNodeId": None, "externalParentId": None, "recordGroupId": None, "externalGroupId": None,
                    "rootRecordGroupId": None, "path": None, "localFsRelativePath": None, "knowledgeBase": None}
    failure_line(caplog.records, "record.parents_check_failed", "internal", logging.ERROR)


@pytest.mark.asyncio
async def test_an_unknown_reader_is_told_no_parent() -> None:
    graph = _graph({"file", "visible", "hidden", "root", "drive"})
    graph.get_user_by_user_id = AsyncMock(return_value=None)
    told = await _run(graph, _details())
    assert told["externalParentId"] is None and told["path"] is None and told["knowledgeBase"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("connector", ["ONEDRIVE", "SHAREPOINT ONLINE", "DROPBOX", "BOOKSTACK", "SOME_NEW_CONNECTOR", None])
async def test_a_source_not_known_to_keep_its_link_gives_every_reader_the_records_page(connector: str | None) -> None:
    for readable in ({"file"}, {"file", "visible", "hidden", "root", "drive"}):
        details = _details(connector)
        if connector is None:
            details["record"].pop("connectorName")
        await _run(_graph(readable), details)
        record = details["record"]
        assert (record["webUrl"], record["fileRecord"]["webUrl"], record["hideWeburl"]) == ("/record/file", "/record/file", True)


@pytest.mark.asyncio
@pytest.mark.parametrize("connector", [Connectors.BOX.value, Connectors.GOOGLE_DRIVE_WORKSPACE.value, Connectors.CONFLUENCE.value])
async def test_a_source_whose_link_names_only_the_item_keeps_it(connector: str) -> None:
    details = _details(connector)
    details["record"]["webUrl"] = "https://app.box.com/file/123"
    await _run(_graph({"file"}, app_type=connector), details)
    assert details["record"]["webUrl"] == "https://app.box.com/file/123" and "hideWeburl" not in details["record"]


@pytest.mark.asyncio
@pytest.mark.parametrize("app_type", ["SharePoint Online", "Drive", None])
async def test_a_source_name_that_is_not_its_apps_keeps_no_link(app_type: str | None) -> None:
    """The app decides. A Box name on a record of another app, or of an app the store did not answer, gives
    the record's page."""
    details = _details(Connectors.BOX.value)
    details["record"]["webUrl"] = "https://app.box.com/file/123"
    await _run(_graph({"file"}, app_type=app_type), details)
    assert (details["record"]["webUrl"], details["record"]["hideWeburl"]) == ("/record/file", True)


@pytest.mark.asyncio
@pytest.mark.parametrize("connector", [Connectors.S3.value, Connectors.BOX.value, Connectors.LOCAL_FS.value])
async def test_a_link_the_record_hides_is_its_page_even_for_a_source_that_keeps_links(connector: str) -> None:
    details = _details(connector)
    details["record"]["webUrl"] = "https://console.example/buckets/fin/Board%20Only/plan.pdf"
    details["record"]["hideWeburl"] = True
    await _run(_graph({"file"}), details)
    record = details["record"]
    assert "Board%20Only" not in str(details)
    assert (record["webUrl"], record["hideWeburl"]) == ("/record/file", True)


@pytest.mark.asyncio
@pytest.mark.parametrize("connector", sorted(SOURCE_PATH_AS_STORED))
async def test_a_source_that_keeps_its_links_answers_its_stored_path_only_to_a_reader_of_its_container(connector: str) -> None:
    """An item can be shared without its folders on any source (a Nextcloud or Dropbox share, a repository file, a
    bucket object): a reader of the file alone is told a path from their own trail; a reader of the record's
    container gets the stored path, which some readers open locally."""
    told = await _run(_graph({"file"}, app_type=connector), _details(connector))
    assert (told["path"], told["localFsRelativePath"]) == ("/", None), told
    with_folders = await _run(_graph({"file", "visible", "hidden", "root"}, app_type=connector), _details(connector))
    # The trail of a reader of every folder but not the drive: no drive, and not the stored path.
    assert with_folders["path"].endswith("/Hidden Name/Visible") and not with_folders["path"].startswith(("/drive", "/Ops")), with_folders
    full = await _run(_graph({"file", "visible", "hidden", "root", "drive"}, app_type=connector), _details(connector))
    assert (full["path"], full["localFsRelativePath"]) == ("/drive/root:/Hidden Name/Visible", "Hidden Name/Visible"), full


@pytest.mark.asyncio
async def test_a_reader_of_the_root_group_but_not_the_records_own_group_is_not_told_the_stored_path() -> None:
    # The stored path names folders of the record's own group: the decision reads the stored groups, not the ones
    # already cleared for the reader, or a denied group would drop out and the root group alone would decide.
    nextcloud = Connectors.NEXTCLOUD.value
    details = _details(nextcloud)
    details["record"] |= {"recordGroupId": "inner", "externalGroupId": "ext-inner"}
    told = await _run(_graph({"file", "visible", "hidden", "root", "drive"}, app_type=nextcloud), details)
    assert told["recordGroupId"] is None and told["rootRecordGroupId"] == "drive", told
    assert told["localFsRelativePath"] is None and told["path"] != "/drive/root:/Hidden Name/Visible", told


@pytest.mark.asyncio
async def test_a_stored_source_name_that_is_not_the_apps_keeps_no_stored_path() -> None:
    # A record of a OneDrive app that holds a container-level source's name: the app decides, as for the link.
    full = await _run(_graph({"file", "visible", "hidden", "root", "drive"}), _details(Connectors.NEXTCLOUD.value))
    assert full["path"] == "/Ops Drive/Hidden Name/Visible", full


@pytest.mark.asyncio
async def test_a_hidden_folder_changes_nothing_a_container_level_sources_file_only_reader_is_told() -> None:
    readable = {"file", "visible", "root"}
    nextcloud = Connectors.NEXTCLOUD.value
    with_hidden = await _run(_graph(readable, app_type=nextcloud), _details(nextcloud))
    details = _details(nextcloud)
    for holder in (details["record"], details["record"]["fileRecord"]):
        holder["webUrl"] = holder["webUrl"].replace("Hidden Name/", "")
    details["record"]["fileRecord"]["path"] = "/drive/root:/Visible"
    assert with_hidden == await _run(_graph(readable, app_type=nextcloud), details)


@pytest.mark.asyncio
async def test_a_payload_without_records_asks_the_graph_nothing() -> None:
    graph = _graph(set())
    payload = {"searchResults": [{"metadata": {"recordId": "file"}}], "records": [{"_key": "k", "recordName": "a"}]}
    await hide_record_parents_from_reader(graph, "org-1", "user-1", payload)
    graph.get_user_by_user_id.assert_not_awaited()
    graph.check_access.assert_not_awaited()


def test_the_trail_skips_a_hidden_folder_instead_of_stopping_at_it() -> None:
    readable = {"file", "visible", "root", "drive"}
    with_hidden = walk_ancestors("file", _adjacency(), readable=readable, own_app="app")
    without = walk_ancestors("file", _adjacency(hidden=False), readable=readable, own_app="app")
    assert [s["id"] for s in with_hidden] == [s["id"] for s in without] == ["app", "drive", "root", "visible"]


def test_the_model_is_given_no_source_parent_id_and_the_records_page_for_a_folder_link() -> None:
    """The record header names no parent: a reader of the record may not read its folder; its readable parents
    reach the model only through the per-reader Location line. A source link that spells folders is the record page."""
    record = FileRecord(
        id="file", org_id="org-1", record_name="report.docx", record_type=RecordType.FILE, external_record_id="ext-file",
        version=1, origin=OriginTypes.CONNECTOR, connector_name=Connectors.ONEDRIVE, connector_id="app",
        parent_external_record_id="ext-hidden-folder", parent_node_id="sub", is_file=True, path="/drive/root:/Hidden Name",
        weburl="https://acme-my.sharepoint.com/personal/ana/Documents/Hidden Name/report.docx",
    )
    context = record.to_llm_context(frontend_url="https://app.example")
    assert "ext-hidden-folder" not in context and "Hidden Name" not in context
    assert "External Parent ID" not in context
    assert "Web URL: https://app.example/record/file" in context


def test_shown_web_url_keeps_a_hidden_link_hidden_and_an_id_link_as_it_is() -> None:
    entities.remember_app_types({"s3": "S3", "box": "Box", "dropbox": "Dropbox"})
    assert shown_web_url("https://s3.example/b/k", True, Connectors.S3.value, "r", "https://app.example", connector_id="s3") is None
    assert shown_web_url("https://app.box.com/file/1", False, Connectors.BOX.value, "r", None,
                         connector_id="box") == "https://app.box.com/file/1"
    assert shown_web_url("https://x/Hidden/f", False, Connectors.DROPBOX.value, "r", "https://app.example",
                         connector_id="dropbox") == "https://app.example/record/r"


@pytest.mark.parametrize("name", ["SOURCE_PATH_AS_STORED", "ITEM_ONLY_LINKS"])
def test_the_node_api_keeps_links_and_paths_for_the_same_sources(name: str) -> None:
    ts = (Path(__file__).resolve().parents[4] / "nodejs/apps/src/modules/enterprise_search/utils/internal-record-fields.ts").read_text()
    block = re.search(rf"{name}: ReadonlySet<string> = new Set\(\[(.*?)\]\)", ts, re.S)
    assert block, f"{name} is not in internal-record-fields.ts"
    node = set(re.findall(r"'([^']+)'", block.group(1)))
    # The same sources, less those this build ships without (no record of one can exist here).
    assert set(getattr(entities, name)) == node & {c.value for c in Connectors}, node ^ set(getattr(entities, name))


def test_an_unknown_source_keeps_no_link() -> None:
    entities.remember_app_types({"new": "Some New Connector"})
    assert not keeps_source_link("SOME_NEW_CONNECTOR", "new") and not keeps_source_link(None, "new")
    assert shown_web_url("https://x/Hidden/f", False, "SOME_NEW_CONNECTOR", "r", "https://app.example",
                         connector_id="new") == "https://app.example/record/r"


@pytest.mark.asyncio
async def test_an_empty_relative_path_reads_like_one_spelling_a_hidden_folder() -> None:
    """A relative path stored as "" (an item at the top) and one that names a hidden folder are both null, so
    the field reads the same with or without the folder; the path is the trail's either way."""
    told = []
    for stored in ("", "Hidden Name"):
        details = _details()
        details["record"]["fileRecord"].update(path="" if not stored else "/drive/root:/Hidden Name", localFsRelativePath=stored)
        told.append(await _run(_graph({"file", "visible", "root", "drive"}), details))
    assert told[0] == told[1] and told[0]["localFsRelativePath"] is None, told
    assert told[0]["path"] == "/Ops Drive/Visible", told


def test_a_records_page_is_given_relative_when_the_apps_address_is_unknown() -> None:
    """Without the app's address the record page is the app's own relative page, never no link."""
    assert shown_web_url("https://x/Hidden/f", False, "SOME_NEW_CONNECTOR", "r", None, connector_id="new") == "/record/r"
    assert shown_web_url("https://x/Hidden/f", False, Connectors.ONEDRIVE.value, "r", None, connector_id="od") == "/record/r"
