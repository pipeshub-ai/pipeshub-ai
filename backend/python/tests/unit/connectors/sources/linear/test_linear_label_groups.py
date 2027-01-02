"""Linear label groups as record attributes: what a sync registers and stores, and that a group whose values could not
be read or stored answers as unknown, never as absent."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from datetime import datetime
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import Connectors
from app.connectors.sources.linear import listing_checkpoint
from app.connectors.sources.linear.api_gateway import (
    LinearAuthError,
    LinearRateLimited,
)
from app.connectors.sources.linear.connector import LABEL_GROUPS_UNRETIRED
from app.models import entities
from app.modules.attributes import catalog_store as cs
from app.modules.attributes.catalog_store import GenerationalCatalogStore
from app.modules.attributes.claims import SOURCE_VERSION, VALUES_AS_OF
from app.modules.attributes.coverage import BUILDING, INDEXED, CoverageStore
from app.modules.attributes.definition import (
    AttributeDefinition,
    AttributeType,
    Cardinality,
    Visibility,
)
from app.modules.attributes.values_pass import chunk_is_current
from app.services.graph_db import attr_rev
from app.sources.client.graphql.response import GraphQLResponse
from tests.support.deferred_cancels import cancel_and_wait, deferred_cancels
from tests.support.in_memory_config import InMemoryConfigService
from tests.support.log_capture import failure_line
from tests.unit.connectors.sources.linear.test_linear_connector_behaviour import (
    CONNECTOR_ID,
    NOW,
    _issue,
    _make_connector,
    _ok,
    _page,
    _team_rg,
    _ticket,
    _use_datasource,
)

if TYPE_CHECKING:
    from collections.abc import Callable

UPDATED = 1_717_236_000_000  # _issue's updatedAt
LATER = UPDATED + 86_400_000
OLD = "2023-01-01T00:00:00.000Z"
SEVERITY, AREA = f"{CONNECTOR_ID}/labelgroup:g-sev", f"{CONNECTOR_ID}/labelgroup:g-area"
PROPERTY = "/issue:"


def _label(label_id: str, name: str, *, parent: str | None = None, team: str | None = None, group: bool = False,
           created: str = OLD, archived: str | None = None) -> dict[str, Any]:
    return {"id": label_id, "name": name, "isGroup": group, "createdAt": created, "archivedAt": archived,
            "parent": {"id": parent} if parent else None, "team": {"id": team} if team else None}


def _workspace() -> list[dict[str, Any]]:
    return [
        _label("g-sev", "Severity", group=True), _label("s1", "S1", parent="g-sev"), _label("s2", "S2", parent="g-sev"),
        _label("g-area", "Area", group=True), _label("web", "Web", parent="g-area"),
        _label("g-team", "Rollout", group=True, team="team-1"), _label("beta", "Beta", parent="g-team", team="team-1"),
        _label("g-mixed", "Risk", group=True), _label("high", "High", parent="g-mixed", team="team-1"),
        _label("plain", "Plain"),
    ]


class _Linear:
    def __init__(self, labels: list[dict[str, Any]], **issues: list[str]) -> None:
        self.labels, self.held = labels, issues
        self.label_reads = 0
        self.failing = False
        self.label_error: Exception | None = None
        self.changed_at: dict[str, int] = {}
        self.since: list[int | None] = []

    async def issues(self, filter: dict[str, Any] | None = None, **_: object) -> GraphQLResponse:  # noqa: A002
        wanted = ((filter or {}).get("id") or {}).get("in") or list(self.held)
        since = ((filter or {}).get("updatedAt") or {}).get("gt")
        after = int(datetime.fromisoformat(since.replace("Z", "+00:00")).timestamp() * 1000) if since else None
        self.since.append(after)
        if after is not None:
            wanted = [i for i in wanted if self.changed_at.get(i, UPDATED) > after]
        return _ok({"issues": _page([self._issue(i) for i in wanted])})

    async def issue(self, id: str) -> GraphQLResponse:  # noqa: A002
        return _ok({"issue": self._issue(id)})

    def _issue(self, issue_id: str) -> dict[str, Any]:
        ids = self.held[issue_id]
        return _issue(issue_id, issue_id.upper(), labelIds=ids,
                      labels={"nodes": [{"id": i, "name": i} for i in ids]})

    async def execute_operation(self, name: str, _: dict[str, Any]) -> GraphQLResponse:
        if name == "issueChildren":
            return _ok({"issues": _page([])})
        assert name == "issueLabels", name
        self.label_reads += 1
        if self.label_error is not None:
            raise self.label_error
        if self.failing:
            return GraphQLResponse(success=False, message="Forbidden", status_code=403)
        return _ok({"issueLabels": _page(self.labels)})


class _Store:
    """Each issue's node as the upsert and the claim writer leave it."""

    def __init__(self) -> None:
        self.nodes: dict[str, dict[str, Any]] = {}
        self.fail_claims = False
        # (issue id, the keys its chunk was written with, the type generation it was stamped with)
        self.stamps: list[tuple[str, frozenset[str], int]] = []

    async def on_new_records(self, records: list) -> None:
        for record, _ in records:
            node = self.nodes.setdefault(record.external_record_id, {"id": record.id, "values": {}, VALUES_AS_OF: {}})
            record.id = node["id"]
            node.update({k: v for k, v in record.to_arango_base_record().items() if k in (SOURCE_VERSION, "sourceAttributes")})

    async def write_claim_chunk(self, _connector: str, chunk: int, keys: list[str], reads: list) -> None:
        if self.fail_claims:
            raise ConnectionError("down")
        by_id = {n["id"]: n for n in self.nodes.values()}
        for read in reads:
            node = by_id[read.record_id]
            self.stamps.append((next(e for e, n in self.nodes.items() if n is node), frozenset(keys), read.read_gen))
            node["values"] = {**{k: v for k, v in node["values"].items() if k not in keys}, **read.values}
            node[VALUES_AS_OF] = {**node[VALUES_AS_OF], str(chunk): read.read_at}

    def age(self, issue_id: str) -> None:
        """The stored version and its values are of an older one: the issue has changed since."""
        self.nodes[issue_id].update({SOURCE_VERSION: UPDATED - 1, VALUES_AS_OF: {"1": UPDATED - 1}})
        assert self.values(issue_id) is not None

    def values(self, issue_id: str) -> dict[str, Any] | None:
        """The label group values; None: unknown."""
        node = self.nodes[issue_id]
        return {k: v for k, v in node["values"].items() if PROPERTY not in k} if chunk_is_current(node, 1) else None

    def properties(self, issue_id: str) -> dict[str, Any] | None:
        """The issue property values by field id; None: unknown."""
        node = self.nodes[issue_id]
        return ({k.split(PROPERTY)[1]: v for k, v in node["values"].items() if PROPERTY in k}
                if chunk_is_current(node, 1) else None)


@pytest.fixture
def claims_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.LINEAR}))
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", True)


def _world(linear: _Linear) -> tuple[Any, _Store]:
    connector, store = _make_connector(), _Store()
    _use_datasource(connector, linear)
    connector.config_service = InMemoryConfigService()
    connector.data_entities_processor.on_new_records = AsyncMock(side_effect=store.on_new_records)
    connector.data_entities_processor.data_store_provider.write_claim_chunk = AsyncMock(side_effect=store.write_claim_chunk)
    connector._team_has_changes = AsyncMock(return_value=True)
    connector._team_in_filter = MagicMock(return_value=True)
    return connector, store


async def _sync(connector: Any, *, teams: tuple[str, ...] = ("team-1",)) -> list[str]:  # noqa: ANN401
    """The label and issue steps of a run."""
    connector._label_groups_reread, connector._label_values_missing = False, False
    connector._teams_listed_whole, connector._listing_run, connector._read_everything = set(), None, True
    await connector._read_label_scope_generation()
    await connector._load_label_groups(sorted(teams))
    _, failed = await connector._sync_issues_for_teams([(_team_rg(t), []) for t in teams])
    await connector._record_label_group_coverage(set(teams))
    return failed


async def _definitions(connector: Any) -> dict[str, AttributeDefinition]:  # noqa: ANN401
    stored = await GenerationalCatalogStore(connector.config_service).load_scope("org-1", CONNECTOR_ID)
    return {d.key: d for d in stored}


async def _coverage(connector: Any) -> dict[str, str]:  # noqa: ANN401
    return await CoverageStore(connector.config_service).load("org-1", CONNECTOR_ID)


def _coverage_down(connector: Any) -> Callable[[], None]:  # noqa: ANN401
    """Coverage writes fail until the returned function is called."""
    config, save = connector.config_service, connector.config_service.compare_and_set_config

    async def refuse(key: str, expected: Any, new: Any) -> bool:  # noqa: ANN401
        if "attributeCoverage" in key:
            raise ConnectionError("down")
        return await save(key, expected, new)

    config.compare_and_set_config = refuse
    return lambda: setattr(config, "compare_and_set_config", save)


def _unconfirmed(stored: dict[str, AttributeDefinition], before: dict[str, AttributeDefinition]) -> bool:
    """The groups stored before, each kept with its options and chunk, every one restricted."""
    return (bool(before) and {k: (d.enum_values, d.values_chunk, d.status) for k, d in stored.items()}
            == {k: (d.enum_values, d.values_chunk, d.status) for k, d in before.items()}
            and all(d.visibility is Visibility.RESTRICTED and d.fails_closed for d in stored.values()))


async def _checkpoint(connector: Any) -> int | None:  # noqa: ANN401
    return await connector._team_issue_checkpoint("team-1").last_completed()


# ---------------------------------------------------------------- what is registered and stored

async def test_a_group_is_registered_with_its_options_and_a_plain_label_is_not() -> None:
    connector, _ = _world(_Linear(_workspace()))
    await connector._load_label_groups(["team-1"])
    found = await _definitions(connector)
    assert {k.split("/labelgroup:")[1] for k in found if PROPERTY not in k} == {"g-sev", "g-area", "g-team", "g-mixed"}
    severity = found[SEVERITY]
    assert (severity.label, severity.type, severity.cardinality) == ("Severity", AttributeType.ENUM, Cardinality.MANY)
    assert severity.enum_values == (("s1", "S1"), ("s2", "S2"))


async def test_only_a_group_wholly_of_the_workspace_is_open() -> None:
    connector, _ = _world(_Linear(_workspace()))
    await connector._load_label_groups(["team-1"])
    open_groups = {k.split("/labelgroup:")[1] for k, d in (await _definitions(connector)).items()
                   if d.visibility is Visibility.RECORD and PROPERTY not in k}
    assert open_groups == {"g-sev", "g-area"}


@pytest.mark.usefixtures("claims_on")
async def test_the_stored_value_is_the_list_of_option_ids_under_the_groups_id() -> None:
    """The contract a reader shows labels from: ids are stored, and the definition's options name them."""
    connector, store = _world(_Linear(_workspace(), a=["s1", "web", "plain"], b=["s1", "s2"], c=["plain"], d=[]))
    await _sync(connector)
    assert store.values("a") == {SEVERITY: ["s1"], AREA: ["web"]}
    assert store.values("b") == {SEVERITY: ["s1", "s2"]}
    assert store.values("c") == {} and store.values("d") == {}
    severity = (await _definitions(connector))[SEVERITY]
    assert [severity.enum_label(v) for v in store.values("b")[SEVERITY]] == ["S1", "S2"]
    assert (await _coverage(connector))[SEVERITY] == INDEXED


async def test_an_archived_option_gives_its_name_to_the_live_one() -> None:
    labels = [*_workspace(), _label("s1-new", "S1", parent="g-sev"), _label("s0", "S2", parent="g-sev", archived=OLD)]
    connector, _ = _world(_Linear(labels))
    await connector._load_label_groups(["team-1"])
    by_name = {name: option for option, name in (await _definitions(connector))[SEVERITY].enum_values}
    assert by_name["S2"] == "s2"


async def test_nothing_is_stored_on_a_record_while_values_are_not_written() -> None:
    connector, store = _world(_Linear(_workspace(), a=["s1"]))
    await _sync(connector)
    assert "sourceAttributes" not in store.nodes["a"] and SOURCE_VERSION not in store.nodes["a"]
    connector.data_entities_processor.data_store_provider.write_claim_chunk.assert_not_awaited()
    assert await _checkpoint(connector) == NOW


# ---------------------------------------------------------------- an outage is never an absence

@pytest.mark.usefixtures("claims_on")
@pytest.mark.parametrize("stored", ["before", "never"])
async def test_labels_that_cannot_be_read_leave_values_unknown_until_a_later_sync_reads_them(stored: str) -> None:
    linear = _Linear(_workspace(), a=["s1"])
    connector, store = _world(linear)
    if stored == "before":
        await _sync(connector)
        store.age("a")
    before = await _checkpoint(connector)
    linear.failing = True
    assert await _sync(connector) == []  # the issues themselves synced: no team is reported as failed
    assert store.values("a") is None
    assert connector._read_everything is True
    assert await _checkpoint(connector) == before
    linear.failing = False
    await _sync(connector)
    assert store.values("a") == {SEVERITY: ["s1"]}
    assert await _checkpoint(connector) == NOW


@pytest.mark.usefixtures("claims_on")
async def test_an_outage_keeps_the_catalog_and_the_coverage_with_every_group_restricted() -> None:
    linear = _Linear(_workspace(), a=["s1"])
    connector, _ = _world(linear)
    await _sync(connector)
    definitions, coverage = await _definitions(connector), await _coverage(connector)
    linear.failing = True
    await _sync(connector)
    assert _unconfirmed(await _definitions(connector), definitions) and await _coverage(connector) == coverage


@pytest.mark.usefixtures("claims_on")
async def test_an_outage_that_lasts_does_not_hold_a_team_for_ever_and_values_stay_unknown() -> None:
    linear = _Linear(_workspace(), a=["s1"])
    linear.failing = True
    connector, store = _world(linear)
    for _ in range(4):
        await _sync(connector)
    assert await _checkpoint(connector) == NOW
    assert store.values("a") is None


@pytest.mark.usefixtures("claims_on")
@pytest.mark.parametrize("outage", ["labels", "claims"])
async def test_values_an_outage_outlasted_are_read_once_it_ends(outage: str) -> None:
    """The team's checkpoint has moved past the issue, which does not change again."""
    linear = _Linear(_workspace(), a=["s1"])
    connector, store = _world(linear)
    linear.failing, store.fail_claims = outage == "labels", outage == "claims"
    for _ in range(4):
        await _sync(connector)
    assert await _checkpoint(connector) == NOW and store.values("a") is None
    if outage == "labels":
        await _sync(connector)
        assert linear.since[-1] is not None, "while labels cannot be read, what is owed is not listed again and again"
    linear.failing = store.fail_claims = False
    await _sync(connector)
    assert store.values("a") == {SEVERITY: ["s1"]}
    assert (await _coverage(connector))[SEVERITY] == INDEXED
    await _sync(connector)
    assert linear.since[-1] is not None, "it is repaid once"


@pytest.mark.usefixtures("claims_on")
@pytest.mark.parametrize("unknown", ["labels_unread", "label_not_listed"])
async def test_a_run_cut_short_does_not_resume_past_issues_without_values(unknown: str) -> None:
    linear = _Linear(_workspace(), a=["s1"] if unknown == "labels_unread" else ["late-1"])
    linear.failing = unknown == "labels_unread"
    connector, _ = _world(linear)
    await connector._load_label_groups(["team-1"])
    checkpoint = connector._team_issue_checkpoint("team-1")
    checkpoint.advance = AsyncMock()
    run, without_values = await checkpoint.begin(), []
    async for batch in connector._fetch_issues_for_team_batch(
            team_id="team-1", team_key="ENG", run=run, checkpoint=checkpoint, without_values=without_values):
        without_values.extend(await connector._store_issue_records(batch))
    assert without_values == ["a"]
    checkpoint.advance.assert_not_awaited()


@pytest.mark.usefixtures("claims_on")
async def test_a_label_that_moved_during_an_outage_closes_its_groups_when_the_labels_are_read_again() -> None:
    """During the outage the values and the catalog are both of the last read, so they fit each other."""
    linear = _Linear(_workspace(), a=["s1"])
    connector, store = _world(linear)
    await _sync(connector)
    linear.labels = [_label("s1", "S1", parent="g-area") if x["id"] == "s1" else x for x in _workspace()]
    linear.failing = True
    await _sync(connector)
    assert store.values("a") == {SEVERITY: ["s1"]}
    assert "s1" in dict((await _definitions(connector))[SEVERITY].enum_values)
    linear.failing, linear.held = False, {}
    await _sync(connector)
    states = await _coverage(connector)
    assert states[SEVERITY] == states[AREA] == BUILDING
    linear.held = {"a": ["s1"]}
    await connector._team_issue_checkpoint("team-1").reset()
    await _sync(connector)
    assert store.values("a") == {AREA: ["s1"]} and (await _coverage(connector))[AREA] == INDEXED


@pytest.mark.usefixtures("claims_on")
async def test_a_failed_value_write_leaves_values_unknown_and_the_issue_to_read_again() -> None:
    connector, store = _world(_Linear(_workspace(), a=["s1"]))
    store.fail_claims = True
    await _sync(connector)
    assert store.values("a") is None and await _checkpoint(connector) is None
    assert set((await _coverage(connector)).values()) == {BUILDING}
    store.fail_claims = False
    await _sync(connector)
    assert store.values("a") == {SEVERITY: ["s1"]} and (await _coverage(connector))[SEVERITY] == INDEXED


@pytest.mark.usefixtures("claims_on")
async def test_a_label_made_during_the_run_has_the_labels_read_once_more() -> None:
    linear = _Linear(_workspace(), a=["s3"], b=["s3"])
    connector, store = _world(linear)
    await connector._load_label_groups(["team-1"])
    linear.labels = [*_workspace(), _label("s3", "S3", parent="g-sev")]
    connector._label_groups_reread = False
    await connector._sync_issues_for_teams([(_team_rg(), [])])
    assert store.values("a") == store.values("b") == {SEVERITY: ["s3"]}
    assert linear.label_reads == 2


@pytest.mark.usefixtures("claims_on")
async def test_an_issue_read_before_the_labels_were_read_again_keeps_the_generation_it_was_read_under() -> None:
    # a holds a plain label; Linear then moves it into a new group, and b's unlisted label has the labels read again
    linear = _Linear(_workspace(), a=["plain"], b=["s1"])
    connector, store = _world(linear)
    await _sync(connector)
    linear.held["b"], linear.changed_at = ["fresh"], {"a": LATER, "b": LATER}
    connector._label_groups_reread = False
    await connector._load_label_groups(["team-1"])
    before = connector._label_groups
    store.stamps.clear()
    grouped = [_label("g-new", "Stage", group=True), _label("fresh", "Fresh", parent="g-new")]
    linear.labels = [*(x if x["id"] != "plain" else {**x, "parent": {"id": "g-new"}} for x in _workspace()), *grouped]
    await connector._sync_issues_for_teams([(_team_rg(), [])])
    after = connector._label_groups
    assert after.read_gen > before.read_gen and set(after.fetched) != set(before.fetched)
    stamps = {issue: (keys, gen) for issue, keys, gen in store.stamps}
    assert stamps["a"] == (frozenset(d.key for d in before.fetched.values()), before.read_gen)
    assert stamps["b"] == (frozenset(d.key for d in after.fetched.values()), after.read_gen)


@pytest.mark.usefixtures("claims_on")
async def test_groups_a_lost_catalog_retyped_are_read_again_from_every_issue_before_they_answer() -> None:
    linear = _Linear(_workspace(), a=["s1"])
    connector, store = _world(linear)
    await _sync(connector)
    first_gen = connector._label_groups.read_gen
    assert (await _coverage(connector))[SEVERITY] == INDEXED
    # The config store loses the catalog; the graph store keeps the records, their stamps and the floor.
    config = connector.config_service
    for key in await config.list_keys_in_directory(f"{cs.V2_ROOT}/org-1/"):
        await config.delete_config(key)
    linear.since.clear()
    store.stamps.clear()

    await _sync(connector)

    rebuilt_gen = connector._label_groups.read_gen
    assert rebuilt_gen > first_gen
    # Nothing changed in Linear, so only a listing of every issue reads a's values under the new generation again.
    assert linear.since and linear.since[0] is None
    assert [(issue, gen) for issue, _, gen in store.stamps] == [("a", rebuilt_gen)]
    assert (await _coverage(connector))[SEVERITY] == INDEXED


@pytest.mark.usefixtures("claims_on")
async def test_the_whole_read_mark_names_the_type_generation() -> None:
    connector, _ = _world(_Linear(_workspace(), a=["s1"]))
    await connector._load_label_groups(["team-1"])
    read_as = connector._label_groups_read_as()
    connector._label_groups = replace(connector._label_groups, read_gen=connector._label_groups.read_gen + 1)
    assert connector._label_groups_read_as() != read_as


async def test_values_parsed_without_the_claim_writer_keep_no_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.LINEAR}))
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", False)
    connector, _ = _world(_Linear(_workspace(), a=["s1"], b=["web"]))
    await _sync(connector)
    assert connector._values_read_under == {}


@pytest.mark.usefixtures("claims_on")
async def test_a_label_linear_never_lists_leaves_only_its_issue_unknown() -> None:
    linear = _Linear(_workspace(), a=["ghost", "s1"], b=["s1"], c=["ghost"])
    connector, store = _world(linear)
    await _sync(connector)
    assert store.values("a") is None and store.values("c") is None
    assert store.values("b") == {SEVERITY: ["s1"]}
    assert linear.label_reads == 2
    assert set((await _coverage(connector)).values()) == {BUILDING}


@pytest.mark.usefixtures("claims_on")
async def test_a_reindex_makes_the_older_values_unknown_until_the_next_sync() -> None:
    connector, store = _world(_Linear(_workspace(), a=["s1"]))
    await _sync(connector)
    store.age("a")
    record, permissions = await connector._check_and_fetch_updated_issue(_ticket("a", source_updated_at=1))
    await store.on_new_records([(record, permissions)])
    assert store.values("a") is None
    await _sync(connector)
    assert store.values("a") == {SEVERITY: ["s1"]}


@pytest.mark.usefixtures("claims_on")
async def test_a_refresh_after_a_comment_stores_the_values() -> None:
    connector, store = _world(_Linear(_workspace(), a=["s1"]))
    await connector._load_label_groups(["team-1"])
    await connector._refresh_issues(["a"], {"team-1"})
    assert store.values("a") == {SEVERITY: ["s1"]}


# ---------------------------------------------------------------- when a group answers

@pytest.mark.usefixtures("claims_on")
@pytest.mark.parametrize("stopped", ["resumed", "incremental", "one_team"])
async def test_a_group_does_not_answer_before_every_team_was_read_whole(stopped: str) -> None:
    connector, _ = _world(_Linear(_workspace(), a=["s1"]))
    key = connector._team_issue_checkpoint("team-1")._key
    if stopped == "resumed":
        await connector.issues_sync_point.update_sync_point(
            key, {"resume_cursor": "c", "resume_since": 0, "resume_started_at": NOW - 5})
    elif stopped == "incremental":
        await connector.issues_sync_point.update_sync_point(key, {"last_sync_time": NOW - 5})
    await connector._load_label_groups(["team-1"])
    await connector._sync_issues_for_teams([(_team_rg(), [])])
    await connector._record_label_group_coverage({"team-1", "team-2"} if stopped == "one_team" else {"team-1"})
    assert set((await _coverage(connector)).values()) == {BUILDING}


@pytest.mark.usefixtures("claims_on")
async def test_a_rename_keeps_values_and_answers_under_the_new_names() -> None:
    linear = _Linear(_workspace(), a=["s1"])
    connector, store = _world(linear)
    await _sync(connector)
    linear.labels = [{**x, "name": f"{x['name']} renamed"} for x in _workspace()]
    linear.held = {}
    await _sync(connector)
    severity = (await _definitions(connector))[SEVERITY]
    assert severity.label == "Severity renamed" and severity.enum_label("s1") == "S1 renamed"
    assert store.values("a") == {SEVERITY: ["s1"]} and (await _coverage(connector))[SEVERITY] == INDEXED


@pytest.mark.usefixtures("claims_on")
@pytest.mark.parametrize("change", ["moved_in", "moved_out", "deleted"])
async def test_a_group_whose_options_changed_stops_answering_until_a_full_sync(change: str) -> None:
    linear = _Linear(_workspace(), a=["s1", "plain"])
    connector, _ = _world(linear)
    await _sync(connector)
    linear.labels = {
        "moved_in": [_label("plain", "Plain", parent="g-sev") if x["id"] == "plain" else x for x in _workspace()],
        "moved_out": [_label("s1", "S1") if x["id"] == "s1" else x for x in _workspace()],
        "deleted": [x for x in _workspace() if x["id"] != "s1"],
    }[change]
    linear.held = {}  # the change marks no issue as updated
    await _sync(connector)
    states = await _coverage(connector)
    assert states[SEVERITY] == BUILDING and states[AREA] == INDEXED
    await connector._team_issue_checkpoint("team-1").reset()
    await _sync(connector)
    assert (await _coverage(connector))[SEVERITY] == INDEXED


@pytest.mark.usefixtures("claims_on")
async def test_an_option_made_since_the_last_sync_keeps_its_group_answering() -> None:
    linear = _Linear(_workspace(), a=["s1"])
    connector, _ = _world(linear)
    await _sync(connector)
    linear.labels = [*_workspace(), _label("s3", "S3", parent="g-sev", created="2026-01-01T00:00:00.000Z")]
    await _sync(connector)
    assert (await _coverage(connector))[SEVERITY] == INDEXED


@pytest.mark.usefixtures("claims_on")
async def test_a_change_whose_coverage_could_not_be_saved_is_found_again() -> None:
    linear = _Linear(_workspace(), a=["s1"])
    connector, _ = _world(linear)
    await _sync(connector)
    linear.labels = [x for x in _workspace() if x["id"] != "s1"]
    linear.held = {}
    restore = _coverage_down(connector)
    await _sync(connector)
    assert (await _definitions(connector))[SEVERITY].enum_label("s1") == "S1"
    restore()
    await _sync(connector)
    assert (await _coverage(connector))[SEVERITY] == BUILDING


@pytest.mark.usefixtures("claims_on")
async def test_a_group_made_restricted_is_closed_though_the_coverage_cannot_be_saved() -> None:
    linear = _Linear(_workspace(), a=["s1"])
    connector, _ = _world(linear)
    await _sync(connector)
    assert (await _definitions(connector))[SEVERITY].visibility is Visibility.RECORD
    linear.labels = [*_workspace(), _label("s9", "Secret", parent="g-sev", team="team-1")]
    _coverage_down(connector)
    await _sync(connector)
    severity = (await _definitions(connector))[SEVERITY]
    assert severity.visibility is Visibility.RESTRICTED and "s9" not in dict(severity.enum_values)


@pytest.mark.usefixtures("claims_on")
async def test_a_coverage_that_could_not_be_saved_is_saved_by_the_next_run() -> None:
    linear = _Linear(_workspace(), a=["s1"])
    connector, _ = _world(linear)
    restore = _coverage_down(connector)
    await _sync(connector)
    assert await _coverage(connector) == {} and await _checkpoint(connector) == NOW
    restore()
    await _sync(connector)
    assert linear.since[-1] is not None, "only the coverage was missing, not the read"
    assert (await _coverage(connector))[SEVERITY] == INDEXED


@pytest.mark.usefixtures("claims_on")
async def test_groups_stop_answering_while_values_are_not_written(monkeypatch: pytest.MonkeyPatch) -> None:
    linear = _Linear(_workspace(), a=["s1"])
    connector, store = _world(linear)
    await _sync(connector)
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset())
    linear.held = {"a": ["s2"]}
    await _sync(connector)
    assert set((await _coverage(connector)).values()) == {BUILDING}
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.LINEAR}))
    await _sync(connector)
    assert linear.since[-1] is None
    assert store.values("a") == {SEVERITY: ["s2"]} and (await _coverage(connector))[SEVERITY] == INDEXED


@pytest.mark.usefixtures("claims_on")
async def test_every_other_connector_on_the_writers_list_leaves_linear_groups_unwritten(
        monkeypatch: pytest.MonkeyPatch) -> None:
    linear = _Linear(_workspace(), a=["s1"])
    connector, store = _world(linear)
    await _sync(connector)
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset(Connectors) - {Connectors.LINEAR})
    linear.held = {"a": ["s2"]}
    await _sync(connector)
    assert set((await _coverage(connector)).values()) == {BUILDING}
    assert store.values("a") != {SEVERITY: ["s2"]}


# ---------------------------------------------------------------- a read spread over several runs

async def _interrupted(connector: Any) -> None:  # noqa: ANN401
    """A first listing that stored its first page and stopped."""
    await connector._load_label_groups(["team-1"])
    checkpoint = connector._team_issue_checkpoint("team-1")
    run = await checkpoint.begin(reads=connector._label_groups_read_as())
    await checkpoint.advance(run, "page-2")


@pytest.mark.usefixtures("claims_on")
async def test_a_first_listing_that_was_interrupted_and_resumed_makes_its_groups_answer() -> None:
    linear = _Linear(_workspace(), a=["s1"])
    connector, _ = _world(linear)
    await _interrupted(connector)
    await _sync(connector)
    assert len(linear.since) == 1 and (await _coverage(connector))[SEVERITY] == INDEXED


@pytest.mark.usefixtures("claims_on")
@pytest.mark.parametrize("between", ["label_moved", "group_made", "older_version"])
async def test_a_resumed_listing_whose_first_part_was_read_otherwise_is_read_again(between: str) -> None:
    linear = _Linear(_workspace(), a=["s1"])
    connector, _ = _world(linear)
    await _interrupted(connector)
    if between == "label_moved":
        linear.labels = [_label("s1", "S1", parent="g-area") if x["id"] == "s1" else x for x in _workspace()]
    elif between == "group_made":
        linear.labels = [*_workspace(), _label("g-new", "New", group=True), _label("n1", "N1", parent="g-new")]
    else:
        checkpoint = connector._team_issue_checkpoint("team-1")
        await checkpoint._write({k: v for k, v in (await checkpoint._read()).items() if k != "resume_whole"})
    await _sync(connector)
    assert set((await _coverage(connector)).values()) == {BUILDING}
    await _sync(connector)
    assert linear.since[-1] is None and (await _coverage(connector))[SEVERITY] == INDEXED
    await _sync(connector)
    assert linear.since[-1] is not None


@pytest.mark.usefixtures("claims_on")
async def test_teams_read_whole_by_different_runs_make_the_groups_answer() -> None:
    connector, _ = _world(_Linear(_workspace(), a=["s1"]))
    await _sync(connector)
    connector.config_service = InMemoryConfigService()  # no coverage yet, as when the run stopped in the second team
    connector._label_groups_reread = connector._label_values_missing = False
    await _sync(connector, teams=("team-1", "team-2"))
    assert (await _coverage(connector))[SEVERITY] == INDEXED


@pytest.mark.usefixtures("claims_on")
async def test_a_group_made_after_every_issue_was_read_does_not_answer() -> None:
    linear = _Linear(_workspace(), a=["plain"])
    connector, _ = _world(linear)
    await _sync(connector)
    linear.labels = [*[_label("plain", "Plain", parent="g-new") if x["id"] == "plain" else x for x in _workspace()],
                     _label("g-new", "New", group=True)]
    linear.held = {}
    for _ in range(2):
        await _sync(connector)
    states = await _coverage(connector)
    assert states[f"{CONNECTOR_ID}/labelgroup:g-new"] == BUILDING and states[SEVERITY] == INDEXED


# ---------------------------------------------------------------- what is owed

@pytest.mark.usefixtures("claims_on")
async def test_an_issue_waiting_for_a_label_is_read_again_once_linear_lists_it_and_not_before() -> None:
    linear = _Linear(_workspace(), a=["late"])
    connector, store = _world(linear)
    for _ in range(4):
        await _sync(connector)
    assert await _checkpoint(connector) == NOW and store.values("a") is None
    await _sync(connector)
    assert linear.since[-1] is not None, "a label Linear may never list must not have the team read for ever"
    linear.labels = [*_workspace(), _label("late", "Late", parent="g-sev")]
    await _sync(connector)
    assert store.values("a") == {SEVERITY: ["late"]}
    await _sync(connector)
    assert linear.since[-1] is not None, "it is read again once"
    assert (await _coverage(connector))[SEVERITY] == INDEXED


@pytest.mark.usefixtures("claims_on")
@pytest.mark.parametrize("labels", ["read", "unread"])
async def test_a_reindexed_issue_the_listing_has_passed_is_listed_again_once(labels: str) -> None:
    linear = _Linear(_workspace(), a=["s1"])
    connector, store = _world(linear)
    connector._now.return_value = LATER
    await _sync(connector)
    store.age("a")
    read = connector._read_labels_or_keep_stored
    if labels == "unread":
        connector._read_labels_or_keep_stored = AsyncMock(return_value=False)
    record, permissions = await connector._check_and_fetch_updated_issue(_ticket("a", source_updated_at=1))
    connector._read_labels_or_keep_stored = read
    await store.on_new_records([(record, permissions)])
    assert store.values("a") is None and await _checkpoint(connector) == LATER
    await _sync(connector)
    assert linear.since[-1] == UPDATED - 1 and store.values("a") == {SEVERITY: ["s1"]}
    await _sync(connector)
    assert linear.since[-1] > UPDATED


async def test_a_reindex_during_a_sync_is_not_lost_when_the_sync_finishes() -> None:
    connector, _ = _world(_Linear(_workspace(), a=["s1"]))
    connector._now.return_value = LATER
    await _sync(connector)
    checkpoint = connector._team_issue_checkpoint("team-1")
    await checkpoint.ask_reread(UPDATED)
    run = await checkpoint.begin()
    await checkpoint.ask_reread(UPDATED)
    await checkpoint.finish(run)
    assert (await checkpoint.begin()).since == UPDATED - 1


@pytest.mark.usefixtures("claims_on")
async def test_a_resumed_run_does_not_pay_what_was_owed_after_it_started() -> None:
    linear = _Linear(_workspace(), a=["s1"])
    connector, _ = _world(linear)
    await _interrupted(connector)
    checkpoint = connector._team_issue_checkpoint("team-1")
    await checkpoint.owe_everything()
    reads = connector._label_groups_read_as()
    await checkpoint.finish(await checkpoint.begin(reads=reads), clean=False)
    assert (await checkpoint.begin(reads=reads)).is_full


@pytest.mark.parametrize("between", ["finish", "ask"])
async def test_a_reindex_that_asks_while_the_request_is_being_written_is_not_lost(between: str) -> None:
    connector, _ = _world(_Linear(_workspace(), a=["s1"]))
    connector._now.return_value = LATER
    await _sync(connector)
    checkpoint, other = connector._team_issue_checkpoint("team-1"), connector._team_issue_checkpoint("team-1")
    await checkpoint.ask_reread(UPDATED)
    run = await checkpoint.begin()
    point = connector.issues_sync_point
    write, interleaved = point.update_sync_point_if.side_effect, []

    async def slow(key: str, expected: dict[str, Any], data: dict[str, Any]) -> bool:
        if not interleaved:
            interleaved.append(key)
            await other.ask_reread(UPDATED - 50)
        return await write(key, expected, data)

    point.update_sync_point_if.side_effect = slow
    await (checkpoint.finish(run) if between == "finish" else checkpoint.ask_reread(UPDATED))
    assert interleaved and (await checkpoint.begin()).since == UPDATED - 51


async def test_two_first_requests_for_a_reindex_are_both_kept() -> None:
    connector, _ = _world(_Linear(_workspace(), a=["s1"]))
    connector._now.return_value = LATER
    await _sync(connector)
    checkpoint, other = connector._team_issue_checkpoint("team-1"), connector._team_issue_checkpoint("team-1")
    point = connector.issues_sync_point
    del point.store[checkpoint._reread_key]  # as left by a version that did not make it
    read, interleaved = point.read_sync_point.side_effect, []

    async def slow(key: str) -> dict[str, Any]:
        found = await read(key)
        if key == checkpoint._reread_key and not interleaved:
            interleaved.append(key)
            await other.ask_reread(UPDATED - 50)
        return found

    point.read_sync_point.side_effect = slow
    await checkpoint.ask_reread(UPDATED)
    assert interleaved and (await checkpoint.begin()).since == UPDATED - 51


async def test_first_requests_are_kept_by_a_store_that_cannot_create_a_point_if_absent() -> None:
    connector, _ = _world(_Linear(_workspace(), a=["s1"]))
    connector._now.return_value = LATER
    point = connector.issues_sync_point
    point.create_sync_point_if_absent.side_effect = NotImplementedError("no unique constraint")
    await _sync(connector)
    checkpoint, other = connector._team_issue_checkpoint("team-1"), connector._team_issue_checkpoint("team-1")
    written = point.update_sync_point.await_count
    await checkpoint.ask_reread(UPDATED - 50)
    await other.ask_reread(UPDATED)
    assert (await checkpoint.begin()).since == UPDATED - 51
    assert point.update_sync_point.await_count == written, "a reindex never writes the point without a comparison"


async def test_a_store_that_cannot_create_a_point_if_absent_refuses_a_reindex_before_the_sync_has_made_it() -> None:
    connector, _ = _world(_Linear(_workspace(), a=["s1"]))
    connector._now.return_value = LATER
    await _sync(connector)
    checkpoint, point = connector._team_issue_checkpoint("team-1"), connector.issues_sync_point
    del point.store[checkpoint._reread_key]
    point.create_sync_point_if_absent.side_effect = NotImplementedError("no unique constraint")
    with pytest.raises(NotImplementedError):
        await checkpoint.ask_reread(UPDATED)
    await _sync(connector)
    await checkpoint.ask_reread(UPDATED)
    assert (await checkpoint.begin()).since == UPDATED - 1


async def test_a_continued_listing_does_not_take_a_changed_list_of_labels_as_read_for(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(listing_checkpoint, "MAX_AWAITED", 1)
    connector, _ = _world(_Linear(_workspace()))
    connector._now.return_value = LATER
    checkpoint = connector._team_issue_checkpoint("team-1")
    waiting = await checkpoint.begin(reads="g", listed=["s1"])
    await checkpoint.finish(waiting, awaits=["late-1", "late-2"])
    cut_short = await checkpoint.begin(reads="g", listed=["s1"])
    assert cut_short.since is not None
    await checkpoint.advance(cut_short, "cursor")
    continued = await checkpoint.begin(reads="g", listed=["s1", "late-1"])
    assert continued.resumed
    await checkpoint.finish(continued)
    assert (await checkpoint.begin(reads="g", listed=["s1", "late-1"])).is_full


async def test_labels_first_waited_for_by_a_continued_listing_are_read_for_once_more(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(listing_checkpoint, "MAX_AWAITED", 1)
    connector, _ = _world(_Linear(_workspace()))
    checkpoint = connector._team_issue_checkpoint("team-1")
    await checkpoint.advance(await checkpoint.begin(reads="g", listed=["s1"]), "cursor")
    await checkpoint.finish(await checkpoint.begin(reads="g", listed=["s1", "late-1"]), awaits=["late-1", "late-2"])
    again = await checkpoint.begin(reads="g", listed=["s1", "late-1"])
    assert again.is_full
    await checkpoint.finish(again, awaits=["late-2", "late-3"])
    assert not (await checkpoint.begin(reads="g", listed=["s1", "late-1"])).is_full


@pytest.mark.usefixtures("claims_on")
async def test_a_label_past_those_remembered_by_id_is_still_waited_for(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(listing_checkpoint, "MAX_AWAITED", 1)
    linear = _Linear(_workspace(), a=["late-1"], b=["late-2"])
    connector, store = _world(linear)
    connector._now.return_value = LATER  # past the issues' last change, so only the wait lists them again
    for _ in range(5):
        await _sync(connector)
    assert await _checkpoint(connector) == LATER and linear.since[-1] is not None
    linear.labels = [*_workspace(), _label("late-2", "Late 2")]  # in no group: no group changed either
    await _sync(connector)
    assert store.values("b") == {} and store.values("a") is None
    for _ in range(4):  # the team is held for its other issue first
        await _sync(connector)
    assert linear.since[-1] is not None, "read again only when Linear lists other labels"
    linear.labels.append(_label("late-1", "Late 1"))
    await _sync(connector)
    assert store.values("a") == {} and (await _coverage(connector))[SEVERITY] == INDEXED


# ---------------------------------------------------------------- the switch, and an unreachable Linear

@pytest.mark.usefixtures("claims_on")
@pytest.mark.parametrize("was", ["answering", "still_being_read"])
async def test_the_switch_turned_off_is_noticed_though_the_labels_cannot_be_read(
        was: str, monkeypatch: pytest.MonkeyPatch) -> None:
    linear = _Linear(_workspace(), a=["s1"])
    connector, store = _world(linear)
    if was == "answering":
        await _sync(connector)
    else:
        await _interrupted(connector)
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset())
    linear.failing, linear.held = True, {"a": ["s2"]}
    await _sync(connector)
    assert INDEXED not in (await _coverage(connector)).values()
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.LINEAR}))
    linear.failing = False
    await _sync(connector)
    assert linear.since[-1] is None
    assert store.values("a") == {SEVERITY: ["s2"]} and (await _coverage(connector))[SEVERITY] == INDEXED


@pytest.mark.usefixtures("claims_on")
async def test_groups_that_could_not_be_closed_with_the_switch_off_are_closed_before_values_are_written_again(
        monkeypatch: pytest.MonkeyPatch) -> None:
    linear = _Linear(_workspace(), a=["s1"])
    connector, store = _world(linear)
    await _sync(connector)
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset())
    restore = _coverage_down(connector)
    linear.held = {"a": ["s2"]}
    await _sync(connector)
    assert (await _coverage(connector))[SEVERITY] == INDEXED, "it could not be stored"
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.LINEAR}))
    restore()
    await connector._load_label_groups(["team-1"])
    assert INDEXED not in (await _coverage(connector)).values()
    await _sync(connector)
    assert linear.since[-1] is None
    assert store.values("a") == {SEVERITY: ["s2"]} and (await _coverage(connector))[SEVERITY] == INDEXED


@pytest.mark.usefixtures("claims_on")
async def test_groups_the_projector_hides_for_now_are_closed_too(monkeypatch: pytest.MonkeyPatch) -> None:
    connector, _ = _world(_Linear(_workspace(), a=["s1"]))
    await _sync(connector)
    coverage = CoverageStore(connector.config_service)
    await coverage.hold("org-1", CONNECTOR_ID, {}, first_pass=True)
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset())
    await connector._load_label_groups(["team-1"])
    await coverage.release("org-1", CONNECTOR_ID, {}, first_pass=True)
    assert INDEXED not in (await _coverage(connector)).values()
    assert (await connector._team_issue_checkpoint("team-1").begin(reads="g")).is_full


@pytest.mark.usefixtures("claims_on")
async def test_groups_that_could_not_be_closed_are_closed_after_a_full_sync_was_asked_for(monkeypatch: pytest.MonkeyPatch) -> None:
    connector, _ = _world(_Linear(_workspace(), a=["s1"]))
    await _sync(connector)
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset())
    restore = _coverage_down(connector)
    await _sync(connector)
    restore()
    points = connector.issues_sync_point.store
    for key in [k for k, v in points.items() if not v.get("keepOnFullSync")]:  # what asking for a full sync deletes
        del points[key]
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.LINEAR}))
    await connector._load_label_groups(["team-1"])
    assert INDEXED not in (await _coverage(connector)).values()


@pytest.mark.usefixtures("claims_on")
async def test_a_group_made_restricted_is_closed_while_the_groups_still_cannot_be(monkeypatch: pytest.MonkeyPatch) -> None:
    linear = _Linear(_workspace(), a=["s1"])
    connector, store = _world(linear)
    await _sync(connector)
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset())
    _coverage_down(connector)
    await _sync(connector)
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.LINEAR}))
    linear.labels = [*_workspace(), _label("s9", "Secret", parent="g-sev", team="team-1")]
    await _sync(connector)
    severity = (await _definitions(connector))[SEVERITY]
    assert severity.visibility is Visibility.RESTRICTED and "s9" not in dict(severity.enum_values)
    assert connector._group_of_label is None, "no value is written beside those left from before"


@pytest.mark.usefixtures("claims_on")
@pytest.mark.parametrize("writes", [True, False])
async def test_issues_sync_though_the_state_of_closing_the_groups_cannot_be_read_or_stored(
        writes: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    linear = _Linear(_workspace(), a=["s1"])
    connector, _ = _world(linear)
    connector._now.return_value = LATER
    await _sync(connector)
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.LINEAR} if writes else ()))
    _coverage_down(connector)
    point, listings = connector.issues_sync_point, len(linear.since)
    for name in ("read_sync_point", "update_sync_point"):
        call = getattr(point, name)
        real = call.side_effect

        async def refuse(key: str, *args: Any, _real: Any = real) -> Any:  # noqa: ANN401
            if key == LABEL_GROUPS_UNRETIRED:
                raise ConnectionError("down")
            return await _real(key, *args)

        call.side_effect = refuse
    await _sync(connector)
    assert len(linear.since) > listings and connector._group_of_label is None


async def test_a_restricted_group_is_closed_though_the_coverage_cannot_be_read_and_values_are_not_written() -> None:
    linear = _Linear(_workspace())
    connector, _ = _world(linear)
    await _sync(connector)
    linear.labels = [*_workspace(), _label("s9", "Secret", parent="g-sev", team="team-1")]
    config, read = connector.config_service, connector.config_service.get_config

    async def refuse(key: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        if "attributeCoverage" in key:
            raise ConnectionError("down")
        return await read(key, *args, **kwargs)

    config.get_config = refuse
    await _sync(connector)
    config.get_config = read
    severity = (await _definitions(connector))[SEVERITY]
    assert severity.visibility is Visibility.RESTRICTED and "s9" not in dict(severity.enum_values)


@pytest.mark.parametrize("error", [LinearRateLimited("slow down", 429), LinearAuthError("no")])
async def test_a_label_list_linear_refuses_does_not_keep_the_issues_from_their_teams(error: Exception) -> None:
    linear = _Linear(_workspace(), a=["s1"])
    linear.label_error = error
    connector, store = _world(linear)
    await _sync(connector)
    assert "a" in store.nodes


@pytest.mark.parametrize("error", [LinearRateLimited("slow down", 429), LinearAuthError("no")])
async def test_a_reindex_linear_refuses_stores_what_it_has_and_reports_the_refusal(error: Exception) -> None:
    connector, _ = _world(_Linear(_workspace(), a=["s1"], b=["s1"], c=["s1"]))
    read = connector._read_labels_or_keep_stored

    async def labels(issue: dict[str, Any], *, stored: bool) -> bool:
        if issue["id"] == "b":
            raise error
        return await read(issue, stored=stored)

    connector._read_labels_or_keep_stored = labels
    processor = connector.data_entities_processor
    processor.on_new_records.reset_mock()
    processor.reindex_existing_records = AsyncMock()
    with pytest.raises(type(error)):
        await connector.reindex_records([_ticket(i, source_updated_at=1) for i in "abc"])
    assert [r.external_record_id for r, _ in processor.on_new_records.await_args.args[0]] == ["a"]
    processor.reindex_existing_records.assert_not_awaited()


# ---------------------------------------------------------------- visibility a run could not confirm

# Linear may move a group to one team or delete it since the last read, and that change moves no issue: a run that did
# not register the groups must not keep serving the values issues already hold under the visibility stored before.

@pytest.mark.parametrize("failure", ["refused", "auth", "store_down"])
async def test_a_label_read_that_fails_serves_no_group_under_its_old_visibility(failure: str) -> None:
    linear = _Linear(_workspace(), a=["s1"])
    connector, _ = _world(linear)
    await _sync(connector)
    before = await _definitions(connector)
    assert any(d.visibility is Visibility.RECORD for d in before.values())
    if failure == "refused":
        linear.failing = True
    elif failure == "auth":
        linear.label_error = LinearAuthError("no")
    else:
        kit = connector._label_group_kit()
        connector._label_group_kit = MagicMock(return_value=MagicMock(
            definitions=kit.definitions, register=AsyncMock(side_effect=ConnectionError("store down")),
            scope_generation=kit.scope_generation, restrict_stored=kit.restrict_stored))
    await _sync(connector)
    assert connector._group_of_label is None
    assert _unconfirmed(await _definitions(connector), before)


async def test_the_next_label_read_gives_each_group_its_visibility_again() -> None:
    linear = _Linear(_workspace(), a=["s1"])
    connector, _ = _world(linear)
    await _sync(connector)
    stored = await _definitions(connector)
    before = {k: d.visibility for k, d in stored.items()}
    linear.failing = True
    await _sync(connector)
    assert _unconfirmed(await _definitions(connector), stored)
    linear.failing = False
    await _sync(connector)
    assert {k: d.visibility for k, d in (await _definitions(connector)).items()} == before


@pytest.mark.usefixtures("claims_on")
async def test_a_re_read_that_fails_keeps_what_this_run_registered() -> None:
    # The first read of the run confirmed every group's visibility; closing them all would hide them for the rest of it.
    linear = _Linear(_workspace(), a=["s3"])
    connector, _ = _world(linear)
    await connector._load_label_groups(["team-1"])
    await connector._read_label_scope_generation()  # a restriction would land: only the re-read rule stops it
    before = await _definitions(connector)
    linear.labels = [*_workspace(), _label("s3", "S3", parent="g-sev")]
    linear.failing = True
    connector._label_groups_reread = False
    await connector._sync_issues_for_teams([(_team_rg(), [])])
    assert linear.label_reads == 2
    assert await _definitions(connector) == before


@pytest.mark.usefixtures("claims_on")
async def test_a_group_deleted_while_the_groups_cannot_be_closed_is_restricted(monkeypatch: pytest.MonkeyPatch) -> None:
    linear = _Linear(_workspace(), a=["s1"])
    connector, _ = _world(linear)
    await _sync(connector)
    assert (await _definitions(connector))[AREA].visibility is Visibility.RECORD
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset())
    _coverage_down(connector)
    linear.labels = [x for x in _workspace() if x["id"] not in ("g-area", "web")]
    await _sync(connector)
    assert (await _definitions(connector))[AREA].visibility is Visibility.RESTRICTED


def _stops_before_the_labels(connector: Any, error: Exception) -> None:  # noqa: ANN401
    connector.data_source = MagicMock()
    connector.drop_authenticator_link_if_listed = AsyncMock(side_effect=error)
    connector.notify = AsyncMock()


async def test_a_run_that_stops_before_the_labels_restricts_every_stored_group() -> None:
    connector, _ = _world(_Linear(_workspace(), a=["s1"]))
    await _sync(connector)
    before = await _definitions(connector)
    _stops_before_the_labels(connector, RuntimeError("users down"))
    with pytest.raises(RuntimeError, match="users down"):
        await connector.run_sync()
    assert _unconfirmed(await _definitions(connector), before)


async def test_a_restrict_that_fails_is_logged_and_the_run_keeps_its_own_error(caplog: pytest.LogCaptureFixture) -> None:
    connector, _ = _world(_Linear(_workspace(), a=["s1"]))
    connector.logger = logging.getLogger("test.linear.restrict")
    _stops_before_the_labels(connector, RuntimeError("users down"))
    connector._label_group_kit = MagicMock(return_value=MagicMock(
        scope_generation=AsyncMock(return_value=""), restrict_stored=AsyncMock(side_effect=ConnectionError("store down"))))
    with caplog.at_level(logging.DEBUG, logger="test.linear.restrict"), pytest.raises(RuntimeError, match="users down"):
        await connector.run_sync()
    failure_line(caplog.records, "linear.label_groups.restrict_failed", "unavailable", logging.WARNING, "store down")


# A stop cancels the run: CancelledError passes every ``except Exception``, so only run_sync's finally can restrict.

@pytest.mark.parametrize("at", ["labels", "register"])
async def test_a_run_cancelled_inside_the_label_pass_restricts_every_stored_group(at: str) -> None:
    linear = _Linear(_workspace(), a=["s1"])
    connector, _ = _world(linear)
    await _sync(connector)
    before = await _definitions(connector)
    if at == "labels":
        linear.label_error = asyncio.CancelledError()  # type: ignore[assignment]
    else:
        kit = connector._label_group_kit()
        connector._label_group_kit = MagicMock(return_value=MagicMock(
            definitions=kit.definitions, register=AsyncMock(side_effect=asyncio.CancelledError()),
            scope_generation=kit.scope_generation, restrict_stored=kit.restrict_stored))

    async def cancelled_inside_the_pass() -> None:
        await connector._load_label_groups(["team-1"])

    _stops_before_the_labels(connector, RuntimeError("unused"))
    connector.drop_authenticator_link_if_listed = cancelled_inside_the_pass
    with pytest.raises(asyncio.CancelledError):
        await connector.run_sync()
    assert _unconfirmed(await _definitions(connector), before)


@pytest.mark.usefixtures("claims_on")
async def test_a_re_read_cancelled_keeps_what_this_run_registered() -> None:
    linear = _Linear(_workspace(), a=["s3"])
    connector, _ = _world(linear)
    await connector._load_label_groups(["team-1"])
    before = await _definitions(connector)

    async def cancelled_in_a_re_read() -> None:
        await connector._load_label_groups(["team-1"])
        linear.label_error = asyncio.CancelledError()  # type: ignore[assignment]
        connector._label_groups_reread = True
        await connector._load_label_groups(["team-1"])

    _stops_before_the_labels(connector, RuntimeError("unused"))
    connector.drop_authenticator_link_if_listed = cancelled_in_a_re_read
    with pytest.raises(asyncio.CancelledError):
        await connector.run_sync()
    assert await _definitions(connector) == before


async def test_repeated_cancels_during_the_finally_restrict_wait_for_it() -> None:
    connector, _ = _world(_Linear(_workspace(), a=["s1"]))
    await _sync(connector)
    before = await _definitions(connector)
    kit = connector._label_group_kit()
    entered, release, restricted = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def gated(*args: object, **kwargs: object) -> int:
        entered.set()
        await release.wait()
        opened = await kit.restrict_stored(*args, **kwargs)
        restricted.set()
        return opened

    connector._label_group_kit = MagicMock(return_value=MagicMock(scope_generation=kit.scope_generation,
                                                                  restrict_stored=gated))
    _stops_before_the_labels(connector, asyncio.CancelledError())
    run = asyncio.ensure_future(connector.run_sync())
    await asyncio.wait_for(entered.wait(), timeout=5)
    with deferred_cancels() as deferred:
        for _ in range(3):
            await cancel_and_wait(run, deferred)
    # The runner releases the lease once run_sync ends: until the restriction ended, the run must not have.
    assert not run.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(run, timeout=5)
    assert restricted.is_set()
    assert _unconfirmed(await _definitions(connector), before)


@pytest.mark.usefixtures("claims_on")
async def test_a_narrowing_save_whose_collect_fails_is_still_the_runs_own_to_restrict() -> None:
    # Severity is made team-only and Area deleted: the narrowing save closes Severity alone, and its collect fails
    # after the swap. The restriction must be made over that generation, or Area stays open.
    linear = _Linear(_workspace(), a=["s1"])
    connector, _ = _world(linear)
    await _sync(connector)
    assert (await _definitions(connector))[AREA].visibility is Visibility.RECORD
    linear.labels = [*(x for x in _workspace() if x["id"] not in ("g-area", "web")),
                     _label("s9", "Secret", parent="g-sev", team="team-1")]
    real = GenerationalCatalogStore.collect
    failed = False

    async def fails_once(store: GenerationalCatalogStore, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        nonlocal failed
        if not failed:
            failed = True
            raise ConnectionError("collect down")
        return await real(store, *args, **kwargs)

    with patch.object(GenerationalCatalogStore, "collect", fails_once):
        await _sync(connector)
    assert failed
    stored = await _definitions(connector)
    assert stored[SEVERITY].visibility is Visibility.RESTRICTED
    assert stored[AREA].visibility is Visibility.RESTRICTED
