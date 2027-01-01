"""The copy's row shape, fold, command line and bulk bookkeeping, without a store."""
from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from app.exceptions.graph_db_exceptions import TaxonomyNodeGoneError
from app.migrations.graph_to_pg import __main__ as cli
from app.migrations.graph_to_pg import model
from app.migrations.graph_to_pg import stage as stage_mod
from app.migrations.graph_to_pg.__main__ import Usage, main, parse, read_accept
from app.migrations.graph_to_pg.checkpoints import (
    MAX_PROGRESS,
    CheckpointStore,
    PooledConnection,
)
from app.migrations.graph_to_pg.model import (
    EDGE,
    NODE,
    Fold,
    access_digest,
    bucket,
    canonical,
    collapsed,
    digest,
    edge_row,
    entry,
    node_row,
)
from app.migrations.graph_to_pg.oracle import _classify, verify
from app.migrations.graph_to_pg.pg import PgGraphWriter, refusal
from app.migrations.graph_to_pg.ports import Page, Problem, Stream, UnknownShape
from app.migrations.graph_to_pg.stage import (
    KEYS_SHOWN,
    PAGE,
    REASONS_SHOWN,
    REFUSED_KEPT,
    GraphStage,
    Stores,
)
from app.services.artifact_registry.lineage import (
    every_source,
    parse_provenance,
    stored_provenance,
)
from app.services.artifact_registry.models import ArtifactProvenance
from app.services.graph_db.postgres.graph_import import _bad_text

if TYPE_CHECKING:
    from pathlib import Path


def test_a_node_is_kept_as_the_provider_stores_it() -> None:
    r = node_row("records", {"_key": "r1", "_id": "records/r1", "_rev": "_x", "recordName": "Q3", "gone": None, "nested": {"a": None}})
    assert (r.kind, r.coll, r.key) == (NODE, "records", ("r1",))
    assert r.doc == {"id": "r1", "recordName": "Q3", "nested": {"a": None}}      # top-level nulls go, as every writer drops them


def test_what_a_report_was_made_from_arrives_whole() -> None:
    """Who may read it, and which deletion takes it, is decided by these ids alone."""
    ids = [f"rec-{n}" for n in range(20_000)]
    made = ArtifactProvenance(version=1, run_id="", task_id="dashboard-report", named_record_ids=ids, made_for_another=True)
    doc = {"_key": "a1", "orgId": "o", "name": "Report", "artifactType": "DASHBOARD_SNAPSHOT", "provenance": stored_provenance([made])}
    (entry,) = parse_provenance("a1", node_row("artifacts", doc).doc["provenance"])
    assert every_source(entry) == set(ids)
    assert entry.source_record_ids is None and entry.made_for_another


@pytest.mark.parametrize("key", [None, "", 7])
def test_a_node_without_a_string_key_is_refused(key: object) -> None:
    with pytest.raises(ValueError, match="string key"):
        node_row("records", {"_key": key, "recordName": "Q3"})


@pytest.mark.parametrize(("field", "opened", "closed"), [
    ("accessRule", "OPEN", "RESTRICTED"), ("accessOnly", False, True), ("isDeletedAtSource", False, True), ("isInternal", False, True), ("hideWeburl", False, True)])
def test_a_record_group_field_left_on_an_app_goes_only_while_it_closes_nothing(field: str, opened: object, closed: object) -> None:
    app = {"_key": "kb", "name": "n", "type": "KB", "appGroup": "g", "scope": "personal", "isActive": True, "createdAtTimestamp": 1}
    for value in (opened, None):
        row = node_row("apps", {**app, field: value})
        assert field not in row.doc and refusal(row) is None
    reason = refusal(node_row("apps", {**app, field: closed}))
    assert reason is not None and f"'{field}'" in reason and "RESTRICTED" not in reason
    assert node_row("recordGroups", {"_key": "g", field: opened}).doc == {"id": "g", field: opened}      # only an app loses it


@pytest.mark.parametrize("value", [float("nan"), "a\x00b", "\ud800"])
def test_a_value_postgresql_cannot_store_is_a_refusal_too(value: object) -> None:
    assert "cannot store" in (refusal(node_row("groups", {"_key": "g", "v": value})) or "")


@pytest.mark.parametrize("bad", [{"v": float("nan")}, {"v": "a\x00b"}, {"v": "\ud800"}, {"relationshipType": "\ud800"}, {"_to": "records/\ud800"}])
async def test_an_edge_postgresql_cannot_store_is_refused_alone(bad: dict) -> None:
    good = {"_from": "records/a", "_to": "records/b", "relationshipType": "PARENT_CHILD"}
    provider = SimpleNamespace(batch_create_edges=AsyncMock())
    odd = edge_row("nodeRelations", {**good, **bad})
    [(ident, why)] = await PgGraphWriter(provider, "o1").write([edge_row("nodeRelations", good), odd])
    assert ident == odd.ident and "cannot store" in why and isinstance(bucket(odd), int)
    [(edges, _)] = [c.args for c in provider.batch_create_edges.await_args_list]
    assert [e["to_id"] for e in edges] == ["b"]      # the rest of the page is written


async def test_a_link_to_a_category_the_source_lost_is_refused_alone() -> None:
    """The provider refuses the whole batch for one such link; the rest of the page must still be written."""
    kept: list[str] = []
    writes = []

    async def create(edges: list[dict], _coll: str) -> None:
        writes.append(len(edges))
        if gone := {(e["to_collection"], e["to_id"]) for e in edges if e["to_id"] == "gone"}:
            raise TaxonomyNodeGoneError("1 of the taxonomy nodes to link are gone", frozenset(gone))
        kept.extend(e["from_id"] for e in edges)

    rows = [edge_row("belongsToTopic", {"_from": f"records/r{i}", "_to": f"topics/{'gone' if i == 3 else 't'}", "createdAtTimestamp": 1}) for i in range(7)]
    [(ident, why)] = await PgGraphWriter(SimpleNamespace(batch_create_edges=create), "o1").write(rows)
    assert ident == rows[3].ident and "not in PostgreSQL" in why
    assert kept == ["r0", "r1", "r2", "r4", "r5", "r6"]
    assert writes == [7, 6]      # one more write for the page, not one for each link


@pytest.mark.parametrize(("kind", "coll", "accepted"), [
    (EDGE, "mentionsEntity", True), (EDGE, "isOfType", True), (NODE, "records", True), (NODE, "topics", True),
    *((EDGE, c, False) for c in ("authenticatedAs", "belongsTo", "inheritPermissions", "nodeRelations", "permission")),
    *((NODE, c, False) for c in ("groups", "recordGroups", "roles", "sourceAccounts", "teams"))])
@pytest.mark.parametrize("key", ["b", "\ud800"])
async def test_a_refused_row_counts_and_one_the_access_check_reads_is_never_accepted(
        kind: str, coll: str, accepted: bool, key: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    stage, jobs = _stage(1, 1, monkeypatch)
    row = edge_row(coll, {"_from": "records/a", "_to": f"records/{key}", "v": "\x00"}) if kind == EDGE else node_row(coll, {"_key": key, "v": "\x00"})
    stream = Stream(kind, coll)
    jobs._written.add(stream.name)
    monkeypatch.setattr(stage.s.reader, "page", AsyncMock(return_value=Page([row], None)))
    monkeypatch.setattr(stage.s.reader, "streams", AsyncMock(return_value=[stream]))
    monkeypatch.setattr(stage.s.reader, "count", AsyncMock(return_value=1))
    monkeypatch.setattr(stage_mod.PgGraphWriter, "write", AsyncMock(return_value=[(row.ident, "no")]))
    code, report = await stage.bulk()
    assert (code, report["ok"], report["refused"], report["unaccepted"]) == (3, False, 1, 1)
    assert ("instead" in report["refused_rows"][0]) is not accepted
    (tmp_path / "a.json").write_text(json.dumps(report["refused_rows"]))
    accept = read_accept(str(tmp_path / "a.json"))
    code, report = await stage.bulk(accept=accept)
    assert (code, report["unaccepted"]) == ((0, 0) if accepted else (3, 1))
    pg = SimpleNamespace(census=AsyncMock(return_value={}))
    assert not (await verify(stage.s.reader, pg))["ok"]
    report = await verify(stage.s.reader, pg, accept=accept)
    assert report["ok"] is accepted and report["unexplained"] == (0 if accepted else 1)
    assert [(d["diff"], d["accepted"], "instead" in d) for d in report["diffs"]] == [("missing", accepted, not accepted)]
    if kind == NODE:
        code, report, _ = await stage.preflight(accept, nodes=True)
        assert (code, [("cannot be accepted" in p["detail"], p["accepted"]) for p in report["problems"]]) == (0 if accepted else 3, [(not accepted, accepted)])


@pytest.mark.parametrize(("other", "acceptable"), [
    ({"type": "GROUP"}, False), ({"role": "WRITER"}, False), ({"someField": 1}, False), ({"updatedAtTimestamp": 5}, True)])
async def test_a_kept_grant_stands_for_a_lost_one_of_its_pair_only_when_it_gives_the_same_access(
        other: dict, acceptable: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    stage, jobs = _stage(1, 0, monkeypatch)
    grant = {"_from": "users/u", "_to": "records/r", "type": "USER", "role": "READER"}
    kept, lost = edge_row("permission", grant), edge_row("permission", {**grant, **other})
    assert kept.ident == lost.ident
    stream = Stream(EDGE, "permission")
    jobs._written.add(stream.name)
    monkeypatch.setattr(stage.s.reader, "page", AsyncMock(return_value=Page([kept, lost], None)))
    monkeypatch.setattr(stage.s.reader, "streams", AsyncMock(return_value=[stream]))
    monkeypatch.setattr(stage_mod.PgGraphWriter, "write", AsyncMock(return_value=[(lost.ident, "no")]))
    code, report = await stage.bulk()
    assert (code, report["unaccepted"]) == (3, 1)
    monkeypatch.setattr(stage_mod.PgGraphReader, "census", AsyncMock(return_value={(EDGE, "permission"): 1}))
    monkeypatch.setattr(stage_mod.PgGraphReader, "page", AsyncMock(return_value=([kept], None)))
    everything = frozenset(entry(kept.ident, d, digest(r)) for d in ("missing", "collapsed") for r in (kept, lost))
    code, report = await stage.verify(accept=everything)
    assert (code, report["refused_unaccepted"]) == (3, 1)      # bulk refused it: red while the copy runs, whatever the compare says
    jobs.progress = None      # as after ``reset --yes``: only the rows can tell now
    code, report = await stage.verify(accept=everything)
    assert (code, [(d["diff"], d["accepted"], "instead" in d) for d in report["diffs"]]) == (
        (0, [("collapsed", True, False)]) if acceptable else (3, [("missing", False, True)]))


def test_an_edge_takes_the_key_the_postgres_writer_gives_it() -> None:
    grant = edge_row("permission", {"_key": "k", "_from": "users/u1", "_to": "records/r1", "type": "USER", "role": "READER"})
    assert (grant.kind, grant.coll, grant.key) == (EDGE, "permission", ("users", "u1", "records", "r1", "USER"))
    assert grant.doc == {"type": "USER", "role": "READER"}
    link = edge_row("recordLinks", {"_from": "records/a", "_to": "records/b", "relationshipType": "LINKED_TO"})
    assert (link.coll, link.key[-1]) == ("nodeRelations", "LINKED_TO")         # a link is a nodeRelations row keyed by its type
    child = edge_row("nodeRelations", {"_from": "records/a", "_to": "records/b", "relationshipType": "PARENT_CHILD"})
    assert child.key[-1] == ""


def test_a_link_reference_takes_the_key_the_link_writer_gives_it_and_an_unknown_kind_none() -> None:
    def key(**doc: object) -> str:
        return edge_row("linkRefs", {"_from": "records/r1", "_to": "linkKeys/k1", **doc}).key[4]
    assert key(kind="LIVES_AT", dependent=False) == key(kind="LIVED_AT", dependent=False) == "at"
    assert key(kind="REFERS_TO", relation="LINKED_TO", matchedBy="url", part="p1") == "REFERS_TO\x1fLINKED_TO\x1fp1"
    for doc in ({}, {"kind": "SOMETHING_NEW"}, {"kind": "REFERS_TO", "part": "p1"}, {"kind": "REFERS_TO", "relation": "LINKED_TO"}):
        with pytest.raises(ValueError, match="linkRefs edge of kind"):
            key(**doc)


def test_the_fold_is_order_free_and_sees_any_change() -> None:
    rows = [node_row("apps", {"_key": f"a{i}", "name": f"n{i}", "isActive": True}) for i in range(5)]
    a, b = Fold(), Fold()
    for r in rows:
        a.add(digest(r))
    for r in reversed(rows):
        b.add(digest(r))
    assert a == b
    assert digest(node_row("apps", {"_key": "a1", "x": 1, "y": 2})) == digest(node_row("apps", {"y": 2, "_key": "a1", "x": 1}))
    c = Fold()
    for r in [*rows[:4], node_row("apps", {"_key": "a4", "name": "n4", "isActive": False})]:
        c.add(digest(r))
    assert c != a
    edge = {"_from": "users/u1", "_to": "records/r1", "type": "USER"}
    assert digest(edge_row("permission", edge)) != digest(edge_row("permission", {**edge, "_to": "records/r2"}))


@pytest.mark.parametrize("argv", [
    [], ["copy"], ["bulk"], ["bulk", "--offline", "--online"], ["bulk", "--offline", "--offline"], ["bulk", "--offline", "--workers"],
    ["bulk", "--offline", "--workers", "0"], ["bulk", "--offline", "--force"], ["verify", "--sample", "x"], ["reset"], ["status", "--yes"],
    ["preflight", "--accept", "--sample"], ["reset", "--yes", "--wipe-target", "--confirm", "o"], ["reset", "--wipe-target"],
    ["reset", "--yes", "--confirm", "o"], ["verify", "--seed", "3"], ["fill-source", "--yes"],
])
def test_a_bad_command_line_is_a_usage_error(argv: list[str]) -> None:
    with pytest.raises(Usage):
        parse(argv)


def test_the_flags_of_each_command_are_read() -> None:
    assert parse(["bulk", "--offline", "--workers", "2", "--stop-after-batches", "3"]) == ("bulk", {"--offline": True, "--workers": 2, "--stop-after-batches": 3})
    assert parse(["verify", "--sample", "5", "--accept", "a.json"]) == ("verify", {"--sample": 5, "--accept": "a.json"})
    assert parse(["reset", "--yes"]) == ("reset", {"--yes": True})
    assert parse(["reset", "--wipe-target", "--confirm", "o1"]) == ("reset", {"--wipe-target": True, "--confirm": "o1"})
    assert parse(["verify", "--sample", "2", "--seed", "0"]) == ("verify", {"--sample": 2, "--seed": 0})


async def test_a_failure_inside_the_parallel_streams_is_reported_by_its_own_name(capsys) -> None:
    async def build(_logger: object) -> None:
        raise ExceptionGroup("streams", [ExceptionGroup("pages", [UnknownShape("a row of no known shape")])])
    assert await main(["status"], build) == 1
    assert json.loads(capsys.readouterr().out) == {"ok": False, "error": "UnknownShape", "detail": "a row of no known shape"}


async def test_a_usage_error_exits_2_before_any_store_is_opened(tmp_path) -> None:
    async def build(_logger: object) -> None:
        raise AssertionError("no store is opened for a usage error")
    assert await main(["bulk", "--online"], build) == 2
    bad = tmp_path / "accept.json"
    for text in ('{"not": "a list"}', json.dumps([json.dumps(["node", "apps", "a1"])]), '[{"row": "r", "diff": "missing"}]'):
        bad.write_text(text)       # a bare row name, or an entry without its digest, accepts nothing: it is refused
        assert await main(["verify", "--accept", str(bad)], build) == 2
    good = tmp_path / "ok.json"
    good.write_text(json.dumps([{"row": "r", "diff": "missing", "digest": "00", "refused_because": "as bulk prints it"}]))
    assert read_accept(str(good)) == frozenset({("r", "missing", "00")})


@pytest.mark.parametrize(("a", "b"), [(1, 1.0), (0, -0.0), (10**20, 1e20), (15 * 10**299, 1.5e300), ([1, {"x": 2}], [1.0, {"x": 2.0}])])
def test_a_number_is_one_number_however_it_was_written(a: object, b: object) -> None:
    """jsonb's numeric holds 1 and 1.0 as one value and 1e20 as 10**20, so the PostgreSQL side reads back what the source wrote either way."""
    assert canonical(b) == a and type(canonical(b)) is type(a)
    assert digest(node_row("apps", {"_key": "a", "v": a})) == digest(node_row("apps", {"_key": "a", "v": b}))
    assert digest(node_row("apps", {"_key": "a", "v": 0.5})) != digest(node_row("apps", {"_key": "a", "v": 1}))
    assert canonical(True) is True


class _Jobs:
    """The checkpoint store in memory, checking each save the way platform.job_checkpoint would (size), and that its pages were written."""

    def __init__(self, written: set[str]) -> None:
        self.progress: dict | None = None
        self.job, self.saves, self._written = 1, 0, written

    async def lock(self) -> None:
        pass

    async def running(self) -> dict | None:
        return None if self.progress is None else json.loads(json.dumps(self.progress))

    async def start(self, progress: dict) -> None:
        await self.save(progress)

    async def save(self, progress: dict) -> None:
        assert len(json.dumps(progress, sort_keys=True)) <= MAX_PROGRESS
        assert {n for n, st in progress["streams"].items() if st["rows"]} <= self._written      # saved only after the write returned
        self.progress, self.saves = json.loads(json.dumps(progress)), self.saves + 1

    async def analyze(self) -> None:
        pass


class _Reader:
    name = "fake"

    def __init__(self, streams: int) -> None:
        self.n = streams
        self.hidden = 0          # rows the source holds that paging does not return

    async def streams(self) -> list[Stream]:
        return [Stream(NODE, f"collection_with_a_long_name_{i:02}") for i in range(self.n)]

    async def page(self, stream: Stream, after: str | None, limit: int) -> Page:
        return Page([node_row(stream.coll, {"_key": f"{stream.coll}-{'k' * 40}-{j}"}) for j in range(2)], None)

    async def organizations(self) -> list[str]:
        return ["o1"]

    async def preflight(self, org: str) -> list:
        return []

    async def read_only(self) -> bool:
        return True

    async def uptime(self) -> float:
        return 1000.0

    async def count(self, stream: Stream) -> int:
        return 2 + self.hidden


def _stage(streams: int, refuse: int, monkeypatch: pytest.MonkeyPatch) -> tuple[GraphStage, _Jobs]:
    written: set[str] = set()
    refused = [0]

    async def write(_self: object, rows: list) -> list:
        written.add(f"{NODE}:{rows[0].coll}")
        out = [(r.ident, "refused") for i, r in enumerate(rows) if refused[0] + i < refuse]
        refused[0] += len(out)
        return out

    async def census(_self: object) -> dict:
        return {}
    monkeypatch.setattr(stage_mod.PgGraphWriter, "write", write)
    monkeypatch.setattr(stage_mod.PgGraphReader, "census", census)
    source = SimpleNamespace(code_path_scope_pending=AsyncMock(return_value=False), get_nodes_by_filters=AsyncMock(return_value=[]))
    target = SimpleNamespace(get_all_orgs=AsyncMock(return_value=[{"_key": "o1"}]))
    db = SimpleNamespace(run=AsyncMock(return_value=[{"live": "o1"}]))
    jobs = _Jobs(written)
    return GraphStage(Stores(_Reader(streams), source, target, db, jobs)), jobs


async def test_the_progress_stays_in_its_budget_and_is_saved_after_each_write(monkeypatch: pytest.MonkeyPatch) -> None:
    stage, jobs = _stage(60, 120, monkeypatch)
    code, report = await stage.bulk(workers=4)
    assert (code, report["refused"], report["unaccepted"], len(report["refused_rows"])) == (3, 120, 120, REFUSED_KEPT)
    assert jobs.saves >= 60 and all(st["done"] for st in jobs.progress["streams"].values())


async def test_every_node_is_written_before_the_first_edge(monkeypatch: pytest.MonkeyPatch) -> None:
    """A link to a category, topic or language is refused while that node is not there, whatever order the source names its collections in."""
    stage, _ = _stage(0, 0, monkeypatch)
    order: list[str] = []

    async def write(_self: object, rows: list) -> list:
        order.append(rows[0].kind)
        return []

    async def page(stream: Stream, after: str | None, limit: int) -> Page:
        if stream.kind == NODE:      # two pages, and a turn for the other streams: an edge must wait for the last node, not the first
            await asyncio.sleep(0)
            return Page([node_row(stream.coll, {"_key": after or "a"})], None if after else "b")
        return Page([edge_row(stream.coll, {"_from": "records/r", "_to": "topics/k"})], None)
    monkeypatch.setattr(stage_mod.PgGraphWriter, "write", write)
    monkeypatch.setattr(stage.s.reader, "streams", AsyncMock(return_value=[
        Stream(EDGE, "belongsToTopic"), Stream(NODE, "records"), Stream(EDGE, "belongsToLanguage"), Stream(NODE, "topics")]))
    monkeypatch.setattr(stage.s.reader, "page", page)
    monkeypatch.setattr(stage.s.jobs, "save", AsyncMock())
    await stage.bulk(workers=4)
    assert order == [NODE] * 4 + [EDGE] * 2


async def test_a_job_whose_refusals_have_no_reason_yet_goes_on(monkeypatch: pytest.MonkeyPatch) -> None:
    stage, jobs = _stage(3, 2, monkeypatch)
    await stage.bulk()
    jobs.progress["refused"] = [e[:2] for e in jobs.progress["refused"]]      # as an earlier build kept them
    code, report = await stage.bulk()
    assert (code, report["unaccepted"], [e["refused_because"] for e in report["refused_rows"]]) == (3, 2, [None, None])


def test_the_digest_of_a_row_with_text_utf8_cannot_carry_and_of_an_ordinary_one() -> None:
    good = {"_key": "a", "name": "é \"q\"", "n": 1.0}
    assert f"{digest(node_row('apps', good)):064x}" == "48a836f1703ce3cb6b868300f6ef87d3377ff364effce4351b87d49b53795511"      # accept files and saved jobs hold it
    odd = [digest(node_row("apps", {**good, "name": name})) for name in ("\ud800", "\ud801", "\\ud800")]
    assert len({*odd, digest(node_row("apps", good))}) == 4


async def test_a_node_with_text_utf8_cannot_carry_is_named_by_preflight_and_by_bulk(monkeypatch: pytest.MonkeyPatch) -> None:
    stage, _ = _stage(1, 1, monkeypatch)
    row = node_row("apps", {"_key": "a", "name": "\ud800"})
    monkeypatch.setattr(stage.s.reader, "page", AsyncMock(return_value=Page([row], None)))
    monkeypatch.setattr(stage.s.reader, "streams", AsyncMock(return_value=[Stream(NODE, "apps")]))
    code, report, _ = await stage.preflight(nodes=True)
    [named] = report["problems"][0]["keys"]
    assert code == 3 and named["row"] == row.ident
    code, report = await stage.bulk()
    assert code == 3 and {k: report["refused_rows"][0][k] for k in named} == named      # one accept entry covers both


@pytest.mark.parametrize(("char", "shown"), [("é", "é"), ("😀", "😀"), ('"', '"'), ("\x01", "\x01"), ("\x00", "\\0"), ("\ud800", "\\ud800")])
async def test_reasons_that_grow_when_escaped_still_fit_the_saved_progress(char: str, shown: str, monkeypatch: pytest.MonkeyPatch) -> None:
    stage, jobs = _stage(60, 0, monkeypatch)

    async def write(_self: object, rows: list) -> list:
        jobs._written.add(f"{NODE}:{rows[0].coll}")
        return [(r.ident, char * 400) for r in rows]
    monkeypatch.setattr(stage_mod.PgGraphWriter, "write", write)
    code, report = await stage.bulk()      # the fake store refuses a progress over the limit, as the real one does
    rows = report["refused_rows"]
    assert not _bad_text(jobs.progress)      # the job state is jsonb
    assert (code, len(rows)) == (3, REFUSED_KEPT) and all(r["row"] and len(r["digest"]) == 64 for r in rows)
    assert all(r["refused_because"].startswith(shown) for r in rows)


async def test_an_unknown_shape_is_a_problem_no_accept_list_covers(monkeypatch: pytest.MonkeyPatch) -> None:
    stage, _ = _stage(2, 0, monkeypatch)
    held = entry("r", "collapsed", 1)
    monkeypatch.setattr(stage.s.reader, "preflight", AsyncMock(return_value=[Problem("collapsed", "two rows become one", (held,))]))
    monkeypatch.setattr(stage.s.reader, "page", AsyncMock(side_effect=[UnknownShape("a node in 2 collections"), Page([], None)]))
    code, report, _ = await stage.preflight(frozenset({held}), nodes=True)
    assert code == 3 and [(p["code"], p["accepted"]) for p in report["problems"]] == [("collapsed", True), ("unknown_shape", False)]
    assert stage.s.reader.page.await_count == 2      # the other collections are still checked


async def test_a_later_accept_list_judges_the_refusals_again(monkeypatch: pytest.MonkeyPatch) -> None:
    stage, _ = _stage(3, 2, monkeypatch)
    code, report = await stage.bulk()
    assert (code, report["unaccepted"]) == (3, 2)
    assert {e["refused_because"] for e in report["refused_rows"]} == {"refused"}
    accept = frozenset((e["row"], e["diff"], e["digest"]) for e in report["refused_rows"])
    code, report = await stage.bulk(accept=accept)      # every stream is done: nothing is read again, the refusals are judged again
    assert (code, report["unaccepted"], report["refused"]) == (0, 0, 2)
    code, report = await stage.bulk(accept=frozenset((r, "changed", d) for r, _, d in accept))      # another difference than reviewed
    assert (code, report["unaccepted"]) == (3, 2)


async def test_preflight_names_the_nodes_a_schema_refuses_by_reason_and_reads_each_page_once(monkeypatch: pytest.MonkeyPatch) -> None:
    stage, _ = _stage(1, 0, monkeypatch)
    asked = []
    pages = {None: [{"createdAtTimestamp": "sk-live-1"}] * 30, "30": [{"odd": 1}], "31": [{f"odd{n}": 1} for n in range(REASONS_SHOWN)]}
    good = {"name": "n", "type": "t", "appGroup": "g", "scope": "team", "isActive": True, "createdAtTimestamp": 1}

    async def page(_stream: Stream, after: str | None, limit: int) -> Page:
        asked.append((after, limit))
        start = int(after or 0)
        rows = [node_row("apps", {"_key": f"a{start + i}", **good, **bad}) for i, bad in enumerate(pages[after])]
        return Page([*rows, node_row("apps", {"_key": f"ok{start}", **good})], {None: "30", "30": "31"}.get(after))
    monkeypatch.setattr(stage.s.reader, "page", page)
    code, report, _ = await stage.preflight(nodes=True)
    assert code == 3 and asked == [(None, PAGE[NODE]), ("30", PAGE[NODE]), ("31", PAGE[NODE])]
    first, second, *rest = report["problems"]
    assert first["detail"].startswith("30 nodes: ") and all(x in first["detail"] for x in ("'apps'", "createdAtTimestamp"))
    assert len(first["keys"]) == KEYS_SHOWN and "'odd'" in second["detail"] and "sk-live" not in json.dumps(report)
    assert len(rest) == REASONS_SHOWN - 1 and rest[-1]["detail"] == "2 nodes: other reasons"
    accept = frozenset((k["row"], k["diff"], k["digest"]) for p in report["problems"] for k in p["keys"])
    accepted = [p["accepted"] for p in (await stage.preflight(accept, nodes=True))[1]["problems"]]
    assert accepted == [False] + [True] * REASONS_SHOWN      # more rows than it names: never accepted
    assert (await stage.preflight())[0] == 0 and len(asked) == 6      # as bulk calls it: no node is read


def test_two_grants_on_one_pair_are_one_row_and_a_preflight_problem_verify_names_alike() -> None:
    a = edge_row("permission", {"_from": "users/u1", "_to": "records/r1", "type": "USER", "role": "READER"})
    b = edge_row("permission", {"_from": "users/u1", "_to": "records/r1", "type": "GROUP", "role": "WRITER"})
    assert (a.ident, bucket(a)) == (b.ident, bucket(b)) and a.key != b.key      # PostgreSQL keeps one grant per pair
    [problem] = collapsed([a, b, a])
    assert sorted(problem.keys) == sorted({entry(a.ident, "missing", digest(a)), entry(b.ident, "missing", digest(b))})      # another access
    later = edge_row("permission", {"_from": "users/u1", "_to": "records/r1", "type": "USER", "role": "READER", "updatedAtTimestamp": 5})
    [problem] = collapsed([a, later])
    assert sorted(problem.keys) == sorted({entry(a.ident, "collapsed", digest(a)), entry(a.ident, "collapsed", digest(later))})
    assert collapsed([a, a]) == []                                                # the same row twice loses nothing
    link = edge_row("recordLinks", {"_from": "records/a", "_to": "records/b", "relationshipType": "LINKED_TO", "x": 1})
    legacy = edge_row("nodeRelations", {"_from": "records/a", "_to": "records/b", "relationshipType": "LINKED_TO", "x": 2})
    assert [p.code for p in collapsed([link, legacy])] == ["collapsed"]


@pytest.mark.parametrize("cls", ["app.services.graph_db.arango.arango_http_provider.ArangoHTTPProvider",
                                 "app.services.graph_db.neo4j.neo4j_provider.Neo4jProvider"])
def test_every_source_provider_closes_with_disconnect(cls: str) -> None:
    module, name = cls.rsplit(".", 1)
    assert inspect.iscoroutinefunction(getattr(importlib.import_module(module), name).disconnect)


async def test_the_deployment_closes_the_source_through_its_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = SimpleNamespace(disconnect=AsyncMock())

    async def builder(_logger: object) -> tuple:
        return object(), provider
    monkeypatch.setitem(cli.SOURCES, "fake", builder)
    for var, value in {"DATA_STORE": "fake", "PG_CORE_URL": "postgresql://h/d", "PG_JOBS_URL": "postgresql://h/d", "PG_MIGRATE_URL": "postgresql://h/d"}.items():
        monkeypatch.setenv(var, value)
    monkeypatch.setattr("app.core.db.KernelDB.start", AsyncMock())
    stores = await cli.deployment(logging.getLogger("t"))
    assert stores.close == provider.disconnect and stores.source is provider
    monkeypatch.delenv("PG_JOBS_URL")
    with pytest.raises(Usage, match="PG_JOBS_URL"):          # the install's org is read with it: unset is an error, never a pass
        await cli.deployment(logging.getLogger("t"))


def test_a_row_is_judged_by_its_digests_in_any_order() -> None:
    assert _classify("r", [1, 2], [2, 1]) is None                       # two grants of a pair written in one call both stand: equal
    assert _classify("r", [3, 3], [3]) == ("collapsed_equal", [])
    assert _classify("r", [1, 1, 2], [1, 2], same_access=False) == ("collapsed_equal", [])       # a repeated grant is gone, no different one
    assert _classify("r", [1, 1, 2], [1], same_access=False) == ("missing", [entry("r", "missing", 2)])
    assert _classify("r", [1, 1, 2], [1, 2])[0] == "collapsed"
    assert _classify("r", [1, 2], [2])[0] == "collapsed"
    assert _classify("r", [1], [])[0] == "missing" and _classify("r", [], [1])[0] == "extra" and _classify("r", [1], [2])[0] == "changed"


async def test_verify_tells_a_repeated_grant_from_a_lost_one() -> None:
    grant = {"_from": "users/u", "_to": "records/r", "type": "USER", "role": "READER"}
    a, b = edge_row("permission", grant), edge_row("permission", {**grant, "role": "WRITER"})
    everything = frozenset(entry(a.ident, d, digest(r)) for d in ("missing", "collapsed") for r in (a, b))
    stream = Stream(EDGE, "permission")
    reader = SimpleNamespace(streams=AsyncMock(return_value=[stream]), page=AsyncMock(return_value=Page([a, a, b], None)), count=AsyncMock(return_value=3))
    for kept, ok, diff in (([a, b], True, "collapsed_equal"), ([a], False, "missing")):
        pg = SimpleNamespace(census=AsyncMock(return_value={(EDGE, "permission"): len(kept)}), page=AsyncMock(return_value=(kept, None)))
        report = await verify(reader, pg, accept=everything)
        assert (report["ok"], [(d["diff"], d["accepted"]) for d in report["diffs"]]) == (ok, [(diff, ok)])


def test_a_large_group_reads_the_access_of_each_row_once(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[object] = []
    monkeypatch.setattr(model, "access_digest", lambda r: seen.append(r) or access_digest(r))
    grant = {"_from": "users/u", "_to": "records/r", "type": "USER", "role": "READER"}
    [problem] = collapsed([edge_row("permission", {**grant, "n": n}) for n in range(500)])
    assert len(seen) == 500 and len(problem.keys) == 500 and {k[1] for k in problem.keys} == {"missing"}


def test_an_accepted_collapse_covers_only_postgres_keeping_the_sources_own_rows() -> None:
    preflight = {entry("r", "collapsed", 1), entry("r", "collapsed", 2)}       # what preflight printed for two grants of one pair
    diff, entries = _classify("r", [1, 2], [2])                                # PostgreSQL kept one of them: the reviewed loss
    assert diff == "collapsed" and set(entries) <= preflight
    for got, want_diff in (([9], "changed"), ([], "missing"), ([2, 9], "changed")):     # another grant, no grant, the kept one plus another
        diff, entries = _classify("r", [1, 2], got)
        assert diff == want_diff and not set(entries) <= preflight, got


async def test_bulk_reads_the_source_clock_with_the_read_only_probe_before_preflight(monkeypatch: pytest.MonkeyPatch) -> None:
    stage, _ = _stage(1, 0, monkeypatch)
    calls: list[str] = []
    reader = stage.s.reader
    for name in ("read_only", "uptime", "organizations"):
        orig = getattr(reader, name)

        async def spy(*a, _n=name, _o=orig):  # noqa: ANN202
            calls.append(_n)
            return await _o(*a)
        monkeypatch.setattr(reader, name, spy)
    await stage.bulk()
    assert calls[:3] == ["read_only", "uptime", "organizations"]


class _Con:
    def __init__(self, pids: list[int]) -> None:
        self.pids = pids

    async def fetchval(self, sql: str, *args: object) -> object:
        return self.pids.pop(0) if "pg_backend_pid" in sql else True


@pytest.mark.parametrize(("pids", "error"), [([7, 7], None), ([7, 8], PooledConnection)], ids=["direct", "pooled"])
async def test_the_lock_is_refused_through_a_pooler_whose_server_process_changes(pids: list[int], error: type | None) -> None:
    store = CheckpointStore("postgresql://x@127.0.0.1/db")
    store._con = _Con(pids)  # type: ignore[assignment]
    if error is None:
        await store.lock()
    else:
        with pytest.raises(error, match="direct address"):
            await store.lock()


class _Pg:
    """The PostgreSQL side holding exactly the rows paging read from the source."""

    def __init__(self, rows: list) -> None:
        self.rows = rows

    async def census(self) -> dict:
        return {(r.kind, r.coll): sum(1 for x in self.rows if (x.kind, x.coll) == (r.kind, r.coll)) for r in self.rows}

    async def page(self, kind: str, coll: str, after: object, limit: int) -> tuple[list, None]:
        return [r for r in self.rows if (r.kind, r.coll) == (kind, coll)], None


async def test_verify_fails_when_the_source_holds_rows_paging_did_not_read() -> None:
    reader = _Reader(1)
    [stream] = await reader.streams()
    pg = _Pg((await reader.page(stream, None, 10)).rows)
    report = await verify(reader, pg)
    assert report["ok"] and report["unread_rows"] == {}
    reader.hidden = 1                            # both sides agree on what paging read, and the source holds one row more
    report = await verify(reader, pg)
    assert not report["ok"] and report["diffs"] == [] and report["unread_rows"] == {stream.name: {"source": 3, "read": 2}}
