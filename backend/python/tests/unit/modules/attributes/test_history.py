"""The history document's one merge function, its rewrites, who reads it, and the write loop over a store."""

from __future__ import annotations

import asyncio
import itertools
import json
import random
import zlib
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.modules.attributes import history
from app.modules.attributes.claims import DERIVE_EPOCH, DERIVED_FROM
from app.modules.attributes.history import (
    ERASED,
    HistoryWriteConflict,
    apply_history_change,
    covered_events,
    derive_is_current,
    erase_people,
    merge,
    merge_histories,
    readable,
    remove_keys,
)

UNKNOWN = object()


def ev(src: str, at: int, k: str = "status", f: Any = "1", t: Any = "2", by: Any = "u:a1", o: str = "source") -> dict[str, Any]:  # noqa: ANN401
    return {"k": k, "f": f, "t": t, "at": at, "by": by, "src": src, "o": o}


def test_union_by_src_sorted_by_time_then_src() -> None:
    doc = merge(None, [ev("b", 5), ev("a", 5), ev("c", 1)])
    assert [e["src"] for e in doc["events"]] == ["c", "a", "b"]
    assert merge(doc, [ev("a", 5)]) == doc


def test_a_malformed_event_is_refused() -> None:
    for bad in ({"k": "s", "at": 1}, {"src": "x", "at": 1}, {"src": "x", "k": "s", "at": "1"}, {**ev("x", 1), "o": "guess"}):
        with pytest.raises(ValueError):
            merge(None, [bad])


def test_coverage_earliest_start_wins_and_source_restarts_observed() -> None:
    doc = merge(None, cov={"status": {"from": 50, "o": "source"}})
    assert merge(doc, cov={"status": {"from": 10, "o": "source"}})["cov"]["status"]["from"] == 10
    assert merge(doc, cov={"status": {"from": 90, "o": "source"}})["cov"]["status"]["from"] == 50
    observed = merge(None, cov={"label": {"from": 10, "o": "observed"}})
    assert merge(observed, cov={"label": {"from": 70, "o": "source"}})["cov"]["label"] == {"from": 70, "o": "source"}
    assert merge(merge(observed, cov={"label": {"from": 70, "o": "source"}}), cov={"label": {"from": 5, "o": "observed"}})["cov"]["label"] == {
        "from": 70, "o": "source"}


def test_captured_through_only_moves_forward() -> None:
    doc = merge(None, through=10)
    assert merge(doc, through=5)["capturedThrough"] == 10
    assert merge(doc, through=15)["capturedThrough"] == 15


def test_an_erased_copy_of_an_event_wins_in_either_order() -> None:
    raw = ev("h1:status:0", 10, by="u:alice", f="u:alice")
    erased = {**raw, "by": ERASED, "f": ERASED}
    assert merge(merge(None, [raw]), [erased]) == merge(merge(None, [erased]), [raw])
    got = merge(merge(None, [erased]), [raw])["events"][0]
    assert got["by"] == ERASED and got["f"] == ERASED


def test_a_back_fill_page_read_before_an_erasure_cannot_bring_the_id_back() -> None:
    doc = merge(None, [ev("1", 1, by="u:alice"), ev("2", 2, by="u:bob")])
    doc = erase_people(doc, ["alice"])
    doc = merge(doc, [ev("1", 1, by="u:alice")])
    assert [e["by"] for e in doc["events"]] == [ERASED, "u:bob"]


def test_erase_people_rewrites_actor_and_values_and_keeps_times() -> None:
    doc = merge(None, [ev("1", 1, k="assignee", f="u:alice", t="u:bob", by="u:alice"), ev("2", 2, k="labels", f=["u:alice", "x"], t=[], by=None)])
    out = erase_people(doc, ["alice"])
    assert out["events"][0] == {**doc["events"][0], "f": ERASED, "by": ERASED}
    assert out["events"][1]["f"] == [ERASED, "x"]
    assert [e["at"] for e in out["events"]] == [1, 2]


def test_remove_keys_drops_events_and_coverage() -> None:
    doc = merge(None, [ev("1", 1, k="a"), ev("2", 2, k="b")], cov={"a": {"from": 0}, "b": {"from": 0}})
    out = remove_keys(doc, ["a"])
    assert [e["k"] for e in out["events"]] == ["b"] and set(out["cov"]) == {"b"}


def test_the_event_ceiling_cuts_the_oldest_and_moves_coverage(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(history, "MAX_HISTORY_EVENTS", 3)
    doc = merge(None, [ev(str(i), i) for i in range(5)], cov={"status": {"from": 0}})
    assert [e["at"] for e in doc["events"]] == [2, 3, 4]
    assert doc["cov"]["status"]["from"] == 2
    # a replay of the cut events does not grow them back, and the coverage stays moved
    assert merge(doc, [ev(str(i), i) for i in range(5)], cov={"status": {"from": 0}}) == doc


def test_the_byte_ceiling_holds() -> None:
    events = [ev(f"s{i:05d}", i, f="x" * 200, t="y" * 200) for i in range(1_000)]
    doc = merge(None, events, cov={"status": {"from": 0}})
    assert history.size(doc) <= history.MAX_HISTORY_BYTES
    assert len(doc["events"]) < 1_000
    assert doc["cov"]["status"]["from"] > doc["events"][0]["at"] - 1
    assert all(e["at"] >= doc["cov"]["status"]["from"] for e in doc["events"])


def test_the_count_ceiling_is_two_thousand() -> None:
    doc = merge(None, [ev(f"{i:05d}", i, f=None, t=None, by=None) for i in range(2_500)])
    assert len(doc["events"]) == 2_000 and doc["events"][0]["at"] == 500


def test_covered_events_are_only_those_inside_coverage() -> None:
    doc = merge(None, [ev("1", 1), ev("2", 5)], cov={"status": {"from": 3}})
    assert [e["src"] for e in covered_events(doc, "status")] == ["2"]
    assert covered_events(doc, "priority") == []


_events = st.lists(
    st.builds(lambda src, at, k, by, erased: ev(src, at, k=k, by=ERASED if erased else by),
              st.sampled_from([f"s{i}" for i in range(12)]), st.integers(0, 20), st.sampled_from(["a", "b"]),
              st.sampled_from(["u:x", "u:y", None]), st.booleans()),
    max_size=25,
)


def _canonical(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    # a source never gives two different events one src; the erased copy is the only allowed difference
    first: dict[str, dict[str, Any]] = {}
    for e in events:
        first.setdefault(e["src"], {k: v for k, v in e.items() if k != "by"})
    return [{**first[e["src"]], "by": e["by"]} for e in events]


@settings(max_examples=150, deadline=None)
@given(_events, st.integers(1, 4), st.integers(2, 30), st.randoms(use_true_random=False))
def test_any_order_and_any_replay_give_the_same_document(raw: list[dict], parts: int, ceiling: int, rnd: Any) -> None:  # noqa: ANN401
    events = _canonical(raw)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(history, "MAX_HISTORY_EVENTS", ceiling)
        batches = [events[i::parts] for i in range(parts)]
        covs = [{"a": {"from": i}} for i in range(parts)]
        reference = None
        for order in itertools.islice(itertools.permutations(range(parts)), 6):
            doc = None
            for i in order:
                doc = merge(doc, batches[i], covs[i], through=i)
            replayed = merge(doc, batches[rnd.randrange(parts)], covs[0], through=0)
            assert replayed == doc
            if reference is None:
                reference = doc
            assert doc == reference
        assert reference == merge(None, events, {"a": {"from": 0}}, through=parts - 1)


def _status_since(doc: dict, created: int) -> Any:  # noqa: ANN401
    """A last-event key: exact when a covered event exists, or there is none and coverage starts at creation."""
    covered = covered_events(doc, "status")
    if covered:
        return covered[-1]["at"]
    entry = doc["cov"].get("status")
    return created if entry and entry["from"] <= created else UNKNOWN


def _status_changes(doc: dict, created: int) -> Any:  # noqa: ANN401
    """A whole-history key: exact only when coverage starts at creation."""
    entry = doc["cov"].get("status")
    return len(covered_events(doc, "status")) if entry and entry["from"] <= created else UNKNOWN


@settings(max_examples=60, deadline=None)
@given(st.lists(st.integers(1, 100), min_size=1, max_size=30, unique=True))
def test_a_cut_never_changes_a_derived_value_it_may_only_make_it_unknown(times: list[int]) -> None:
    created = 0
    events = [ev(f"s{t:04d}", t, k="status" if t % 3 else "other") for t in sorted(times)]
    full = merge(None, events, {"status": {"from": created}, "other": {"from": created}})
    exact = {f: f(full, created) for f in (_status_since, _status_changes)}
    for keep in range(len(events) + 1):
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(history, "MAX_HISTORY_EVENTS", keep)
            cut = merge(None, events, {"status": {"from": created}, "other": {"from": created}})
        for f, value in exact.items():
            got = f(cut, created)
            assert got is UNKNOWN or got == value, (f.__name__, keep)


def test_readable_is_fail_closed_and_filters_keys_and_actor(monkeypatch: pytest.MonkeyPatch) -> None:
    doc = merge(None, [ev("1", 1, k="status", by="u:agent"), ev("2", 2, k="secret")], cov={"status": {"from": 0}, "secret": {"from": 0}})
    assert readable(doc, connector="ZENDESK", principal_class="requester", readable_keys={"status"}) == history.empty()
    assert readable(doc, connector="NEW_SOURCE", principal_class="agent", readable_keys={"status"}) == history.empty()
    agent = readable(doc, connector="ZENDESK", principal_class="agent", readable_keys={"status"})
    assert [e["k"] for e in agent["events"]] == ["status"] and agent["events"][0]["by"] == "u:agent" and set(agent["cov"]) == {"status"}
    monkeypatch.setitem(history.HISTORY_AUDIENCE, "X", history.HistoryAudience(frozenset({"viewer"}), frozenset()))
    assert readable(doc, connector="X", principal_class="viewer", readable_keys={"status"})["events"][0]["by"] is None
    assert readable(doc, connector="DRIVE", principal_class="reader", readable_keys={"status"}) == history.empty()


def test_the_derive_guard_compares_the_pair() -> None:
    assert not derive_is_current({}, 1, 1)
    assert derive_is_current({DERIVE_EPOCH: 2, DERIVED_FROM: 5}, 2, 5)
    assert derive_is_current({DERIVE_EPOCH: 2, DERIVED_FROM: 5}, 1, 9)
    assert not derive_is_current({DERIVE_EPOCH: 2, DERIVED_FROM: 5}, 3, 1)
    assert not derive_is_current({DERIVE_EPOCH: 2, DERIVED_FROM: 5}, 2, 6)


class FakeHistoryStore:
    """Compare-and-set on hrev, as each store does; ``gone`` records refuse every write; ``race`` writes once behind the caller."""

    def __init__(self) -> None:
        self.docs: dict[str, tuple[dict, int]] = {}
        self.gone: set[str] = set()
        self.race: dict[str, dict] = {}

    async def transaction_memory_cap(self) -> int:
        return 0

    async def read_record_histories(self, org_id: str, ids: list[str], *, max_bytes: int) -> tuple[dict, list[str]]:
        return {i: {"connectorId": "c", "doc": json.loads(json.dumps(d)), "hrev": h} for i in ids if (x := self.docs.get(i)) for d, h in [x]}, []

    async def cas_record_histories(self, org_id: str, rows: list) -> list[str]:
        out = []
        for record_id, _, doc, expected in rows:
            if record_id in self.race:
                self.docs[record_id] = (self.race.pop(record_id), self.docs.get(record_id, ({}, 0))[1] + 1)
            held = self.docs.get(record_id)
            if record_id in self.gone or (held[1] if held else None) != expected:
                continue
            self.docs[record_id] = (doc, (held[1] if held else 0) + 1)
            out.append(record_id)
        return out


async def test_apply_change_retries_a_refused_write_on_the_new_document() -> None:
    store = FakeHistoryStore()
    store.race["r1"] = merge(None, [ev("other", 1)])
    out = await apply_history_change(store, "o", {"r1": "c"}, lambda _r, d: merge(d, [ev("mine", 2)]), writer="t")
    assert out.written == ["r1"] and out.cas_retries == 1
    assert [e["src"] for e in store.docs["r1"][0]["events"]] == ["other", "mine"]


async def test_apply_change_reports_a_record_that_is_gone() -> None:
    store = FakeHistoryStore()
    store.gone.add("r1")
    out = await apply_history_change(store, "o", {"r1": "c"}, lambda _r, d: merge(d, [ev("x", 1)]), writer="t")
    assert out.missing == ["r1"] and out.written == []


async def test_apply_change_writes_nothing_when_nothing_changes() -> None:
    store = FakeHistoryStore()
    await apply_history_change(store, "o", {"r1": "c"}, lambda _r, d: merge(d, [ev("x", 1)]), writer="t")
    out = await apply_history_change(store, "o", {"r1": "c"}, lambda _r, d: merge(d, [ev("x", 1)]), writer="t")
    assert out.unchanged == ["r1"] and store.docs["r1"][1] == 1


async def test_apply_change_gives_up_after_the_retries() -> None:
    class Busy(FakeHistoryStore):
        async def cas_record_histories(self, org_id: str, rows: list) -> list[str]:
            for record_id, *_ in rows:
                self.docs[record_id] = (merge(None, [ev(f"n{self.docs.get(record_id, ({}, 0))[1]}", 1)]),
                                        self.docs.get(record_id, ({}, 0))[1] + 1)
            return []

    with pytest.raises(HistoryWriteConflict):
        await apply_history_change(Busy(), "o", {"r1": "c"}, lambda _r, d: merge(d, [ev("x", 9)]), writer="t")


async def test_a_refused_round_waits_a_bounded_jittered_backoff_before_reading_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """Writers refused together and retried at once read and write again in step; under load one lost 200 rounds in a row."""
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    monkeypatch.setattr(random, "uniform", lambda lo, hi: hi)

    class Busy(FakeHistoryStore):
        async def cas_record_histories(self, org_id: str, rows: list) -> list[str]:
            for record_id, *_ in rows:
                self.docs[record_id] = (merge(None, [ev(f"n{self.docs.get(record_id, ({}, 0))[1]}", 1)]),
                                        self.docs.get(record_id, ({}, 0))[1] + 1)
            return []

    with pytest.raises(HistoryWriteConflict):
        await apply_history_change(Busy(), "o", {"r1": "c"}, lambda _r, d: merge(d, [ev("x", 9)]), writer="t")
    assert len(waits) == history.claims.MAX_CAS_RETRIES, "one wait before each retry round"
    assert waits == sorted(waits) and waits[0] > 0 and max(waits) <= 0.25 and sum(waits) < 1.0


def test_the_backoff_is_full_jitter_from_zero() -> None:
    for attempt in range(1, 12):
        for _ in range(50):
            assert 0 <= history.cas_backoff(attempt) <= min(history.CAS_BACKOFF_CAP_S, history.CAS_BACKOFF_BASE_S * 2 ** (attempt - 1))


async def test_a_first_round_does_not_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    out = await apply_history_change(FakeHistoryStore(), "o", {"r1": "c"}, lambda _r, d: merge(d, [ev("x", 1)]), writer="t")
    assert out.written == ["r1"] and waits == []


async def test_capture_writes_nothing_while_its_switch_is_off() -> None:
    store = FakeHistoryStore()
    assert history.HISTORY_CAPTURE is False
    out = await merge_histories(store, "o", {"r1": ("c", [ev("1", 1)], None, 5)}, writer="t")
    assert out.unchanged == ["r1"] and store.docs == {}


async def test_capture_writes_when_its_switch_is_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(history, "HISTORY_CAPTURE", True)
    store = FakeHistoryStore()
    out = await merge_histories(store, "o", {"r1": ("c", [ev("1", 1)], {"status": {"from": 0}}, 5)}, writer="t")
    assert out.written == ["r1"] and store.docs["r1"][0]["capturedThrough"] == 5


async def test_a_large_read_is_paged_by_ids() -> None:
    seen: list[int] = []

    class Paged(FakeHistoryStore):
        async def read_record_histories(self, org_id: str, ids: list[str], *, max_bytes: int) -> tuple[dict, list[str]]:
            seen.append(len(ids))
            return await super().read_record_histories(org_id, ids, max_bytes=max_bytes)

    await history.read_histories(Paged(), "o", [f"r{i}" for i in range(2_500)])
    assert seen == [1_000, 1_000, 500]


@settings(max_examples=100, deadline=None)
@given(_events, st.integers(0, 50), st.integers(1, 2**40))
def test_neo4j_bytes_hold_the_document_and_its_revision(raw: list[dict], through: int, hrev: int) -> None:
    from app.services.graph_db import record_history

    doc = merge(None, _canonical(raw), {"a": {"from": 0}}, through)
    stored = record_history.neo4j_bytes(history.encode(doc), hrev)
    assert stored[0] in (0, 1)
    assert record_history.from_neo4j_bytes(stored) == (doc, hrev)


def test_neo4j_bytes_compress_a_document_when_that_is_smaller_and_keep_a_tiny_one_raw() -> None:
    from app.services.graph_db import record_history

    big = history.encode(merge(None, [ev(f"s{i}", i) for i in range(200)]))
    stored = record_history.neo4j_bytes(big, 1)
    assert stored[0] == 1 and len(stored) < len(big.encode()) / 3
    assert record_history.neo4j_bytes("{}", 2) == b"\x00" + (2).to_bytes(8, "big") + b"{}"
    with pytest.raises(ValueError):
        record_history.from_neo4j_bytes(b"\x07" + (1).to_bytes(8, "big") + b"{}")


def test_cut_events_stay_dropped_after_the_document_shrinks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(history, "MAX_HISTORY_EVENTS", 3)
    events = [ev(str(i), i, k="a" if i < 3 else "b") for i in range(6)]
    doc = merge(None, events, cov={"a": {"from": 0}, "b": {"from": 0}})
    assert [e["src"] for e in doc["events"]] == ["3", "4", "5"]
    # key b leaves the capture rule: the document has room again, and a replay of a's cut events must not refill it
    shrunk = remove_keys(doc, ["b"])
    assert merge(shrunk, events[:3], cov={"a": {"from": 0}}) == shrunk


def _hbin(form: int, revision: int, payload: bytes) -> bytes:
    return bytes([form]) + revision.to_bytes(8, "big") + payload


@pytest.mark.parametrize(("stored", "form"), [
    (b"", "truncated"),
    (b"\x00\x00\x00", "truncated"),
    (b"\x00" + (1).to_bytes(8, "big")[:7], "truncated"),
    (_hbin(0, 0, b"{}"), "bad_revision"),
    (_hbin(1, 0, zlib.compress(b"{}")), "bad_revision"),
    (_hbin(1, 1, b"not zlib"), "bad_payload"),
    (_hbin(1, 1, zlib.compress(b'{"events": [')[:-3]), "bad_payload"),
    (_hbin(0, 1, b"\xff\xfe"), "bad_payload"),
    (_hbin(0, 1, b"{not json"), "bad_payload"),
    (_hbin(0, 1, b"[1, 2]"), "bad_payload"),
    (_hbin(1, 1, zlib.compress(b'"text"')), "bad_payload"),
    (_hbin(0, 1, b""), "bad_payload"),
    (_hbin(2, 1, b"{}"), "unknown_format_byte"),
    (_hbin(255, 1, b"{}"), "unknown_format_byte"),
], ids=["empty", "short", "header_cut", "revision_0_raw", "revision_0_zlib", "zlib_garbage", "zlib_truncated", "not_utf8",
        "not_json", "json_array", "json_string", "no_payload", "format_2", "format_255"])
def test_every_hbin_that_does_not_decode_is_the_typed_error_with_its_form(stored: bytes, form: str) -> None:
    from app.services.graph_db import record_history

    with pytest.raises(record_history.UnreadableHistoryError) as raised:
        record_history.from_neo4j_bytes(stored)
    assert raised.value.form == form
