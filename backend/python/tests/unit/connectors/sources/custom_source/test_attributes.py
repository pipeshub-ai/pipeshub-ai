"""Declaring a source's attributes and checking an item's values, on an in-memory configuration store."""

import asyncio
from typing import Any

import pytest

from app.connectors.sources.custom_source import attributes as schema
from app.connectors.sources.custom_source import contract
from app.modules.attributes.catalog_store import CatalogUnreadable
from app.modules.attributes.definition import AttributeType, Cardinality
from app.modules.record_metadata import schemas as record_schemas
from app.modules.record_metadata.schemas import SchemaRuleError
from tests.support.in_memory_config import InMemoryConfigService

ORG, CONN = "org-1", "conn-1"
EMPTY = frozenset()


class _Config(InMemoryConfigService):
    def __init__(self) -> None:
        super().__init__()
        self.down = ""
        self.pause: asyncio.Event | None = None
        self.lock_ttls: list[int | None] = []

    async def get_config(self, key: str, default: Any = None, use_cache: bool = True, **kw: Any) -> Any:  # noqa: ANN401
        if self.down and self.down in key:
            raise ConnectionError("store down")
        return await super().get_config(key, default, use_cache, **kw)

    async def delete_config_if_unchanged(self, key: str, snapshot: Any) -> None:  # noqa: ANN401
        if await self.get_config(key) == snapshot.value:
            await self.delete_config(key)

    async def create_config_if_absent(self, key: str, value: Any, **kw: Any) -> bool:  # noqa: ANN401
        if self.down and self.down in key:
            raise ConnectionError("store down")
        if "schemaLocks" in key:
            self.lock_ttls.append(kw.get("ttl_seconds"))
        created = await super().create_config_if_absent(key, value, **kw)
        if self.pause is not None and "schemaLocks" in key and created:
            await self.pause.wait()
        return created


def _props(*given: dict) -> list:
    return contract.SchemaRequest.model_validate({"properties": [
        {"displayLabel": prop["name"].title(), **prop} for prop in given
    ]}).properties


def _by_name(answer: dict) -> dict:
    return {prop["name"]: prop for prop in answer["properties"]}


EVERY = (
    {"name": "region", "type": "STRING", "filterable": True, "facetable": True, "description": "Where"},
    {"name": "tags", "type": "STRING_LIST"},
    {"name": "tier", "type": "ENUM", "enumValues": [{"value": "gold", "label": "Gold"}, {"value": "silver"}]},
    {"name": "products", "type": "ENUM_LIST", "enumValues": [{"value": "a"}, {"value": "b"}]},
    {"name": "renewed", "type": "BOOL"},
    {"name": "seats", "type": "INT", "unit": "seats"},
    {"name": "score", "type": "FLOAT"},
    {"name": "signedOn", "type": "DATE"},
    {"name": "signedAt", "type": "DATETIME"},
    {"name": "term", "type": "DURATION", "aliases": ["length"]},
)


async def test_a_declared_set_is_answered_as_declared() -> None:
    schemas = schema.Schemas(_Config())
    assert await schemas.get(ORG, CONN) == {"schemaVersion": 0, "properties": []}

    answer = await schemas.declare(ORG, CONN, _props(*EVERY))

    assert (answer["schemaVersion"], answer["created"]) == (1, True)
    shown = _by_name(answer)
    assert {name: prop["type"] for name, prop in shown.items()} == {p["name"]: p["type"] for p in EVERY}
    assert shown["region"]["facetable"] and shown["region"]["filterable"] and shown["region"]["description"] == "Where"
    assert shown["tier"]["enumValues"] == [{"value": "gold", "label": "Gold"}, {"value": "silver", "label": "silver"}]
    assert shown["seats"]["unit"] == "seats"
    assert "unit" not in shown["term"] and shown["term"]["aliases"] == ["length"]
    assert await schemas.get(ORG, CONN) == {"schemaVersion": 1, "properties": answer["properties"]}
    assert await schemas.get(ORG, CONN, 1) == await schemas.get(ORG, CONN)
    assert await schemas.get(ORG, CONN, 2) is None


async def test_what_filters_read_of_each_type() -> None:
    config = _Config()
    await schema.Schemas(config).declare(ORG, CONN, _props(*EVERY))
    held = {d.field_id: d for d in await schema.Schemas(config)._catalog.load_scope(ORG, CONN)}

    assert {d.connector_name for d in held.values()} == {"CUSTOM SOURCE"}
    assert (held["tags"].type, held["tags"].cardinality) == (AttributeType.KEYWORD, Cardinality.MANY)
    assert (held["products"].type, held["products"].cardinality) == (AttributeType.ENUM, Cardinality.MANY)
    assert (held["signedOn"].type, held["signedOn"].semantic_label) == (AttributeType.DATE, "DATE")
    assert (held["signedAt"].type, held["signedAt"].semantic_label) == (AttributeType.DATE, "DATETIME")
    assert (held["term"].type, held["term"].semantic_label, held["term"].unit) == (AttributeType.NUMBER, "DURATION", "ms")
    assert (held["dueAt"].type, held["dueAt"].semantic_label) == (AttributeType.DATE, "DATETIME")
    assert held["labels"].cardinality is Cardinality.MANY
    assert held["kind"].effective_capabilities.facetable and held["kind"].label == "Kind"


async def test_an_unchanged_or_earlier_set_keeps_its_version_and_a_new_description_too() -> None:
    schemas = schema.Schemas(_Config())
    one, two = ({"name": "region", "type": "STRING"},), ({"name": "region", "type": "STRING"}, {"name": "seats", "type": "INT"})
    assert (await schemas.declare(ORG, CONN, _props(*one)))["schemaVersion"] == 1
    assert (await schemas.declare(ORG, CONN, _props(*two)))["schemaVersion"] == 2

    again = await schemas.declare(ORG, CONN, _props(*one))
    assert (again["schemaVersion"], again["created"]) == (1, False)
    reworded = await schemas.declare(ORG, CONN, _props({**one[0], "description": "Sales region", "aliases": ["area"]}))
    assert (reworded["schemaVersion"], reworded["created"]) == (1, False)
    assert _by_name(await schemas.get(ORG, CONN, 2))["region"]["description"] == "Sales region"


@pytest.mark.parametrize(("before", "after"), [
    ("STRING", "INT"), ("INT", "FLOAT"), ("INT", "DURATION"), ("DURATION", "INT"), ("DATE", "DATETIME"),
    ("DATETIME", "DATE"), ("STRING_LIST", "ENUM_LIST"), ("ENUM_LIST", "STRING_LIST"), ("ENUM", "STRING"),
])
async def test_a_type_cannot_change_also_after_the_name_was_left_out(before: str, after: str) -> None:
    def one(type_: str) -> dict:
        return {"name": "x", "type": type_, **({"enumValues": [{"value": "a"}]} if type_.startswith("ENUM") else {})}

    schemas = schema.Schemas(_Config())
    await schemas.declare(ORG, CONN, _props(one(before)))
    await schemas.declare(ORG, CONN, _props({"name": "other", "type": "BOOL"}))

    with pytest.raises((schema.Unchangeable, SchemaRuleError)):
        await schemas.declare(ORG, CONN, _props(one(after)))
    assert (await schemas.get(ORG, CONN))["schemaVersion"] == 2


async def test_a_request_cut_off_between_the_stores_leaves_no_version_and_is_repaired() -> None:
    config = _Config()
    schemas = schema.Schemas(config)
    config.down = "metadataSchemas/1"
    with pytest.raises(ConnectionError):
        await schemas.declare(ORG, CONN, _props({"name": "x", "type": "DATE"}))
    config.down = ""

    assert await schemas.fields(ORG, CONN, 1) is None  # an item naming it is refused
    # Nothing was answered, so the name is not bound to what the cut-off request said.
    answer = await schemas.declare(ORG, CONN, _props({"name": "x", "type": "DURATION"}))
    assert answer["schemaVersion"] == 1
    assert (await schemas.fields(ORG, CONN, 1)) == {"x": ("DURATION", EMPTY)}


async def test_the_writer_lock_expires_by_itself() -> None:
    """A process that dies while it holds the lock never releases it: the store has to."""
    config = _Config()
    await schema.Schemas(config).declare(ORG, CONN, _props({"name": "x", "type": "INT"}))
    assert config.lock_ttls == [60]


async def test_two_requests_at_once_lose_nothing_and_cannot_give_a_name_two_types() -> None:
    config = _Config()
    schemas = schema.Schemas(config)
    config.pause = asyncio.Event()
    first = asyncio.create_task(schemas.declare(ORG, CONN, _props({"name": "x", "type": "INT"})))
    await asyncio.sleep(0)
    with pytest.raises(schema.SchemaBusy):
        await schema.Schemas(config).declare(ORG, CONN, _props({"name": "x", "type": "STRING"}))
    config.pause.set()
    await first
    config.pause = None

    with pytest.raises(schema.Unchangeable):
        await schemas.declare(ORG, CONN, _props({"name": "x", "type": "STRING"}))
    await schemas.declare(ORG, CONN, _props({"name": "y", "type": "STRING"}))
    held = {d.field_id for d in await schemas._catalog.load_scope(ORG, CONN)}
    assert {"x", "y"} <= held


async def test_a_value_is_not_checked_without_the_whole_definition() -> None:
    config = _Config()
    schemas = schema.Schemas(config)
    await schemas.declare(ORG, CONN, _props({"name": "x", "type": "DURATION"}))

    config.down = "attributeCatalog"
    with pytest.raises((ConnectionError, CatalogUnreadable)):
        await schema.Schemas(config).fields(ORG, CONN, 1)
    config.down = ""
    await schema.Schemas(config)._catalog.save_scope(ORG, CONN, [])
    with pytest.raises(schema.SchemaUnreadable):
        await schema.Schemas(config).fields(ORG, CONN, 1)


async def test_two_sources_and_another_organization_keep_their_own() -> None:
    config = _Config()
    schemas = schema.Schemas(config)
    await schemas.declare(ORG, CONN, _props({"name": "x", "type": "INT"}))
    await schemas.declare(ORG, "conn-2", _props({"name": "x", "type": "STRING"}))

    assert await schemas.fields(ORG, CONN, 1) == {"x": ("INT", EMPTY)}
    assert await schemas.fields(ORG, "conn-2", 1) == {"x": ("STRING", EMPTY)}
    assert await schemas._catalog.load_scope("org-2", CONN) == ()
    with pytest.raises(Exception, match="(?i)org"):
        await schemas.fields("org-2", CONN, 1)

    assert await schemas.forget(ORG, CONN)
    assert await schemas.get(ORG, CONN) == {"schemaVersion": 0, "properties": []}
    assert await schemas._catalog.load_scope(ORG, CONN) == ()
    assert await schemas._coverage.load(ORG, CONN) == {}
    assert await schemas.fields(ORG, "conn-2", 1) == {"x": ("STRING", EMPTY)}


async def test_a_source_that_declared_nothing_still_gets_the_standard_filters() -> None:
    schemas = schema.Schemas(_Config())
    await schemas.ensure_standard(ORG, CONN)
    assert {"kind", "status", "dueAt"} <= {d.field_id for d in await schemas._catalog.load_scope(ORG, CONN)}
    assert await schemas.get(ORG, CONN) == {"schemaVersion": 0, "properties": []}


async def test_every_key_is_said_to_be_indexed_or_a_search_would_take_its_values_as_unknown() -> None:
    config = _Config()
    schemas = schema.Schemas(config)
    await schemas.ensure_standard(ORG, CONN)
    await schemas.declare(ORG, CONN, _props({"name": "x", "type": "INT"}))

    covered = await schemas._coverage.load(ORG, CONN)
    assert covered == dict.fromkeys((d.key for d in await schemas._catalog.load_scope(ORG, CONN)), "indexed")
    assert schema.key_of(CONN, "x") in covered and schema.key_of(CONN, "kind") in covered


async def test_warnings_are_advice() -> None:
    answer = await schema.Schemas(_Config()).declare(ORG, CONN, _props(
        {"name": "x", "type": "ENUM", "enumValues": [{"value": "a"}], "filterable": True}))
    assert [w["field"] for w in answer["warnings"]] == ["properties.0.description", "properties.0.enumValues"]


FIELDS = {
    "s": ("STRING", EMPTY), "sl": ("STRING_LIST", EMPTY), "e": ("ENUM", frozenset({"a"})),
    "el": ("ENUM_LIST", frozenset({"a", "b"})), "b": ("BOOL", EMPTY), "i": ("INT", EMPTY), "f": ("FLOAT", EMPTY),
    "d": ("DATE", EMPTY), "t": ("DATETIME", EMPTY), "p": ("DURATION", EMPTY),
}


@pytest.mark.parametrize(("name", "value", "stored"), [
    ("s", "  emea  ", "emea"), ("s", "x" * 1024, "x" * 1024), ("sl", [], []), ("sl", [" a "], ["a"]),
    ("e", "a", "a"), ("el", ["b", "a"], ["b", "a"]), ("b", False, False), ("i", 2**53 - 1, 2**53 - 1),
    ("i", -(2**53 - 1), -(2**53 - 1)), ("f", 3, 3), ("f", -1.5, -1.5), ("d", "1969-12-31", -86_400_000),
    ("t", "2026-06-30T10:00:00+05:30", 1_782_793_800_000), ("t", 0, 0), ("p", "PT90M", 5_400_000), ("p", 7, 7),
])
def test_a_value_that_fits(name: str, value: object, stored: object) -> None:
    assert schema.normalise_values(FIELDS, {name: value})[0] == {name: stored}


@pytest.mark.parametrize(("name", "value"), [
    ("s", ""), ("s", "   "), ("s", "x" * 1025), ("s", 1), ("sl", "a"), ("sl", ["a", ""]), ("sl", ["a"] * 65),
    ("e", "z"), ("e", ["a"]), ("el", ["a", "a"]), ("el", ["z"]), ("b", "yes"), ("b", 1), ("i", "5"), ("i", 5.0),
    ("i", True), ("i", 2**53), ("f", "1.5"), ("f", True), ("f", float("inf")), ("d", "2026-12-25T00:00:00Z"),
    ("d", 0), ("t", "2026-12-25"), ("p", "2 weeks"), ("p", -1), ("unknown", 1),
])
def test_a_value_that_does_not_fit_is_refused_with_its_name(name: str, value: object) -> None:
    with pytest.raises(schema.BadValue) as refused:
        schema.normalise_values(FIELDS, {name: value})
    assert refused.value.field == f"attributes.values.{name}"


def test_no_value_is_left_out_and_times_are_kept_as_sent() -> None:
    stored, sent = schema.normalise_values(FIELDS, {
        "s": None, "d": "2026-12-25", "t": "2026-06-30T10:00:00+05:30", "p": 5,
    })
    assert "s" not in stored and stored["t"] == 1_782_793_800_000 and stored["p"] == 5
    assert sent == {"d": "2026-12-25", "t": "2026-06-30T10:00:00+05:30"}
    assert schema.as_sent(stored, sent) == {"d": "2026-12-25", "t": "2026-06-30T10:00:00+05:30", "p": 5}


def test_standard_times_become_numbers() -> None:
    fields = schema.normalise_standard({"status": "open", "dueAt": "2026-06-30T10:00:00+05:30"})
    assert fields == {"status": "open", "dueAt": 1_782_793_800_000, "sent": {"dueAt": "2026-06-30T10:00:00+05:30"}}
    assert schema.normalise_standard({"status": "open"}) == {"status": "open"}


def test_what_filters_read_of_an_item() -> None:
    key = schema.key_of
    assert schema.source_attributes(CONN, None, None, None) == {key(CONN, "kind"): "item"}
    assert schema.source_attributes(
        CONN, "contract", {"values": {"seats": 0, "tags": [], "region": None}},
        {"status": "open", "labels": [], "dueAt": 5, "sent": {"dueAt": "x"}},
    ) == {key(CONN, "kind"): "contract", key(CONN, "status"): "open", key(CONN, "dueAt"): 5, key(CONN, "seats"): 0}


@pytest.mark.parametrize("name", ["title", "orgId", "connectorId", "metadata", "recordId"])
async def test_the_search_index_s_own_names_are_a_source_s_to_use(name: str) -> None:
    schemas = schema.Schemas(_Config())

    answer = await schemas.declare(ORG, CONN, _props({"name": name, "type": "STRING"}))

    assert [prop["name"] for prop in answer["properties"]] == [name]
    assert await schemas.fields(ORG, CONN, 1) == {name: ("STRING", EMPTY)}


async def test_flags_and_option_labels_make_no_version_and_a_new_option_does() -> None:
    schemas = schema.Schemas(_Config())
    tier = {"name": "tier", "type": "ENUM", "enumValues": [{"value": "gold"}]}
    await schemas.declare(ORG, CONN, _props(tier))

    relabelled = await schemas.declare(ORG, CONN, _props({
        **tier, "filterable": True, "facetable": True, "retrievable": True,
        "enumValues": [{"value": "gold", "label": "Gold"}],
    }))
    assert relabelled["schemaVersion"] == 1 and relabelled["properties"][0]["facetable"]
    wider = {**tier, "enumValues": [{"value": "gold"}, {"value": "silver"}]}
    assert (await schemas.declare(ORG, CONN, _props(wider)))["schemaVersion"] == 2


@pytest.mark.parametrize(("changed", "field"), [
    ({"name": "sEats", "type": "INT", "unit": "users"}, "properties.0.name"),
    ({"name": "seats", "type": "INT", "unit": "licences"}, "properties.0.unit"),
    ({"name": "seats", "type": "INT"}, "properties.0.unit"),
])
async def test_a_name_s_case_and_a_unit_stay(changed: dict, field: str) -> None:
    schemas = schema.Schemas(_Config())
    await schemas.declare(ORG, CONN, _props({"name": "seats", "type": "INT", "unit": "users"}))

    with pytest.raises(schema.Unchangeable) as refused:
        await schemas.declare(ORG, CONN, _props(changed))
    assert refused.value.field == field


def test_the_standard_fields_and_their_labels_are_the_published_reserved_list() -> None:
    """A name added here later must not take over an attribute a source already declared under it: the refusal in
    the contract then has to let such a source keep declaring it, and ``source_attributes`` leave its value alone."""
    assert contract.STANDARD_LABELS == tuple(label for _, _, label, _ in schema._STANDARD)
    assert {name for name, _, _, _ in schema._STANDARD} == {
        "kind", "status", "state", "priority", "itemType", "labels", "components", "releases", "iterations",
        "milestone", "organization", "path", "points", "progress", "health", "amount", "outcome", "startAt",
        "dueAt", "resolvedAt", "closeAt",
    }


@pytest.mark.parametrize("kind", ["ENUM", "ENUM_LIST"])
async def test_a_removed_option_stays_valid_for_the_version_that_had_it(kind: str) -> None:
    config = _Config()
    schemas = schema.Schemas(config)
    both = {"name": "tiers", "type": kind,
            "enumValues": [{"value": "gold", "label": "Gold"}, {"value": "old", "label": "Old one"}]}
    await schemas.declare(ORG, CONN, _props(both))
    value = ["old"] if kind == "ENUM_LIST" else "old"

    second = await schemas.declare(ORG, CONN, _props({**both, "enumValues": both["enumValues"][:1]}))

    assert (second["schemaVersion"], second["created"]) == (2, True)
    assert _by_name(second)["tiers"]["type"] == kind
    assert [o["value"] for o in _by_name(second)["tiers"]["enumValues"]] == ["gold"]
    first = await schemas.get(ORG, CONN, 1)
    assert {o["value"]: o["label"] for o in _by_name(first)["tiers"]["enumValues"]} == {"gold": "Gold", "old": "Old one"}
    stored, _ = schema.normalise_values(await schemas.fields(ORG, CONN, 1), {"tiers": value})
    assert stored == {"tiers": value}
    with pytest.raises(schema.BadValue):
        schema.normalise_values(await schemas.fields(ORG, CONN, 2), {"tiers": value})
    # A search still names it: items hold it.
    definition = next(d for d in await schemas._catalog.load_scope(ORG, CONN) if d.field_id == "tiers")
    assert dict(definition.enum_values)["old"] == "Old one"


class _Stalls(_Config):
    """Holds the first write of a key containing ``at`` until ``go``: a writer the config store keeps waiting."""

    def __init__(self, at: str) -> None:
        super().__init__()
        self.at = ""
        self.where = at
        self.waiting = asyncio.Event()
        self.go = asyncio.Event()

    async def create_config_if_absent(self, key: str, value: Any, **kw: Any) -> bool:  # noqa: ANN401
        if self.at and self.at in key:
            self.at = ""
            self.waiting.set()
            await self.go.wait()
        return await super().create_config_if_absent(key, value, **kw)


@pytest.mark.parametrize("stalled_at", ["attributeCatalog", "/metadataSchemas/"])
async def test_a_writer_that_outlives_its_lock_does_not_undo_a_newer_one(stalled_at: str) -> None:
    config = _Stalls(stalled_at)
    await schema.Schemas(config).declare(ORG, CONN, _props({"name": "one", "type": "STRING"}))
    config.at = config.where
    slow = asyncio.create_task(schema.Schemas(config).declare(ORG, CONN, _props(
        {"name": "one", "type": "STRING"}, {"name": "slow", "type": "STRING"})))
    await config.waiting.wait()
    await config.delete_config(f"{schema.LOCK_DIRECTORY}{ORG}/{CONN}")  # its time is up
    newer = (({"name": "one", "type": "STRING"}, {"name": "two", "type": "STRING"}))
    second = await schema.Schemas(config).declare(ORG, CONN, _props(*newer))
    config.go.set()

    with pytest.raises(schema.SchemaBusy):
        await slow

    held = schema.Schemas(config)
    assert set(_by_name(await held.get(ORG, CONN, second["schemaVersion"]))) == {"one", "two"}
    assert (await held.declare(ORG, CONN, _props(*newer)))["schemaVersion"] == second["schemaVersion"]
    again = await held.declare(ORG, CONN, _props({"name": "slow", "type": "STRING"}))
    assert set(_by_name(again)) == {"slow"}


async def test_a_name_a_version_holds_without_a_definition_can_be_declared_again() -> None:
    schemas = schema.Schemas(_Config())
    await schemas.declare(ORG, CONN, _props({"name": "lost", "type": "INT"}))
    await schemas._catalog.save_scope(ORG, CONN, [])
    with pytest.raises(schema.Unchangeable):
        await schemas.declare(ORG, CONN, _props({"name": "lost", "type": "STRING"}))

    await schemas.declare(ORG, CONN, _props({"name": "lost", "type": "INT"}))

    assert await schemas.fields(ORG, CONN, 1) == {"lost": ("INT", EMPTY)}


@pytest.mark.parametrize(("limit", "given", "field"), [
    ("_MAX_NAMES", {"name": "third", "type": "STRING"}, "properties.0.name"),
    ("_MAX_OPTIONS", {"name": "one", "type": "ENUM", "enumValues": [{"value": "c"}]}, "properties.0.enumValues"),
])
async def test_what_a_source_declares_over_time_is_limited(
    monkeypatch: pytest.MonkeyPatch, limit: str, given: dict, field: str,
) -> None:
    monkeypatch.setattr(schema, limit, 2)
    schemas = schema.Schemas(_Config())
    one = {"name": "one", "type": "ENUM", "enumValues": [{"value": "a"}, {"value": "b"}]}
    two = {"name": "two", "type": "STRING"}
    await schemas.declare(ORG, CONN, _props(one, two))
    before = await schemas._catalog.load_scope(ORG, CONN)

    with pytest.raises(schema.Unchangeable) as refused:
        await schemas.declare(ORG, CONN, _props(given))

    assert refused.value.field == field
    assert await schemas._catalog.load_scope(ORG, CONN) == before
    assert (await schemas.declare(ORG, CONN, _props(one, two)))["schemaVersion"] == 1


async def test_at_the_version_limit_the_refusal_is_final_and_nothing_is_saved(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(record_schemas, "MAX_SCHEMA_VERSIONS", 2)
    schemas = schema.Schemas(_Config())
    await schemas.declare(ORG, CONN, _props({"name": "one", "type": "STRING"}))
    await schemas.declare(ORG, CONN, _props({"name": "two", "type": "STRING"}))
    before = await schemas._catalog.load_scope(ORG, CONN)

    with pytest.raises(schema.Unchangeable) as refused:
        await schemas.declare(ORG, CONN, _props({"name": "three", "type": "STRING"}))

    assert refused.value.field == "properties"
    assert await schemas._catalog.load_scope(ORG, CONN) == before
    assert (await schemas.declare(ORG, CONN, _props({"name": "one", "type": "STRING"})))["schemaVersion"] == 1


class _Killed(BaseException):
    """The process is gone: nothing after this is written, not even by ``finally``."""


class _Dies(_Config):
    """Takes ``writes`` writes, then none until ``writes`` is None again."""

    def __init__(self) -> None:
        super().__init__()
        self.writes: int | None = None

    def _write(self) -> None:
        if self.writes is None:
            return
        if not self.writes:
            raise _Killed
        self.writes -= 1

    async def create_config_if_absent(self, key: str, value: Any, **kw: Any) -> bool:  # noqa: ANN401
        self._write()
        return await super().create_config_if_absent(key, value, **kw)

    async def compare_and_set_config(self, *a: Any, **kw: Any) -> bool:  # noqa: ANN401
        self._write()
        return await super().compare_and_set_config(*a, **kw)

    async def update_config(self, *a: Any, **kw: Any) -> bool:  # noqa: ANN401
        self._write()
        return await super().update_config(*a, **kw)

    async def set_config(self, *a: Any, **kw: Any) -> bool:  # noqa: ANN401
        self._write()
        return await super().set_config(*a, **kw)

    async def delete_config(self, *a: Any, **kw: Any) -> bool:  # noqa: ANN401
        self._write()
        return await super().delete_config(*a, **kw)


@pytest.mark.parametrize("before", [(), ({"name": "one", "type": "STRING"},)], ids=["first", "later"])
async def test_a_declaration_killed_between_any_two_writes_binds_no_name_it_did_not_finish(before: tuple) -> None:
    asked = {"name": "x", "type": "ENUM", "enumValues": [{"value": "a"}]}
    other = {"name": "x", "type": "INT"}
    finished = unfinished = 0
    for writes in range(100):
        config = _Dies()
        schemas = schema.Schemas(config)
        if before:
            await schemas.declare(ORG, CONN, _props(*before))
        config.writes = writes
        try:
            await schemas.declare(ORG, CONN, _props(*before, asked))
        except _Killed:
            pass
        else:
            break
        config.writes = None
        await config.delete_config(f"{schema.LOCK_DIRECTORY}{ORG}/{CONN}")  # its time is up
        again = schema.Schemas(config)
        if len(await again._registry.versions(ORG, CONN)) > len(before):
            finished += 1
            with pytest.raises(schema.Unchangeable) as refused:
                await again.declare(ORG, CONN, _props(*before, other))
            assert refused.value.field == f"properties.{len(before)}.type", writes
            continue
        unfinished += 1
        answer = await again.declare(ORG, CONN, _props(*before, other))
        assert _by_name(answer)["x"]["type"] == "INT", writes
        assert (await again.fields(ORG, CONN, answer["schemaVersion"]))["x"] == ("INT", EMPTY), writes
    else:
        pytest.fail("the declaration never finished")
    assert finished and unfinished
