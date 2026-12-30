"""A record's source link follows its app, and a write never stores a parser's default source name.

A parser reads a missing or unknown stored ``connectorName`` as the knowledge base, which keeps its stored link.
(a) Writing that parsed record back must leave the stored name as it was. (b) The link rule decides by the record's
app (its connector instance's type, read from the store), with the stored name as a check: a missing, unknown or
other name, or an app not known, keeps no link. So the knowledge-base default never matches the app of a
SharePoint file, whatever path the record took (a write, a dump, a copy). The header names the app.
"""

from __future__ import annotations

import asyncio
import copy
import pickle
from typing import Any

import pytest

from app.models.entities import (
    FileRecord,
    Record,
    answered_link,
    app_source,
    app_type_of,
    keeps_source_link,
    learn_app_types,
    link_source_of,
    remember_app_types,
    shown_web_url,
)
from app.utils.chat_helpers import create_record_instance_from_dict, record_graph_map

SP = "https://contoso.sharepoint.com/sites/Board/Shared%20Documents/Board%20Secret/plan.docx"
BOX = "https://app.box.com/file/42"
_FILE_DOC = {"_key": "r1", "orgId": "o1", "name": "plan.docx", "isFile": True}


def _parsed(conn: object, web_url: str = SP, connector_id: str = "sp-app") -> FileRecord:
    base = {"_key": "r1", "orgId": "o1", "recordName": "plan.docx", "recordType": "FILE", "externalRecordId": "e1",
            "version": 1, "origin": "CONNECTOR", "connectorId": connector_id, "webUrl": web_url,
            "createdAtTimestamp": 1, "updatedAtTimestamp": 1}
    if conn is not None:
        base["connectorName"] = conn
    return FileRecord.from_arango_record(dict(_FILE_DOC), base)


def _link(rec: Record) -> str | None:
    return shown_web_url(rec.weburl, rec.hide_weburl, link_source_of(rec), rec.id, None, connector_id=rec.connector_id)


@pytest.fixture
def apps() -> None:
    # As the store holds them: the registry's display names, not the record's spelling.
    remember_app_types({"sp-app": "SharePoint Online", "box-app": "Box", "kb-app": "KB"})


# (a) the write -------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("conn", [None, "NEW_CONNECTOR", "", 7, "sharepoint online"])
def test_a_parsed_record_written_back_leaves_a_missing_or_unknown_name_as_stored(conn: object) -> None:
    rec = _parsed(conn)
    assert rec.connector_name.value == "KB"
    assert "connectorName" not in rec.to_arango_base_record()


@pytest.mark.parametrize("conn", ["SHAREPOINT ONLINE", "BOX", "KB"])
def test_a_parsed_record_with_a_known_name_writes_that_name(conn: str) -> None:
    assert _parsed(conn).to_arango_base_record()["connectorName"] == conn


def test_a_record_a_connector_builds_writes_its_own_name() -> None:
    rec = Record(id="r1", org_id="o1", record_name="a", record_type="FILE", external_record_id="e1",
                 connector_name="BOX", connector_id="box-app", origin="CONNECTOR", version=1)
    assert rec.to_arango_base_record()["connectorName"] == "BOX"


def test_a_copy_of_a_parsed_record_still_leaves_the_name_alone() -> None:
    rec = _parsed(None).model_copy(update={"record_name": "renamed.docx"})
    doc = rec.to_arango_base_record()
    assert "connectorName" not in doc and doc["recordName"] == "renamed.docx"


# (b) the rule reads the app ------------------------------------------------------------------------------------------

@pytest.mark.usefixtures("apps")
@pytest.mark.parametrize(("name", "connector_id", "keeps"), [
    ("BOX", "box-app", True),                    # the app's own name, a source that keeps links
    ("KB", "kb-app", True),
    ("KB", "sp-app", False),                     # the parser's default written over a SharePoint file's name
    ("BOX", "sp-app", False),                    # any other name
    (None, "box-app", False),                    # missing
    ("box", "box-app", False),                   # wrong case
    ("BOX", "unknown-app", False),               # an app the store did not answer
    ("BOX", None, False),
    ("SHAREPOINT ONLINE", "sp-app", False),      # its own name, but a source whose links spell folders
])
def test_the_link_rule_keeps_a_link_only_for_the_records_own_app(name: object, connector_id: object,
                                                                  keeps: bool) -> None:
    assert keeps_source_link(name, connector_id) is keeps
    assert (answered_link(BOX, False, name, "r1", connector_id=connector_id) == BOX) is keeps


def test_an_app_type_is_read_as_the_connector_name_it_stands_for() -> None:
    assert app_source("SharePoint Online") == "SHAREPOINT ONLINE"
    assert app_source("Drive_Workspace") == "DRIVE WORKSPACE"
    assert app_source("") is None and app_source(None) is None and app_source(3) is None


@pytest.mark.usefixtures("apps")
@pytest.mark.parametrize("conn", [None, "NEW_CONNECTOR", "KB"])
def test_a_sharepoint_file_whose_stored_name_is_missing_unknown_or_the_default_gives_its_page(conn: object) -> None:
    assert _link(_parsed(conn)) == "/record/r1"


@pytest.mark.usefixtures("apps")
def test_a_box_file_of_a_box_app_keeps_its_link() -> None:
    assert _link(_parsed("BOX", BOX, "box-app")) == BOX


# Dumps and copies: the stored name is lost, the knowledge-base default never matches a SharePoint app ---------------

@pytest.mark.usefixtures("apps")
@pytest.mark.parametrize("conn", [None, "NEW_CONNECTOR"])
@pytest.mark.parametrize("make", ["model_copy", "deepcopy", "pickle", "validate_dump", "init_dump"])
def test_every_copy_of_a_parsed_record_gives_its_page(conn: object, make: str) -> None:
    rec = _parsed(conn)
    made = {
        "model_copy": rec.model_copy,
        "deepcopy": lambda: copy.deepcopy(rec),
        "pickle": lambda: pickle.loads(pickle.dumps(rec)),
        "validate_dump": lambda: FileRecord.model_validate(rec.model_dump()),
        "init_dump": lambda: FileRecord(**rec.model_dump()),
    }[make]()
    assert _link(made) == "/record/r1"


@pytest.mark.parametrize("conn", [None, "NEW_CONNECTOR"])
def test_a_graph_map_built_from_a_dump_names_no_source(conn: object) -> None:
    assert record_graph_map(_parsed(conn).model_dump(), "r1")["connectorName"] is None


@pytest.mark.usefixtures("apps")
@pytest.mark.parametrize("conn", [None, "NEW_CONNECTOR"])
def test_a_record_dict_from_a_dump_keeps_no_stored_name(conn: object) -> None:
    rec = create_record_instance_from_dict(_parsed(conn).model_dump())
    assert rec is not None and rec.link_source is None
    assert _link(rec) == "/record/r1"


# The header --------------------------------------------------------------------------------------------------------

@pytest.mark.usefixtures("apps")
@pytest.mark.parametrize("conn", [None, "NEW_CONNECTOR", "KB"])
def test_the_header_names_the_records_app(conn: object) -> None:
    header = _parsed(conn).to_llm_context()
    assert "Connector: SHAREPOINT ONLINE" in header and "Connector: KB" not in header
    assert "Web URL: /record/r1" in header


@pytest.mark.parametrize(("conn", "shown"), [(None, "unknown"), ("", "unknown"), ("NEW_CONNECTOR", "NEW_CONNECTOR")])
def test_without_its_app_the_header_names_what_the_document_held_never_the_default(conn: object, shown: str) -> None:
    header = _parsed(conn).to_llm_context()
    assert f"Connector: {shown}" in header and "Connector: KB" not in header


# learn_app_types: read from the store, fail closed -------------------------------------------------------------------

class _Apps:
    def __init__(self, docs: dict[str, Any]) -> None:
        self.docs = docs
        self.asked: list[str] = []

    async def get_document(self, key: str, collection: str) -> Any:  # noqa: ANN401
        self.asked.append(key)
        assert collection == "apps"
        value = self.docs.get(key)
        if isinstance(value, BaseException):
            raise value
        if value == "slow":
            await asyncio.sleep(10)
        return value


async def test_learned_app_types_decide_and_are_read_once(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.models.entities as entities

    monkeypatch.setattr(entities, "APP_TYPE_LOOKUP_TIMEOUT_SECONDS", 0.05)
    store = _Apps({"box-app": {"type": "Box"}, "down": RuntimeError("store down"), "slow": "slow",
                   "stub": {"type": "stub"}, "gone": None})
    ids = ["box-app", "down", "slow", "stub", "gone", None, ""]
    await learn_app_types(store, ids)
    assert app_type_of("box-app") == "Box"
    assert [app_type_of(i) for i in ("down", "slow", "stub", "gone")] == [None] * 4
    assert keeps_source_link("BOX", "box-app") and not keeps_source_link("BOX", "down")
    await learn_app_types(store, iter(ids))
    assert sorted(store.asked) == ["box-app", "down", "gone", "slow", "stub"]


async def test_learning_without_a_store_leaves_every_app_unknown() -> None:
    await learn_app_types(None, ["box-app"])
    assert app_type_of("box-app") is None


# The same two rules on the other surfaces that carried the default -------------------------------------------------

@pytest.mark.usefixtures("apps")
def test_a_lookup_match_of_a_parsed_record_names_its_app_never_the_default() -> None:
    from app.agents.actions.knowledge_graph.resolver import _record_to_match

    match = _record_to_match(_parsed(None), "r1")
    assert match.web_url == "/record/r1"
    assert match.connector_name == "SHAREPOINT ONLINE"


def _group_doc(**fields: object) -> dict:
    return {"_key": "g1", "orgId": "o1", "groupName": "Ops", "externalGroupId": "x", "connectorId": "sp-app",
            "groupType": "DRIVE", **fields}


def test_a_parsed_record_group_written_back_leaves_a_missing_name_as_stored() -> None:
    from app.models.entities import RecordGroup

    group = RecordGroup.from_arango_base_record_group(_group_doc())
    assert group.connector_name.value == "KB"
    doc = group.model_copy(update={"name": "Ops renamed"}).to_arango_base_record_group()
    assert "connectorName" not in doc and doc["groupName"] == "Ops renamed"


def test_a_record_group_with_a_known_name_writes_that_name() -> None:
    from app.models.entities import RecordGroup

    assert RecordGroup.from_arango_base_record_group(
        _group_doc(connectorName="SHAREPOINT ONLINE")).to_arango_base_record_group()["connectorName"] == "SHAREPOINT ONLINE"
    built = RecordGroup(name="Ops", external_group_id="x", connector_name="BOX", connector_id="box-app", group_type="DRIVE")
    assert built.to_arango_base_record_group()["connectorName"] == "BOX"


@pytest.mark.parametrize(("app_type", "source"), [
    ("Local FS", "LOCAL_FS"), ("LOCAL_FS", "LOCAL_FS"), ("Coding Sandbox", "CODING_SANDBOX"),
    ("CODING_SANDBOX", "CODING_SANDBOX"), ("Local Repository", "LOCAL REPOSITORY"), ("SharePoint Online", "SHAREPOINT ONLINE"),
])
def test_an_app_type_spelled_with_spaces_or_underscores_is_its_connectors_own_value(app_type: str, source: str) -> None:
    assert app_source(app_type) == source


def test_a_local_fs_record_of_its_own_app_keeps_its_link() -> None:
    from app.models.entities import forget_app_types, learn_app_types

    class Apps:
        async def get_document(self, key: str, collection: str) -> dict | None:
            return {"_key": key, "type": "Local FS"} if (key, collection) == ("lfs-app", "apps") else None

    forget_app_types()
    try:
        asyncio.run(learn_app_types(Apps(), ["lfs-app"]))
        assert keeps_source_link("LOCAL_FS", "lfs-app") is True
        assert answered_link("file:///home/a/notes.md", False, "LOCAL_FS", "r1", connector_id="lfs-app") == \
            "file:///home/a/notes.md"
    finally:
        forget_app_types()
