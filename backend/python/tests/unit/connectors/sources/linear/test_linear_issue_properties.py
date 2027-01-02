"""Linear issue properties as record attributes: the status type and the dates Linear filters on that no shared record
field holds. Each is read from the issue listing the sync already makes, and one it could not read is unknown, never
none."""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import datetime
from typing import Any

import pytest

from app.connectors.core.attributes.kit import MAX_FETCHED_FIELDS
from app.connectors.sources.linear import label_groups
from app.connectors.sources.linear.connector import TEAM_ISSUES_CHECKPOINT_PREFIX
from app.connectors.sources.zendesk import custom_fields as zendesk_fields
from app.modules.attributes.canonical import canonical_epoch_ms
from app.modules.attributes.catalog_store import GenerationalCatalogStore
from app.modules.attributes.claims import Unreadable, is_unreadable, unreadable_reason
from app.modules.attributes.coverage import BUILDING, INDEXED, CoverageStore
from app.modules.attributes.definition import AttributeType, Visibility
from app.modules.attributes.values_pass import CHUNK_SIZE
from app.sources.client.linear.graphql_op import LinearGraphQLOperations
from tests.support.in_memory_config import InMemoryConfigService
from tests.unit.connectors.sources.linear.test_linear_connector_behaviour import (
    CONNECTOR_ID,
    _issue,
)
from tests.unit.connectors.sources.linear.test_linear_label_groups import (
    PROPERTY,
    _coverage,
    _definitions,
    _label,
    _Linear,
    _sync,
    _workspace,
    _world,
    claims_on,  # noqa: F401  (the fixture)
)

STARTED = "2024-05-02T09:00:00.000Z"
TRIAGED = "2024-05-01T08:00:00.000Z"
BREACHES = "2024-05-03T08:00:00.000Z"
DATES: dict[str, Any] = {
    "startedAt": STARTED, "completedAt": None, "canceledAt": None, "triagedAt": TRIAGED, "addedToCycleAt": None,
    "slaStartedAt": TRIAGED, "slaHighRiskAt": None, "slaBreachesAt": BREACHES,
}


def _ms(iso: str) -> int:
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000)


_DROP = object()


class _WithProperties(_Linear):
    """Issues carry the listing's property fields; ``extra`` overrides them per issue."""

    def __init__(self, labels: list[dict[str, Any]], extra: dict[str, dict[str, Any]], **issues: list[str]) -> None:
        super().__init__(labels, **issues)
        self.extra = extra

    def _issue(self, issue_id: str) -> dict[str, Any]:
        ids = self.held[issue_id]
        data = _issue(issue_id, issue_id.upper(), labelIds=ids, labels={"nodes": [{"id": i, "name": i} for i in ids]},
                      **DATES)
        data.update(self.extra.get(issue_id, {}))
        return {k: v for k, v in data.items() if v is not _DROP}


# ---------------------------------------------------------------- reading the payload

def test_each_property_is_read_from_the_issue_payload() -> None:
    values = label_groups.issue_builtin_values({"state": {"type": "triage"}, **DATES})
    assert values == {"state_type": "triage", "started_at": STARTED, "triaged_at": TRIAGED,
                      "sla_started_at": TRIAGED, "sla_breaches_at": BREACHES}


def test_a_property_the_payload_does_not_carry_is_unreadable_never_none() -> None:
    """An older query, or a read that left the field out: the issue may have a value, so it reads unknown."""
    values = label_groups.issue_builtin_values({"state": {"type": "started"}})
    assert values["state_type"] == "started"
    assert {f: values[f] for f in label_groups.BUILTIN_DATES} == dict.fromkeys(
        label_groups.BUILTIN_DATES, Unreadable.READ_FAILED)


@pytest.mark.parametrize("state", [{"type": "paused"}, {"type": None}, {}, None])
def test_a_status_type_that_cannot_be_told_is_unknown(state: Any) -> None:  # noqa: ANN401
    """Every issue has a status: one whose type is missing or new to the catalog is not "no status type"."""
    assert label_groups.issue_builtin_values({"state": state, **DATES})["state_type"] is Unreadable.READ_FAILED


@pytest.mark.parametrize("fragment", ["IssueListFields", "IssueFields"])
def test_every_issue_query_asks_for_each_property(fragment: str) -> None:
    text = LinearGraphQLOperations.FRAGMENTS[fragment]
    asked = set(re.findall(r"^\s*(\w+)\s*$", text, re.MULTILINE))
    assert set(label_groups.BUILTIN_DATES.values()) <= asked
    assert re.search(r"state\s*{[^}]*\btype\b", text)


def test_the_property_ids_never_meet_a_label_id() -> None:
    """Their own kind in the key, and words where Linear's ids are UUIDs."""
    kit = label_groups.attribute_kit_for(CONNECTOR_ID, "LINEAR")
    found = kit.definitions(label_groups.pass_definitions(_workspace())).definitions
    properties = {d.key for d in found if PROPERTY in d.key}
    assert properties == {f"{CONNECTOR_ID}/issue:{f}" for f in label_groups.BUILTIN_SPECS}


def test_the_properties_are_fetched_however_many_groups_the_workspace_has() -> None:
    labels = _groups(MAX_FETCHED_FIELDS + 5)
    kit = label_groups.attribute_kit_for(CONNECTOR_ID, "LINEAR")
    fetched = kit.definitions(label_groups.pass_definitions(labels)).fetched
    assert set(label_groups.BUILTIN_SPECS) <= set(fetched)


def _groups(count: int) -> list[dict[str, Any]]:
    return [_label(f"g{n:04}", f"Group {n}", group=True) for n in range(count)]


def _chunks(found: Any) -> dict[str, int]:  # noqa: ANN401
    return {d.key: d.values_chunk for d in found.definitions}


def _property_chunks(found: Any) -> dict[str, int]:  # noqa: ANN401
    return {k.split(PROPERTY)[1]: c for k, c in _chunks(found).items() if PROPERTY in k}


@pytest.mark.parametrize("stored_groups", [CHUNK_SIZE + 20, CHUNK_SIZE, CHUNK_SIZE - 8,
                                           CHUNK_SIZE - len(label_groups.BUILTIN_SPECS)])
def test_an_older_catalog_gets_every_property_in_chunk_one_and_moves_no_group(stored_groups: int) -> None:
    """A catalog saved before the properties existed: chunk 1 full (with groups in chunk 2 too, or not), or 492 groups,
    which leave room for 8 of the 9; 491 leave room for all (the control). Linear reads no chunk past the first, so a
    property placed in chunk 2 would read unknown for ever."""
    kit = label_groups.attribute_kit_for(CONNECTOR_ID, "LINEAR")
    before = kit.definitions(label_groups.group_definitions(_groups(stored_groups)))
    held = _chunks(before)
    again = kit.definitions(label_groups.pass_definitions(_groups(stored_groups)), stored_chunks=held)
    assert _property_chunks(again) == dict.fromkeys(label_groups.BUILTIN_SPECS, 1)
    assert {k: c for k, c in _chunks(again).items() if k in held} == held, "no group moved"
    assert set(label_groups.BUILTIN_SPECS) <= set(again.fetched)
    assert {d.key for d in again.fetched.values()} == {k for k, c in _chunks(again).items() if c == 1}


def test_a_new_catalog_of_a_full_chunk_of_groups_keeps_every_property_fetched() -> None:
    kit = label_groups.attribute_kit_for(CONNECTOR_ID, "LINEAR")
    found = kit.definitions(label_groups.pass_definitions(_groups(CHUNK_SIZE)))
    assert _property_chunks(found) == dict.fromkeys(label_groups.BUILTIN_SPECS, 1)
    assert len(found.fetched) == CHUNK_SIZE + len(label_groups.BUILTIN_SPECS)
    assert sum(1 for k, c in _chunks(found).items() if c == 1 and PROPERTY not in k) == CHUNK_SIZE


async def test_a_property_stored_in_a_later_chunk_moves_to_chunk_one_and_is_demoted() -> None:
    """Moved into chunk 1, its ``indexed`` was earned in a chunk no pass of Linear writes: building until a whole read."""
    config = InMemoryConfigService()
    kit = label_groups.attribute_kit_for(CONNECTOR_ID, "LINEAR")
    key = f"{CONNECTOR_ID}/issue:state_type"
    first = await kit.register(config, "org-1", label_groups.pass_definitions([]))  # type: ignore[arg-type]
    moved = [replace(d, values_chunk=2) if d.key == key else d for d in first.definitions]
    await GenerationalCatalogStore(config).save_scope("org-1", CONNECTOR_ID, moved)  # type: ignore[arg-type]
    await CoverageStore(config).update("org-1", CONNECTOR_ID, lambda _: dict.fromkeys((d.key for d in moved), INDEXED))  # type: ignore[arg-type]
    again = await kit.register(config, "org-1", label_groups.pass_definitions([]))  # type: ignore[arg-type]
    assert _chunks(again)[key] == 1
    coverage = await CoverageStore(config).load("org-1", CONNECTOR_ID)  # type: ignore[arg-type]
    assert coverage[key] == BUILDING
    assert coverage[f"{CONNECTOR_ID}/issue:started_at"] == INDEXED, "a property that stayed keeps its coverage"


def test_zendesk_pins_its_built_in_properties_too() -> None:
    assert zendesk_fields.SOURCE.pinned_fields == frozenset(zendesk_fields.BUILTIN_SPECS)
    assert label_groups.SOURCE.pinned_fields == frozenset(label_groups.BUILTIN_SPECS)


def test_a_relisting_is_owed_once_so_every_stored_issue_gets_its_properties() -> None:
    """Linear does not advance an issue's updatedAt for anything here: only a key with no checkpoint re-lists it."""
    assert TEAM_ISSUES_CHECKPOINT_PREFIX == "team_issues_v4_"


def test_what_linear_lists_is_the_label_groups_alone() -> None:
    """The adapter's conformance case feeds ``group_definitions`` as Linear's own list: the properties are the pass's."""
    assert not any(d.get(label_groups.BUILTIN_MARK) for d in label_groups.group_definitions(_workspace()))
    assert [d["id"] for d in label_groups.pass_definitions([])] == list(label_groups.BUILTIN_SPECS)


# ---------------------------------------------------------------- registered and stored by a sync

async def test_the_properties_are_registered_open_to_every_reader_of_the_issue() -> None:
    connector, _ = _world(_Linear(_workspace()))
    await connector._load_label_groups(["team-1"])
    found = {k.split(PROPERTY)[1]: d for k, d in (await _definitions(connector)).items() if PROPERTY in k}
    assert set(found) == set(label_groups.BUILTIN_SPECS)
    assert {d.visibility for d in found.values()} == {Visibility.RECORD}
    assert found["state_type"].type is AttributeType.ENUM
    assert found["state_type"].enum_values == label_groups.STATE_TYPES
    assert {f for f, d in found.items() if d.type is AttributeType.DATE} == set(label_groups.BUILTIN_DATES)
    assert "SLA" in found["sla_breaches_at"].aliases


@pytest.mark.usefixtures("claims_on")
async def test_a_sync_stores_each_issues_properties_beside_its_label_groups() -> None:
    linear = _WithProperties(_workspace(), {"b": {"state": {"name": "Triage", "type": "triage"}, "slaBreachesAt": None}},
                             a=["s1"], b=[])
    connector, store = _world(linear)
    await _sync(connector)
    # As Linear sends them, as the other connectors store a date: the reader puts each in epoch ms.
    assert store.properties("a") == {"state_type": "unstarted", "started_at": STARTED, "triaged_at": TRIAGED,
                                     "sla_started_at": TRIAGED, "sla_breaches_at": BREACHES}
    assert canonical_epoch_ms(store.properties("a")["sla_breaches_at"]) == _ms(BREACHES)
    assert store.properties("b")["state_type"] == "triage" and "sla_breaches_at" not in store.properties("b")
    assert store.values("a") == {f"{CONNECTOR_ID}/labelgroup:g-sev": ["s1"]}
    coverage = await _coverage(connector)
    assert coverage[f"{CONNECTOR_ID}/issue:state_type"] == coverage[f"{CONNECTOR_ID}/issue:sla_breaches_at"] == INDEXED


@pytest.mark.usefixtures("claims_on")
async def test_a_property_the_listing_did_not_carry_is_stored_as_unknown() -> None:
    linear = _WithProperties(_workspace(), {"a": {"slaBreachesAt": _DROP}}, a=[])
    connector, store = _world(linear)
    await _sync(connector)
    stored = store.properties("a")["sla_breaches_at"]
    assert is_unreadable(stored) and unreadable_reason(stored) is Unreadable.READ_FAILED
