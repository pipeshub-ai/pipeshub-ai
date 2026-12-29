"""After a restore from backup: every custom source is closed, its credentials off, until all of it was sent again."""
from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.core.base.data_store.graph_data_store import RESYNC_FIELDS
from app.connectors.sources.custom_source import restore
from app.connectors.sources.custom_source.model import CustomSourceEdition
from app.core.org_context import for_org
from app.schema.arango.documents import app_schema
from app.services.graph_db.ingest_rows import Page

TYPE = "Custom Source"


@pytest.fixture(autouse=True)
def _edition(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(restore.edition_services, "custom_source_edition",
                        lambda: CustomSourceEdition(capabilities=AsyncMock(), on_create=AsyncMock()), raising=False)


class Graph:
    def __init__(self, *apps: dict, orgs: tuple[str, ...] = ("o1", "o2")) -> None:
        self.apps = {a["_key"]: a for a in apps}
        self.orgs = orgs

    async def get_all_orgs(self, active: bool = False, **_kw) -> list[dict]:
        return [{"_key": o} for o in self.orgs]

    async def get_nodes_by_filters(self, _collection, filters, raise_on_error=False) -> list[dict]:
        return [dict(a) for a in self.apps.values() if a["orgId"] == filters["orgId"]]

    async def get_document(self, key, _collection, raise_on_error=False) -> dict | None:
        found = self.apps.get(key)
        return dict(found) if found else None



class Processor:
    """The two access writes, on the same app documents."""

    def __init__(self, graph: Graph) -> None:
        self.graph = graph
        self.data_store_provider = SimpleNamespace(execute_in_transaction=AsyncMock(return_value=0))  # no earlier text waits

    async def close_for_resync(self, connector_id: str, marks: dict) -> bool:
        self.graph.apps[connector_id].update(marks, accessLimit="NONE", accessCheckPending=None)
        return True

    async def reopen_after_resync(
        self, connector_id: str, permission_model, *, only_unshared: bool, restore_id: str,
    ) -> bool:
        app = self.graph.apps[connector_id]
        if not app.get("resyncRequired") or app.get("restoreId") != restore_id:
            return False
        if app.get("closedForResync"):
            app.update(accessLimit=None)
        if app.get("closedForResync"):
            app.update(resyncReason=None)
        app.update(accessCheckPending=None, resyncRequired=False, closedForResync=False)
        return True


class Rows:
    def __init__(self, *rows: tuple[str, str, str, str | None]) -> None:
        self.rows = rows  # (source, entity, state, restore id)

    async def page(self, org_id, connector_id, entity, after, limit) -> Page:
        found = [
            type("Row", (), {"state": state, "restore_id": restore_id, "external_id": f"{kind}-{n}"})
            for n, (source, kind, state, restore_id) in enumerate(self.rows) if (source, kind) == (connector_id, entity)
        ]
        return Page(tuple(found), None)


async def _open(graph: Graph, processor: Processor, org: str, source: str, rows: Rows, *, bound: str = "") -> None:
    with for_org(bound or org, job="test"):
        await restore.open_source(graph, processor, org, source, rows=rows)


def _app(key: str, org: str = "o1", **fields) -> dict:
    return {"_key": key, "orgId": org, "type": TYPE, "status": "IDLE", "ingestCredentials": ["ingest-1"],
            "orgGrantsAllowed": True, **fields}


async def _mark(graph: Graph) -> Processor:
    processor = Processor(graph)
    assert await restore.mark_restored(graph, AsyncMock(return_value=processor)) == []
    return processor


async def test_every_custom_source_of_every_org_is_closed_and_loses_its_credentials() -> None:
    other = {"_key": "web", "orgId": "o1", "type": "WEB"}
    graph = Graph(_app("a"), _app("b", "o2"), dict(other), _app("going", status="DELETING"))

    await _mark(graph)

    for key in ("a", "b"):
        app = graph.apps[key]
        assert (app["accessLimit"], app.get("accessCheckPending")) == ("NONE", None), "closed, and pushes get in"
        assert app["resyncRequired"] and app["restoreId"]
        assert (app["ingestCredentials"], app["orgGrantsAllowed"]) == ([], False)
    assert graph.apps["a"]["restoreId"] != graph.apps["b"]["restoreId"]
    assert graph.apps["web"] == other
    assert "resyncRequired" not in graph.apps["going"]


@pytest.mark.parametrize("state", ["live", "undefined"])
async def test_a_source_with_an_entry_not_sent_again_stays_closed(state: str) -> None:
    graph = Graph(_app("a"))
    processor = await _mark(graph)
    rows = Rows(("a", "item", "live", graph.apps["a"]["restoreId"]), ("a", "group", state, "an older restore"))

    with pytest.raises(restore.NotOpened):
        await _open(graph, processor, "o1", "a", rows)

    assert (graph.apps["a"]["accessLimit"], graph.apps["a"]["resyncRequired"]) == ("NONE", True)


@pytest.mark.parametrize(("missing", "more"), [(1, False), (2, False), (10, False), (23, True)])
async def test_open_names_how_many_entries_are_missing_and_the_first_ten(missing: int, more: bool) -> None:
    graph = Graph(_app("a"))
    processor = await _mark(graph)
    sent = ("a", "item", "live", graph.apps["a"]["restoreId"])
    rows = Rows(sent, *[("a", "item" if n % 2 else "container", "live", None) for n in range(missing)])

    with pytest.raises(restore.NotOpened) as refused:
        await _open(graph, processor, "o1", "a", rows)

    said = str(refused.value)
    assert said.startswith("1 entry has not" if missing == 1 else f"{missing} entries have not been sent again")
    assert len(re.findall(r"(?:item|container) '", said)) == min(missing, 10)
    assert "item 'item-0'" not in said, "what was sent again is not named"
    assert ("and more" in said) is more


async def test_a_source_sent_again_in_full_opens() -> None:
    graph = Graph(_app("a"))
    processor = await _mark(graph)
    rows = Rows(("a", "item", "live", graph.apps["a"]["restoreId"]), ("a", "item", "deleted", None))

    await _open(graph, processor, "o1", "a", rows)

    app = graph.apps["a"]
    assert (app["accessLimit"], app["accessCheckPending"], app["resyncRequired"]) == (None, None, False)


async def test_a_source_whose_earlier_texts_cannot_be_hidden_stays_closed() -> None:
    graph = Graph(_app("a"))
    processor = await _mark(graph)
    processor.data_store_provider.execute_in_transaction.side_effect = ConnectionError("down")

    with pytest.raises(ConnectionError):
        await _open(graph, processor, "o1", "a", Rows(("a", "item", "live", graph.apps["a"]["restoreId"])))

    assert (graph.apps["a"]["accessLimit"], graph.apps["a"]["resyncRequired"]) == ("NONE", True)


async def test_a_source_closed_for_good_stays_closed() -> None:
    graph = Graph(_app("a", accessLimit="NONE"))
    processor = await _mark(graph)
    await _mark(graph)

    await _open(graph, processor, "o1", "a", Rows())

    assert graph.apps["a"]["accessLimit"] == "NONE"


async def test_a_source_the_start_up_check_had_closed_is_closed_for_the_restore() -> None:
    graph = Graph(_app("a", accessLimit="NONE", accessCheckPending=True, closedForResync=True, resyncRequired=True))

    await _mark(graph)

    assert graph.apps["a"]["accessCheckPending"] is None
    assert graph.apps["a"]["closedForResync"] is True


@pytest.mark.parametrize(("org", "source"), [("o2", "a"), ("o1", "unmarked"), ("o1", "none")])
async def test_only_the_org_of_a_marked_source_can_open_it(org: str, source: str) -> None:
    graph = Graph(_app("a"), _app("unmarked", resyncRequired=False))
    processor = Processor(graph)
    graph.apps["a"].update(resyncRequired=True, restoreId="r", accessLimit="NONE", closedForResync=True)

    with pytest.raises(restore.NotOpened):
        await _open(graph, processor, org, source, Rows())

    assert graph.apps["a"]["accessLimit"] == "NONE"



@pytest.mark.parametrize("bound", ["o2", None])
async def test_a_source_is_opened_only_with_its_org_bound(bound: str | None) -> None:
    graph = Graph(_app("a", resyncRequired=True, restoreId="r", accessLimit="NONE", closedForResync=True))

    with pytest.raises(restore.NotOpened):
        if bound:
            await _open(graph, Processor(graph), "o1", "a", Rows(), bound=bound)
        else:
            await restore.open_source(graph, Processor(graph), "o1", "a", rows=Rows())

    assert graph.apps["a"]["accessLimit"] == "NONE"


@pytest.mark.parametrize("left", [None, True], ids=["marked", "start_up_check_was_pending"])
async def test_the_start_up_check_does_not_reopen_a_restored_source(left: bool | None) -> None:
    from app.connectors.sources.custom_source.connector import settle_sources

    graph = Graph(_app("a", accessLimit="NONE", accessCheckPending=left, resyncRequired=True, closedForResync=True))
    processor = AsyncMock()

    assert await settle_sources(processor, graph, "o1", [dict(graph.apps["a"])]) == []

    assert not processor.method_calls
    assert graph.apps["a"]["accessLimit"] == "NONE"


def test_every_field_that_says_why_a_source_is_closed_is_in_the_apps_rule() -> None:
    """ArangoDB, the only one of the three stores with such a rule, would refuse the write that closes it."""
    fields = {*RESYNC_FIELDS, "restoreId", "accessCheckPending"}

    assert fields <= set(app_schema["rule"]["properties"])


async def test_the_command_names_what_it_could_not_close_ends_with_1_and_finishes_when_run_again(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture,
) -> None:
    graph = Graph(_app("a"), _app("b"), _app("c"))
    graph.disconnect = AsyncMock()
    down = {"b"}

    class Refusing(Processor):
        async def close_for_resync(self, connector_id: str, marks: dict) -> bool:
            if connector_id in down:
                raise ConnectionError("the store did not answer")
            return await super().close_for_resync(connector_id, marks)

        async def set_access_limit(self, connector_id: str, limit: object) -> None:
            raise ConnectionError("the store did not answer")

    note = AsyncMock(return_value=True)
    container = SimpleNamespace(graph_provider=AsyncMock(return_value=graph), config_service=lambda: SimpleNamespace(set_config=note))
    monkeypatch.setattr("app.edition_containers.ConnectorAppContainer.init", lambda _name: container)
    monkeypatch.setattr(restore.edition_services, "scope_org_resources", AsyncMock(return_value=(None, None)))
    monkeypatch.setattr(restore.edition_services, "get_data_entities_processor_cls", lambda: lambda *_: Refusing(graph))

    assert await restore._main(["mark"]) == 1

    assert "o1/b" in capsys.readouterr().err
    assert [graph.apps[k].get("accessLimit") for k in "abc"] == ["NONE", None, "NONE"]

    down.clear()
    assert await restore._main(["mark"]) == 0

    assert [graph.apps[k].get("accessLimit") for k in "abc"] == ["NONE", "NONE", "NONE"]
    # The user service finds a new note after each run, also after one that ended with an error.
    assert {c.args[0] for c in note.await_args_list} == {restore.RESTORED_NOTE} and all(c.kwargs["raise_on_error"] for c in note.await_args_list)
    assert len({c.args[1]["id"] for c in note.await_args_list}) == 2
    capsys.readouterr()

    note.return_value = False
    with pytest.raises(RuntimeError, match="do not start the services"):
        await restore._main(["mark"])

    before = {k: dict(a) for k, a in graph.apps.items()}
    assert await restore._main(["sources"]) == 0
    assert capsys.readouterr().out.split() == ["o1/a", "o1/b", "o1/c"] and graph.apps == before


async def test_the_command_lets_the_edition_prepare_before_it_opens(monkeypatch: pytest.MonkeyPatch) -> None:
    """The command is a process of its own: nothing the service does at its start has happened there."""
    done: list[object] = []
    container = MagicMock(graph_provider=AsyncMock(return_value=AsyncMock()))
    monkeypatch.setattr("app.edition_containers.ConnectorAppContainer.init", lambda _name: container)
    monkeypatch.setattr(restore.edition_services, "scope_org_resources", AsyncMock(return_value=(None, MagicMock())))
    monkeypatch.setattr(restore, "open_source", AsyncMock(side_effect=lambda *_: done.append("opened")))
    for on_command, want in ((done.append, [container, "opened"]), (None, ["opened"])):
        done.clear()
        edition = CustomSourceEdition(capabilities=AsyncMock(), on_create=AsyncMock(), on_command=on_command)
        monkeypatch.setattr(restore.edition_services, "custom_source_edition", lambda e=edition: e)
        assert await restore._main(["open", "--org", "o1", "--source", "c1"]) == 0
        assert done == want


def test_only_the_start_up_check_and_this_command_close_or_reopen_a_whole_source() -> None:
    """Their writes are not compared with a later sync (``ALLOWED`` in test_reindex_guarded_writes): right only while no
    re-index reaches them."""
    names = re.compile(r"\b(?:close_until_checked|reopen_after_check|close_for_resync|reopen_after_resync)\b")
    app = Path(restore.__file__).parents[3]

    found = {p.relative_to(app).as_posix() for p in app.rglob("*.py") if names.search(p.read_text(encoding="utf-8-sig"))}

    assert found == {
        "connectors/core/base/data_processor/data_source_entities_processor.py",  # where they are
        "connectors/sources/custom_source/connector.py",
        "connectors/sources/custom_source/restore.py",
    }
