"""What the record controller publishes: the stats section, the load signal's ``records`` part and the gauges."""
from __future__ import annotations

import copy
import json
from pathlib import Path

import jsonschema
import pytest

from app.services.resource_governor import explain
from app.services.resource_governor.explain import _RULE_REASON, brake_reason, project
from app.services.resource_governor.record_concurrency import REASONS
from app.plugins.telemetry import ops_exporter as ox

SCHEMA = json.loads((Path(explain.__file__).parent / "load_signal_v1.schema.json").read_text())
# A hold or a growth is not a brake: the pool is below its ceiling for no pressure reason.
NOT_A_BRAKE = frozenset({
    "start", "grow", "holdoff", "cooldown", "grow_hold", "cluster_lease", "draining", "supply", "ceiling", "landing", "rate_bound",
    "at_target", "window", "split_keys", "missing", "unknown", "unobserved",
})
CUTS = REASONS - NOT_A_BRAKE


def _stats(**records) -> dict:
    base = {"mode": "adaptive", "leadSeconds": 12.5, "pools": {
        "index_heavy": {"limit": 6, "reason": "grow"}, "index_light": {"limit": 20, "reason": "mem_soft"}}}
    base.update(records)
    return {"worker_count": 1, "records": base}


def test_every_record_reason_is_either_a_hold_or_maps_to_an_operator_reason() -> None:
    for reason in sorted(CUTS):
        assert reason in _RULE_REASON, f"{reason} escapes the operator reasons"
    for reason in REASONS:
        assert brake_reason(reason).value in ox._RECORD_REASONS, reason


def test_the_signal_carries_the_records_part_and_validates() -> None:
    body = project(_stats())
    jsonschema.validate(body, SCHEMA)
    assert body["records"]["limit"] == 26
    assert body["records"]["reason"] == "memory_soft"  # the wider pool's reason, as an operator reason
    assert body["records"]["pools"]["index_heavy"] == {"limit": 6, "reason": "ramping"}
    assert body["records"]["leadSeconds"] == 12.5


def test_a_governor_without_the_section_publishes_none() -> None:
    body = project({"worker_count": 1})
    assert "records" not in body
    jsonschema.validate(body, SCHEMA)
    for broken in ({}, {"pools": {}}, {"pools": {"index_light": {"limit": "x"}}}, {"pools": {"heavy_parse": {"limit": 3}}}):
        assert "records" not in project({"records": broken})


def test_a_previous_build_reads_what_this_build_writes() -> None:
    """A reader written before ``records`` existed picks the keys it knows and ignores the rest; and what an old publisher writes
    (no ``records``) is still a valid signal."""
    old_keys = explain.SIGNAL_KEYS - {"records"}
    new = project(_stats())
    old_publisher = {k: v for k, v in new.items() if k != "records"}
    seen_by_old = {k: v for k, v in new.items() if k in old_keys}
    assert seen_by_old == old_publisher
    jsonschema.validate(old_publisher, SCHEMA)
    assert "records" in SCHEMA["properties"] and "records" not in SCHEMA["required"]


def test_the_schema_refuses_a_records_part_of_the_wrong_shape() -> None:
    body = project(_stats())
    for bad in ({"limit": "many"}, {"extra": 1}, {"pools": {"heavy_parse": {"limit": 1}}}, {"reason": "invented"}):
        broken = copy.deepcopy(body)
        broken["records"] = {**broken["records"], **bad}
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(broken, SCHEMA)


def test_the_gauges_follow_the_signal() -> None:
    metrics = ox.derive_metrics("indexing", project(_stats()))
    limits = {tuple(labels): v for labels, v in metrics["pipeshub_governor_record_limit"]}
    assert limits == {("indexing", "index_heavy"): 6.0, ("indexing", "index_light"): 20.0}
    reasons = {tuple(labels): v for labels, v in metrics["pipeshub_governor_record_limit_reason"]}
    assert reasons[("indexing", "index_light", "memory_soft")] == 1.0
    assert sum(v for (_, pool, _), v in reasons.items() if pool == "index_light") == 1.0
    assert {r for (_, _, r) in reasons} <= ox._RECORD_REASONS
    assert metrics["pipeshub_governor_record_lead_seconds"] == [[["indexing"], 12.5]]


def test_without_records_there_are_no_record_gauges() -> None:
    metrics = ox.derive_metrics("indexing", project({"worker_count": 1}))
    assert not [n for n in metrics if n.startswith("pipeshub_governor_record")]
