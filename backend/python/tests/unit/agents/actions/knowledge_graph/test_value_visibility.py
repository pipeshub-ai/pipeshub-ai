"""A typed value is confirmed only to a user who can read a record mentioning it.

User U asks about a value V (an amount, a date, a name) that only records U
cannot open mention. U must get exactly the reply a value nobody mentions gets,
with none of V's record ids in it, whatever stopped the walk.
"""
from __future__ import annotations

import base64
import binascii
import hmac
import re
from hashlib import sha256
from typing import Any
from unittest.mock import AsyncMock

import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.agents.actions.knowledge_graph.ops import values
from app.agents.actions.knowledge_graph.ops.entity_records import LOOKUP_FAILED_MSG
from app.modules.retrieval import listing_cursor
from app.modules.retrieval.selection_scope import SelectionScope
from app.services.graph_db.interface.graph_db_provider import AccessCheck
from tests.unit.agents.actions.knowledge_graph.policy_fakes import full_mode
from tests.unit.agents.actions.knowledge_graph.test_find_records_by_value import (
    APP,
    _context,
    _cursor,
    _graph,
    _linker,
    _listed,
    _rows,
    _state,
)

pytestmark = pytest.mark.asyncio

# More hits than one page checks before handing back a cursor.
_MANY = values._MAX_SCAN + 1000


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    monkeypatch.setattr(values, "knowledge_graph_policy_in", lambda _state: full_mode(named_entities=True))
    monkeypatch.setattr(values, "resolve_frontend_url", AsyncMock(return_value=None))
    context = AsyncMock(return_value=_context())
    monkeypatch.setattr(values, "load_entity_access_context", context)
    return context


def _too_broad(rows: list[dict[str, Any]], readable: set[str]) -> AsyncMock:
    """V is too broad across the org; listed up to the scan limit it is ``rows``."""
    graph = _graph(rows, readable)
    graph.get_records_for_named_entities = AsyncMock(side_effect=[
        {"hits": [], "truncated": True},
        {"hits": [{"virtualRecordId": f"v-{r['recordId']}", "connectorId": APP, **r} for r in rows], "truncated": False},
    ])
    return graph


async def _ask(graph: AsyncMock, **args: object) -> tuple[bool, str]:
    return await values.execute_find_records_by_value(_state(graph), **args)


def _is_sealed(cursor: str) -> bool:
    """Whether everything after the prefix is ciphertext that opens under the reader's key."""
    blob = cursor[len(values._SEALED_PREFIX):]
    key = hmac.new(b"test-scoped-secret", values._BOUNDARY_KEY_LABEL, sha256).digest()
    try:
        raw = base64.urlsafe_b64decode(blob + "=" * (-len(blob) % 4))
        AESGCM(key).decrypt(raw[:12], raw[12:], b"org\x00u1")
    except (binascii.Error, InvalidTag, ValueError):
        return False
    return True


def _named_ids(body: str) -> set[str]:
    """The record ids a reply names in the clear. A sealed continuation is left out only when all of it is ciphertext
    (it opens under the reader's key), where four characters can read as an id; any other cursor stays in."""
    cursor = _cursor(body)
    if cursor and cursor.startswith(values._SEALED_PREFIX) and _is_sealed(cursor):
        body = body.replace(cursor, "")
    return set(re.findall(r"r\d{3}", body))


async def test_a_cursor_that_does_not_open_under_the_readers_key_is_read_for_ids() -> None:
    assert _named_ids('cursor="sr050AAAA"') == {"r050"}


def _assert_hidden(reply: tuple[bool, str], unknown: tuple[bool, str]) -> None:
    assert reply == unknown
    assert not _listed(reply[1]) and "r000" not in reply[1] and "cursor=" not in reply[1]


@pytest.mark.parametrize("args", [
    {"amount_min": 50_000, "currency": "USD"},
    {"amount_min": 50_000},
    {"percent_min": 15},
])
async def test_a_value_only_unreadable_records_mention_reads_as_unmentioned(env: AsyncMock, args: dict) -> None:
    unknown = await _ask(_graph([]), **args)
    _assert_hidden(await _ask(_too_broad(_rows(_MANY), set()), **args), unknown)
    _assert_hidden(await _ask(_graph(_rows(_MANY), set()), **args), unknown)


async def test_a_made_up_cursor_reads_as_it_does_for_an_unmentioned_value(env: AsyncMock) -> None:
    for cursor in ("10", "9990:r010", "r3:9990:r010"):
        unknown = await _ask(_graph([]), kinds=["date"], cursor=cursor)
        _assert_hidden(await _ask(_graph(_rows(_MANY), set()), kinds=["date"], cursor=cursor), unknown)


async def test_a_malformed_cursor_is_refused_before_any_lookup(env: AsyncMock) -> None:
    graph = _graph(_rows(_MANY), set())
    unknown = await _ask(_graph([]), kinds=["date"], cursor="not-a-cursor")
    assert await _ask(graph, kinds=["date"], cursor="not-a-cursor") == unknown
    graph.get_records_for_named_entities.assert_not_called()


async def test_a_walk_that_runs_out_of_time_reads_as_unmentioned(
    env: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(values, "LISTING_DEADLINE_SECONDS", 0.0, raising=False)
    monkeypatch.setattr(values, "_CHECK_BATCH", 10)
    graph = _graph(_rows(_MANY), set())
    unknown = await _ask(_graph([]), kinds=["date"])
    _assert_hidden(await _ask(graph, kinds=["date"]), unknown)
    # It stopped at the deadline, after the first batch, not at the end of the hits.
    assert len(graph.access.batches) == 1


async def test_a_too_broad_value_for_a_user_with_no_sources_reads_as_unmentioned(env: AsyncMock) -> None:
    env.return_value = _context(app_level_app_ids=frozenset())
    args = {"kinds": ["date"], "source_ids": ["kb-other"]}
    unknown = await _ask(_graph([]), **args)
    _assert_hidden(await _ask(_too_broad(_rows(3), set()), **args), unknown)


async def test_a_name_whose_access_checks_were_cut_short_reads_as_an_unknown_name(
    env: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _linker(monkeypatch, "not_found")
    unknown = await _ask(_graph([]), name="Pinecrest", amount_min=1)
    _linker(monkeypatch, "not_found", timed_out=True)
    assert await _ask(_graph(_rows(3), set()), name="Pinecrest", amount_min=1) == unknown


async def test_a_readable_mention_past_the_first_scan_window_is_listed(env: AsyncMock) -> None:
    target = f"r{values._MAX_SCAN + 500:03}"
    ok, body = await _ask(_too_broad(_rows(_MANY), {target}), kinds=["date"])
    assert ok and _listed(body) == [target] and "That is all 1." in body


async def test_more_may_match_is_said_only_beside_readable_rows(
    env: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(values, "_CHECK_BATCH", 10)
    monkeypatch.setattr(values, "_MAX_SCAN", 20)
    graph = _graph(_rows(100), readable={"r050", "r090"})
    ok, body = await _ask(graph, kinds=["date"])
    assert ok and _listed(body) == ["r050"] and "More records may match: " in body
    ok, body = await _ask(graph, kinds=["date"], cursor=_cursor(body))
    assert ok and _listed(body) == ["r090"] and "That was the last page." in body


async def test_the_scan_budget_of_a_page_starts_at_its_first_readable_hit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Records the walk passed before the first readable hit do not count toward ``_MAX_SCAN``, even in the
    batch that holds it: the page checks a full budget after its first row."""
    from app.modules.retrieval.entity_filters import EntityFilterHit

    monkeypatch.setattr(values, "_CHECK_BATCH", 10)
    monkeypatch.setattr(values, "_MAX_SCAN", 20)
    hits = [EntityFilterHit(record_id=f"r{i:03}", virtual_record_id=f"v{i}", connector_id=APP) for i in range(100)]
    graph = _graph([{"recordId": h.record_id} for h in hits], readable={"r005"})
    context = _context()
    page, cursor, stopped = await values._readable_page(graph, context, hits, "u1", "org", 0, 50)
    assert [h.record_id for h in page] == ["r005"] and stopped
    # 20 counted from r005 ends inside the third batch, so the page stops after r029, not after r019.
    assert graph.access.batches[-1][-1] == "r029" and len(graph.access.batches) == 3
    # The cursor follows the last listed hit: r029 is a record u1 cannot read, and its key would name it.
    assert cursor is not None and cursor.endswith(":r005")


async def test_a_page_cut_by_its_scan_budget_names_no_record_the_user_cannot_read(
    env: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(values, "_CHECK_BATCH", 10)
    monkeypatch.setattr(values, "_MAX_SCAN", 20)
    readable = {"r005", "r090"}
    listed, bodies = await _follow(_graph(_rows(100), readable), kinds=["date"])
    assert listed == ["r005", "r090"]
    assert set().union(*map(_named_ids, bodies)) <= readable


# --- a walk its deadline stops is not an answer -----------------------------------------
# Each access check of a batch costs 3 s on a fake clock, so the 8 s walk stops after three batches of 10: the
# outcome is a function of how many hits were checked, never of this host's speed.

class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now


def _slow(graph: AsyncMock, monkeypatch: pytest.MonkeyPatch, seconds_per_batch: float = 3.0) -> AsyncMock:
    clock = _Clock()
    monkeypatch.setattr(values, "time", clock)
    monkeypatch.setattr(values, "_CHECK_BATCH", 10)

    def charge() -> None:
        clock.now += seconds_per_batch

    graph.access.on_batch = charge
    return graph


def _twin(rows: list[dict[str, Any]], readable: set[str]) -> AsyncMock:
    """The world the viewer sees: only the hits they can read."""
    return _graph([r for r in rows if r["recordId"] in readable], readable)


async def test_a_deadline_before_the_first_readable_hit_answers_as_the_twin_without_hidden_hits(
    env: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows, readable = _rows(100), {"r060", "r075"}
    seen = await _ask(_twin(rows, readable), kinds=["date"])
    graph = _slow(_graph(rows, readable), monkeypatch)

    reply = await _ask(graph, kinds=["date"])

    assert reply == seen and _listed(reply[1]) == ["r060", "r075"] and values.NO_MATCH_MSG not in reply[1]
    # The walk did stop at its deadline: three batches, not the ten that reach r060.
    assert len(graph.access.batches) >= 3 and graph.access.batches[2][0] == "r020"


async def test_a_resumed_page_cut_by_its_deadline_lists_what_follows_its_cursor_once(
    env: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(values, "_MAX_SCAN", 20)
    graph = _slow(_graph(_rows(100), {"r005", "r090"}), monkeypatch)

    ok, first = await _ask(graph, kinds=["date"])
    assert ok and _listed(first) == ["r005"] and _cursor(first)
    ok, second = await _ask(graph, kinds=["date"], cursor=_cursor(first))

    assert ok and _listed(second) == ["r090"] and "That was the last page." in second


async def test_a_place_cut_by_its_deadline_resumes_after_that_place(
    env: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    graph = _slow(_graph(_rows(100), {"r003", "r060"}), monkeypatch)
    ok, body = await _ask(graph, kinds=["date"], cursor="9991:r009")
    assert ok and _listed(body) == ["r060"]


async def test_a_walk_that_finishes_in_time_reads_no_readable_set(
    env: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    graph = _slow(_graph(_rows(25), {"r020"}), monkeypatch)
    ok, body = await _ask(graph, kinds=["date"])
    assert ok and _listed(body) == ["r020"] and "That is all 1." in body and "cursor=" not in body
    graph.get_accessible_virtual_record_copies.assert_not_awaited()


async def test_a_deadline_with_no_readable_hit_at_all_still_reads_as_unmentioned(
    env: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    unknown = await _ask(_graph([]), kinds=["date"])
    graph = _slow(_graph(_rows(100), set()), monkeypatch)
    _assert_hidden(await _ask(graph, kinds=["date"]), unknown)
    graph.get_accessible_virtual_record_copies.assert_awaited_once()


def _revoked(graph: AsyncMock, count: int) -> AsyncMock:
    """The readable-set read still holds every hit; the per-record check refuses those the test did not grant (a
    grant revoked between the two reads)."""
    graph.get_accessible_virtual_record_copies = AsyncMock(return_value={f"v-r{i:03}": (f"r{i:03}",) for i in range(count)})
    graph.get_accessible_virtual_record_ids = AsyncMock(return_value={f"v-r{i:03}": f"r{i:03}" for i in range(count)})
    return graph


@pytest.mark.parametrize("still_readable", [{"r095"}, set()], ids=["later-hit", "all-revoked"])
async def test_revoked_grants_ahead_of_a_readable_hit_never_end_the_lookup_early(
    env: AsyncMock, monkeypatch: pytest.MonkeyPatch, still_readable: set[str],
) -> None:
    # The second walk runs out of time on hits whose grants went. It answers neither "no match" (a hit it has not
    # checked may still be readable) nor a cursor naming a refused hit; followed to the end it lists what is still
    # readable, and with nothing left it ends as a finished walk does.
    graph = _revoked(_slow(_graph(_rows(100), still_readable), monkeypatch), 100)

    listed, bodies = await _follow(graph, calls=20, kinds=["date"])

    assert listed == sorted(still_readable)
    assert all(values.NO_MATCH_MSG not in body for body in bodies)
    assert set().union(*map(_named_ids, bodies)) <= still_readable
    if not still_readable:
        assert bodies[-1].startswith(values.NO_FURTHER_RECORDS_MSG)


# A nonce whose base64url reads "AAAAr987AAAAAAAA": the sealed continuation then holds characters that look like an id.
_ID_LIKE_NONCE = base64.urlsafe_b64decode("AAAAr987AAAAAAAA")


@pytest.mark.parametrize("nonce", [None, _ID_LIKE_NONCE], ids=["random-nonce", "id-like-nonce"])
async def test_a_readable_set_that_shrinks_between_calls_never_skips_a_hit_still_readable(
    env: AsyncMock, monkeypatch: pytest.MonkeyPatch, nonce: bytes | None,
) -> None:
    if nonce is not None:
        monkeypatch.setattr(listing_cursor.os, "urandom", lambda size: nonce[:size])
    # The first call's walk runs out of time on hits whose grants went, so it hands back a continuation. Before the
    # next call the readable set itself drops them. The continuation must still lead to r095: a position in the
    # longer list would start past it in the shorter one.
    graph = _revoked(_slow(_graph(_rows(100), {"r095"}), monkeypatch), 100)
    ok, first = await _ask(graph, kinds=["date"])
    assert ok and not _listed(first) and _cursor(first)

    graph.get_accessible_virtual_record_copies = AsyncMock(return_value={"v-r095": ("r095",)})
    graph.get_accessible_virtual_record_ids = AsyncMock(return_value={"v-r095": "r095"})
    listed, bodies = await _follow_from(graph, _cursor(first), kinds=["date"])

    assert listed == ["r095"]
    # No continuation names a record or reads as a count of them.
    assert not _named_ids(first) and not re.fullmatch(r"v?\d+", _cursor(first) or "")


async def test_a_continuation_from_another_user_or_a_tampered_one_is_refused(
    env: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    graph = _revoked(_slow(_graph(_rows(100), {"r095"}), monkeypatch), 100)
    ok, first = await _ask(graph, kinds=["date"])
    cursor = _cursor(first)
    assert ok and cursor

    other = {**_state(graph), "user_id": "u2"}
    refused = await values.execute_find_records_by_value(other, kinds=["date"], cursor=cursor)
    tampered = await _ask(graph, kinds=["date"], cursor=cursor[:-2] + ("AA" if cursor[-2:] != "AA" else "BB"))
    for ok_, body in (refused, tampered):
        assert not ok_ and "Invalid cursor" in body and not _listed(body)


async def _follow_from(graph: AsyncMock, cursor: str | None, calls: int = 20, **args: object) -> tuple[list[str], list[str]]:
    listed: list[str] = []
    bodies: list[str] = []
    for _ in range(calls):
        if cursor is None:
            break
        ok, body = await _ask(graph, **args, cursor=cursor)
        assert ok
        bodies.append(body)
        listed += _listed(body)
        cursor = _cursor(body)
    return listed, bodies


async def _follow(graph: AsyncMock, calls: int = 10, **args: object) -> tuple[list[str], list[str]]:
    """Every record listed while the continue calls are followed, and each reply."""
    listed: list[str] = []
    bodies: list[str] = []
    cursor = None
    for _ in range(calls):
        ok, body = await _ask(graph, **args, **({"cursor": cursor} if cursor else {}))
        assert ok
        bodies.append(body)
        listed += _listed(body)
        cursor = _cursor(body)
        if cursor is None:
            break
    return listed, bodies


async def test_a_deadline_inside_a_selection_never_hides_the_one_record_the_selection_lists(
    env: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # u1 reads every hit; the conversation's selection admits only r090. A walk that finishes lists r090; a slow one
    # must lead to r090 too, never to "no match": the readable hits outside the selection cost the walk its time.
    env.return_value = _context(row_scopes=(SelectionScope(groups={"proj-a": APP}),))

    def selected(graph: AsyncMock) -> AsyncMock:
        graph.get_knowledge_hub_access_v3 = AsyncMock(return_value={})
        graph.check_access = AsyncMock(side_effect=lambda user_key, org_id, *, node_ids, **_: AccessCheck(
            node_ids=frozenset(node_ids), node_ids_in_scope=frozenset(node_ids) & {"r090"},
        ))
        return graph

    assert (await _follow(selected(_graph(_rows(100))), kinds=["date"]))[0] == ["r090"]
    listed, bodies = await _follow(selected(_slow(_graph(_rows(100)), monkeypatch)), kinds=["date"])

    assert listed == ["r090"] and all(values.NO_MATCH_MSG not in body for body in bodies)
    # The pages before it say the walk is unfinished and hand back a cursor past the records it reached: their key
    # sealed, since the key of any of them in the clear would name a record outside the selection.
    assert bodies[0].startswith(values.NONE_LISTABLE_YET_MSG) and (_cursor(bodies[0]) or "").startswith("s")
    assert set().union(*map(_named_ids, bodies)) == {"r090"}


async def test_a_deadline_lists_a_readable_copy_the_one_record_map_would_not_keep(
    env: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Two readable records of one document: a000 (the smaller id, which the one-record map keeps) does not mention
    # the value; r095 does. A finished walk lists r095, and so must one its deadline cut.
    rows = _rows(100)
    graph = _slow(_graph(rows, {"r095"}, seed=["a000"]), monkeypatch)
    graph.access.grant("a000", user="u1")
    graph.get_accessible_virtual_record_ids = AsyncMock(return_value={"v-r095": "a000"})
    graph.get_accessible_virtual_record_copies = AsyncMock(return_value={"v-r095": ("a000", "r095")})

    ok, body = await _ask(graph, kinds=["date"])

    assert ok and _listed(body) == ["r095"] and "That is all 1." in body


async def test_a_too_broad_value_is_matched_within_every_readable_copy(env: AsyncMock) -> None:
    # As above, with the value too broad to list: the match within readable records must hold r095, not only a000.
    graph = _graph([{"recordId": "r095", "sortTs": 1}], {"r095"}, seed=["a000"])
    graph.access.grant("a000", user="u1")
    graph.get_accessible_virtual_record_ids = AsyncMock(return_value={"v-r095": "a000"})
    graph.get_accessible_virtual_record_copies = AsyncMock(return_value={"v-r095": ("a000", "r095")})
    within_lookup = graph.get_records_for_named_entities.side_effect
    graph.get_records_for_named_entities = AsyncMock(side_effect=lambda *a, within=None, **k: (
        {"hits": [], "truncated": True} if within is None else within_lookup(*a, within=within, **k)
    ))

    ok, body = await _ask(graph, kinds=["date"])

    assert ok and _listed(body) == ["r095"]


@pytest.mark.parametrize("slow", [True, False], ids=["deadline", "too-broad"])
async def test_a_failed_readable_set_read_fails_the_lookup(
    env: AsyncMock, monkeypatch: pytest.MonkeyPatch, slow: bool,
) -> None:
    # A store failure is an outage, never "no readable record": it answers the lookup failure, and does not escape.
    graph = _graph(_rows(100), {"r060"})
    if slow:
        graph = _slow(graph, monkeypatch)
    else:
        graph.get_records_for_named_entities = AsyncMock(return_value={"hits": [], "truncated": True})
    failure = RuntimeError("store down")
    graph.get_accessible_virtual_record_ids = AsyncMock(side_effect=failure)
    graph.get_accessible_virtual_record_copies = AsyncMock(side_effect=failure)

    assert await _ask(graph, kinds=["date"]) == (False, LOOKUP_FAILED_MSG)


async def test_a_too_broad_value_in_one_source_is_matched_within_that_source_only(env: AsyncMock) -> None:
    # u1 reads many copies in another app and one record in the asked source. Copies outside the asked source must
    # not count towards the cap of the match within readable records, or they refuse a lookup the source answers.
    other = "app-2"
    env.return_value = _context(app_level_app_ids=frozenset({APP, other}))
    graph = _graph([{"recordId": "r001", "sortTs": 1}], {"r001"})
    copies = {"v-r001": ("r001",), **{f"v-o{i}": (f"o{i}",) for i in range(10)}}
    app_of = {"r001": APP, **{f"o{i}": other for i in range(10)}}
    graph.get_accessible_virtual_record_copies = AsyncMock(side_effect=lambda _u, _o, filters, **_: {
        virtual: ids for virtual, ids in copies.items() if app_of[ids[0]] in filters["apps"]
    })
    graph.get_records_for_named_entities = AsyncMock(side_effect=lambda *_, within=None, **__: (
        {"hits": [], "truncated": True} if within is None or len(within) > 3 else {
            "hits": [{"recordId": r, "virtualRecordId": f"v-{r}", "connectorId": app_of[r], "sortTs": 1}
                     for r in within],
            "truncated": False,
        }
    ))

    ok, body = await _ask(graph, kinds=["date"], source_ids=[APP])

    assert ok and _listed(body) == ["r001"]
    assert graph.get_accessible_virtual_record_copies.await_args.args[2] == {"apps": [APP]}
