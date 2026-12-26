"""The record-filter engine's two drivers on a real graph store (LLD 3.8, the reader driver).

``IGraphDBProvider.record_filter_readable`` is the reader's bounded readable walk: the virtual record ids of
``get_accessible_virtual_record_copies`` restricted to the search's connectors, or incomplete past a ceiling.
``check_readable_equals_the_copies_walk`` pins it to that enumeration on generated worlds (hidden records, copies that
share a virtual record id across readable, restricted and other-org records, a second connector the demo exclusion
switches off, departments and dates), and pins that it never lists another org's content nor content only another user
holds, and that it answers incomplete one past its ceiling.

``check_drivers_agree`` is the property the driver choice rests on: the full answer of a search (hits in order, the
records cited, counts, status, code, message, notes) is the same whichever driver runs, and equals the deleted-world
answer, on three seed families: the oracle's generated worlds, worlds of restricted pages and copies, and hot or rare
authorship. ``RECORD_FILTER_DRIVER`` forces the driver; a spy on the walk proves the reader driver ran.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.modules.retrieval.record_filter.engine import engine_input
from tests.integration.graph_db import record_filter_oracle_support as oracle
from tests.integration.graph_db import restricted_page_support as rp
from tests.integration.graph_db.search_under_filters_support import Case, run_case
from tests.unit.modules.retrieval.people_oracle import token

if TYPE_CHECKING:
    from tests.integration.graph_db.title_store_support import Store
    from tests.unit.modules.retrieval.people_world import World


class WalkSpy:
    """Wraps the provider's ``record_filter_readable``: counts the complete walks (each one the reader driver ran on)."""

    def __init__(self, store: Store, monkeypatch: Any) -> None:  # noqa: ANN401
        self.complete = 0
        self.incomplete = 0
        real = store.provider.record_filter_readable

        async def spy(*a: Any, **kw: Any) -> tuple[list[str], bool]:  # noqa: ANN401
            vrids, complete = await real(*a, **kw)
            if complete:
                self.complete += 1
            else:
                self.incomplete += 1
            return vrids, complete

        monkeypatch.setattr(store.provider, "record_filter_readable", spy)


async def _connectors(store: Store, org: str, reader: str, filters: dict[str, Any], excluded: frozenset[str]) -> frozenset[str]:
    """The connectors the engine reads for this search (``engine_input``)."""
    user = await store.provider.get_user_by_user_id(token(reader), raise_on_error=True, org_id=store.org(org))
    user_key = str((user or {}).get("_key") or (user or {}).get("id") or "")
    inp = await engine_input(store.provider, org_id=store.org(org), user_key=user_key, kinds=[], filters=filters,
                             time_range=None, scopes=(), excluded=excluded, user_id=token(reader))
    return inp.connectors


async def _pin(store: Store, org: str, reader: str, filters: dict[str, Any], time_range: dict[str, int] | None,
               excluded: frozenset[str], label: str) -> set[str]:
    """``record_filter_readable`` equals the copies walk, for the engine's connectors and for each one alone, and
    answers incomplete one below its size. Returns the vrids."""
    g = store.provider
    with store.scope(org):
        connectors = await _connectors(store, org, reader, filters, excluded)
        copies = await g.get_accessible_virtual_record_copies(token(reader), store.org(org), filters, time_range,
                                                              exclude_app_ids=excluded)
        want = set(copies)
        rows = sum(len(ids) for ids in copies.values())
        got, complete = await g.record_filter_readable(
            token(reader), store.org(org), connector_ids=sorted(connectors), filters=filters, time_range=time_range,
            exclude_app_ids=excluded, ceiling=50_000)
        assert complete and set(got) == want and got == sorted(got), f"{store.kind} {label}: {sorted(set(got) ^ want)[:10]}"
        for c in sorted(connectors):
            one = {k: v for k, v in filters.items() if k not in ("apps", "kb")} | {"apps": [c]}
            want_c = set(await g.get_accessible_virtual_record_copies(token(reader), store.org(org), one, time_range,
                                                                      exclude_app_ids=excluded))
            got_c, complete_c = await g.record_filter_readable(
                token(reader), store.org(org), connector_ids=[c], filters=filters, time_range=time_range,
                exclude_app_ids=excluded, ceiling=50_000)
            assert complete_c and set(got_c) == want_c, f"{store.kind} {label} connector {c}: {sorted(set(got_c) ^ want_c)[:10]}"
        if want:
            cut, complete_cut = await g.record_filter_readable(
                token(reader), store.org(org), connector_ids=sorted(connectors), filters=filters, time_range=time_range,
                exclude_app_ids=excluded, ceiling=len(want) - 1 if len(want) > 1 else 0)
            if len(want) > 1:
                assert (cut, complete_cut) == ([], False), f"{store.kind} {label}: past the ceiling read as complete"
            # The walks bound the rows they read (copies, and on a dated search the rows before the date test), not
            # vrids: at a ceiling of the vrid count such a world may answer incomplete (the engine then keeps the kind
            # driver), but never a wrong complete set.
            exact, complete_exact = await g.record_filter_readable(
                token(reader), store.org(org), connector_ids=sorted(connectors), filters=filters, time_range=time_range,
                exclude_app_ids=excluded, ceiling=len(want))
            assert (exact, complete_exact) in ((sorted(want), True), ([], False)), f"{store.kind} {label}: at the ceiling"
            if rows == len(want) and time_range is None:
                assert complete_exact, f"{store.kind} {label}: one copy per vrid read as incomplete at the ceiling"
        empty, complete_empty = await g.record_filter_readable(
            token(reader), store.org(org), connector_ids=[], filters=filters, time_range=time_range,
            exclude_app_ids=excluded, ceiling=10)
        assert (empty, complete_empty) == ([], True)
    return set(got)


async def check_readable_equals_the_copies_walk(store: Store, seeds: range) -> None:
    # The oracle's worlds: the reader's readable records, hidden ones only the holder opens, other-org twins.
    for spec in oracle.SPECS[:3]:
        w = oracle.generated(spec)
        await store.load(w)
        for label, tr in (("plain", None), ("dated", {"source_created_after_ms": 5000})):
            got = await _pin(store, oracle.ORG, oracle.READER, {}, tr, frozenset(), f"{spec.name} {label}")
            holder_only = {r["vrid"] for r in w.records.values() if r["vrid"].startswith("vh-")}
            assert not got & holder_only, f"{store.kind} {spec.name}: content only another user holds is listed"
            assert got <= {r["vrid"] for r in w.records.values() if r["org"] == oracle.ORG}
        await store.clear(w)
    # Restricted pages and copies: a second connector, departments, dates, the demo exclusion.
    for seed in seeds:
        w = rp.generated_copies_world(seed)
        await store.load(w)
        demo = frozenset({rp.demo_app(store)})
        for label, flt, tr, excluded in (
            ("plain", {}, None, frozenset()),
            ("legal", {"departments": ["Legal"]}, None, frozenset()),
            ("dated", {}, {"source_created_after_ms": 3000}, frozenset()),
            ("demo_off", {}, None, demo),
        ):
            got = await _pin(store, rp.ORG, rp.MEI, flt, tr, excluded, f"copies {seed} {label}")
            other = {r["vrid"] for r in w.records.values() if r["org"] != rp.ORG} - {
                r["vrid"] for r in w.records.values() if r["org"] == rp.ORG}
            assert not got & other, f"{store.kind} copies {seed}: another org's content is listed"
        await store.clear(w)
        w, _ = rp.generated_world(seed)
        await store.load(w)
        got = await _pin(store, rp.ORG, rp.MEI, {}, None, frozenset(), f"restricted {seed}")
        other = {r.get("vrid") or rp.vrid(i) for i, r in w.records.items() if r["org"] != rp.ORG}
        assert not got & other, f"{store.kind} restricted {seed}: another org's content is listed"
        await store.clear(w)


WIDE_ORG, WIDE_READER = "org-rf-wide", "u-rf-wide"


def reach_wider_world() -> World:
    """A reader granted 8 records: 3 not indexed yet (every search drops them), so the plain answer is 5, and 1 more before
    ``WIDE_DATES`` (the dated answer is 4). A reach a little wider than the answer, within the walk's read budget."""
    from tests.unit.modules.retrieval.people_world import World as _World

    records = {}
    for j in range(8):
        rid = f"rw-{j}"
        records[rid] = {"id": rid, "org": WIDE_ORG, "recordType": "FILE", "created": 1000 * (j + 1), "updated": 1000 * (j + 1),
                        "extension": None, "mimeType": None, "vrid": f"vw-{j}", "status": "QUEUED" if j in (1, 4, 6) else "COMPLETED"}
    return _World(orgs=[WIDE_ORG], users={WIDE_READER: {"id": WIDE_READER, "org": WIDE_ORG, "email": "wide@rf.test"}},
                  records=records, grants=[{"kind": "user", "user": WIDE_READER, "record": r} for r in records])


WIDE_DATES = {"source_created_after_ms": 2500}


async def check_a_reach_wider_than_the_answer_is_complete(store: Store) -> None:
    """The walk's ceiling bounds the answer, not what it reads on the way: a reader who reaches records the search drops
    (not indexed, out of the dates) gets a complete walk at a ceiling equal to the answer, so the reader driver can run."""
    w = reach_wider_world()
    await store.load(w)
    g = store.provider
    with store.scope(WIDE_ORG):
        connectors = await _connectors(store, WIDE_ORG, WIDE_READER, {}, frozenset())
        for label, tr in (("not indexed", None), ("out of the dates", WIDE_DATES)):
            want = set(await g.get_accessible_virtual_record_copies(token(WIDE_READER), store.org(WIDE_ORG), {}, tr))
            assert 0 < len(want) < 8, f"{store.kind} {label}: the world reaches {len(want)}"
            got, complete = await g.record_filter_readable(
                token(WIDE_READER), store.org(WIDE_ORG), connector_ids=sorted(connectors), filters={}, time_range=tr,
                ceiling=len(want))
            assert complete and set(got) == want, f"{store.kind} {label}: a reach wider than the answer read as incomplete"
            cut, complete_cut = await g.record_filter_readable(
                token(WIDE_READER), store.org(WIDE_ORG), connector_ids=sorted(connectors), filters={}, time_range=tr,
                ceiling=len(want) - 1)
            assert (cut, complete_cut) == ([], False), f"{store.kind} {label}: past the ceiling read as complete"
    await store.clear(w)


async def check_a_narrow_filter_over_a_wide_reach_is_complete(store: Store, seeds: range) -> None:
    """The read budget counts what the search reads (the records its filters keep), not everything the reader reaches: with a
    department filter that keeps a fraction of the reader's reach, a ceiling equal to the answer completes and one below it is
    incomplete, for the reach of directly granted records (``check_narrow_searches_by_access_path`` covers the hierarchy). Every store gives the same answer, so the same outcomes are asserted on each. Needs a seed
    whose unfiltered answer is more than twice the filtered one (the walk's old budget)."""
    g = store.provider
    wide = 0
    for seed in seeds:
        w = rp.generated_copies_world(seed)
        await store.load(w)
        with store.scope(rp.ORG):
            for dept, window in (("Legal", None), ("Sales", None), ("", {"source_created_after_ms": 3500})):
                flt = {"departments": [dept]} if dept else {}
                connectors = await _connectors(store, rp.ORG, rp.MEI, flt, frozenset())
                want = set(await g.get_accessible_virtual_record_copies(token(rp.MEI), store.org(rp.ORG), flt, window))
                every = set(await g.get_accessible_virtual_record_copies(token(rp.MEI), store.org(rp.ORG), {}, None))
                wide += bool(want) and len(every) > 2 * len(want)
                if not want:
                    continue
                exact, complete = await g.record_filter_readable(
                    token(rp.MEI), store.org(rp.ORG), connector_ids=sorted(connectors), filters=flt, time_range=window, ceiling=len(want))
                assert complete and set(exact) == want, f"{store.kind} seed {seed} {dept or window}: ceiling == answer ({len(want)}) read as incomplete"
                cut, complete_cut = await g.record_filter_readable(
                    token(rp.MEI), store.org(rp.ORG), connector_ids=sorted(connectors), filters=flt, time_range=window, ceiling=len(want) - 1)
                assert (cut, complete_cut) == ([], False), f"{store.kind} seed {seed} {dept or window}: past the ceiling read as complete"
        await store.clear(w)
    assert wide, f"{store.kind}: no seed has a reach wider than twice the filtered answer"


async def check_a_narrow_filter_over_inherited_records_is_complete(store: Store) -> None:
    """The records the reader opens by inheriting from the space of a record-level connector (no grant of their own): three, one in
    Legal. A ceiling equal to the filtered answer completes and one below it is incomplete, on every store."""
    w = rp.world(restricted=False, readable=False)
    for n in range(3):
        rid = f"RP-inh-{n}"
        w.records[rid] = {**rp._pdf(rid, rp.ORG, rp.SPACE, rule="OPEN", created=2000 + n), "vrid": f"v-{rid}", "departments": ["Legal"] if n == 0 else ["Sales"]}
    await store.load(w)
    g = store.provider
    with store.scope(rp.ORG):
        flt = {"departments": ["Legal"]}
        connectors = await _connectors(store, rp.ORG, rp.MEI, flt, frozenset())
        want = set(await g.get_accessible_virtual_record_copies(token(rp.MEI), store.org(rp.ORG), flt, None))
        assert len(want) == 1, f"{store.kind}: the world answers {len(want)} for Legal"
        got, complete = await g.record_filter_readable(
            token(rp.MEI), store.org(rp.ORG), connector_ids=sorted(connectors), filters=flt, time_range=None, ceiling=1)
        assert complete and set(got) == want, f"{store.kind}: ceiling == answer over inherited records read as incomplete"
        cut, complete_cut = await g.record_filter_readable(
            token(rp.MEI), store.org(rp.ORG), connector_ids=sorted(connectors), filters={}, time_range=None, ceiling=2)
        assert (cut, complete_cut) == ([], False), f"{store.kind}: three records past a ceiling of two read as complete"
    await store.clear(w)


def _path_world(path: str, n: int, legal: set[int], seed: int, *, mixed_ids: bool = False) -> World:
    """Mei reaches ``n`` records, by a grant on each (``direct``) or by a grant on a space of the connector whose records inherit
    from it (``space``); those in ``legal`` are in the Legal department, the others Sales or none; created 1000, 1100, .... ``mixed_ids``: record ids of upper and lower case and
    punctuation, whose order in a database collation differs from byte order (``COLLATE "C"``)."""
    import random

    from tests.unit.modules.retrieval.people_world import World as _World

    rng = random.Random(seed)
    w = _World(orgs=[rp.ORG], users={rp.MEI: {"id": rp.MEI, "org": rp.ORG, "email": "mei@rp-acme.test"}})
    if path == "space":
        w.grants.append({"kind": "space", "user": rp.MEI, "space": rp.SPACE})
    for j in range(n):
        rid = f"{('A-b', 'a_B', 'a.b', 'B-a', 'b-B')[j % 5]}-{path}-{seed}-{j}" if mixed_ids else f"rf-{path}-{seed}-{j}"
        rec = {"id": rid, "org": rp.ORG, "recordType": "FILE", "created": 1000 + 100 * j, "updated": 1000 + 100 * j,
               "extension": "pdf", "mimeType": "application/pdf", "vrid": f"v-{rid}"}
        if j in legal:
            rec["departments"] = ["Legal"]
        elif rng.random() < 0.5:
            rec["departments"] = ["Sales"]
        if path == "space":
            rec["space"], rec["rule"] = rp.SPACE, "OPEN"
        else:
            w.grants.append({"kind": "user", "user": rp.MEI, "record": rid})
        w.records[rid] = rec
    return w


async def check_narrow_searches_by_access_path(store: Store, sizes: tuple[int, ...] = (3, 8, 40)) -> None:
    """A search that keeps a fraction of what the reader reaches, by a grant on each record or through a space: a department
    filter, one nothing matches and a date window. A ceiling equal to the answer completes with exactly it; one below is
    incomplete. The same on every store."""
    import random

    g = store.provider
    for path in ("direct", "space"):
        for n in sizes:
            for seed in range(2):
                rng = random.Random(1000 * n + seed)
                w = _path_world(path, n, set(rng.sample(range(n), rng.randint(1, max(1, n // 4)))), seed, mixed_ids=True)
                await store.load(w)
                with store.scope(rp.ORG):
                    window = {"source_created_after_ms": 1000 + 100 * (n - 1) - 50}      # the last record only
                    for label, flt, tr in (("legal", {"departments": ["Legal"]}, None), ("no match", {"departments": ["Nope"]}, None),
                                           ("dates", {}, window), ("plain", {}, None)):
                        connectors = await _connectors(store, rp.ORG, rp.MEI, flt, frozenset())
                        want = set(await g.get_accessible_virtual_record_copies(token(rp.MEI), store.org(rp.ORG), flt, tr))
                        where = f"{store.kind} {path} n={n} seed {seed} {label}"
                        got, complete = await g.record_filter_readable(
                            token(rp.MEI), store.org(rp.ORG), connector_ids=sorted(connectors), filters=flt, time_range=tr, ceiling=len(want))
                        assert complete and set(got) == want, f"{where}: ceiling == answer ({len(want)}) read as incomplete or wrong"
                        if want:
                            cut, complete_cut = await g.record_filter_readable(
                                token(rp.MEI), store.org(rp.ORG), connector_ids=sorted(connectors), filters=flt, time_range=tr,
                                ceiling=len(want) - 1)
                            assert (cut, complete_cut) == ([], False), f"{where}: ceiling {len(want) - 1} read as complete"
                await store.clear(w)


# ---- both drivers, same answer ------------------------------------------------------------------------------------

AUTHORSHIP_SPECS = [
    # A hot author: almost everything the author wrote is hidden; a few readable matches.
    oracle.Spec(seed=301, readable=3, hidden_ratio=60, name="hot_hidden"),
    # A hot author the reader reads widely: past K readable matches (too broad on both drivers).
    oracle.Spec(seed=302, readable=oracle.TEST_K + 4, hidden_ratio=2, name="hot_readable"),
    # A rare author: one readable match, nothing hidden.
    oracle.Spec(seed=303, readable=1, hidden_ratio=0, twin_share=0.0, name="rare"),
]


async def _oracle_world_both_drivers(store: Store, spec: oracle.Spec, monkeypatch: Any) -> list[str]:  # noqa: ANN401
    world = oracle.generated(spec)
    twin = oracle.deleted(world, oracle.READER)
    answers: dict[tuple[str, str, str], Any] = {}
    for which, one in (("full", world), ("deleted", twin)):
        await store.load(one)
        with store.scope(oracle.ORG):
            assert await store.provider.record_filter_indexes_ready(), f"{store.kind}: record filter indexes not ready"
        for q in oracle.QUERIES:
            for driver in ("kind", "reader"):
                monkeypatch.setenv("RECORD_FILTER_DRIVER", driver)
                case = Case(q.name, reader=oracle.READER, filter_groups=q.filter_groups(), time_range=q.time_range,
                            scan_cap=oracle.TEST_K + 1, org=oracle.ORG)
                answers[(which, q.name, driver)] = await run_case(store, one, case)
        await store.clear(one)
    diffs = []
    for q in oracle.QUERIES:
        kind_full = answers[("full", q.name, "kind")]
        diffs += [f"{spec.name} {q.name} {key}: {answers[key]} != {kind_full}"
                  for key in (("full", q.name, "reader"), ("deleted", q.name, "kind"), ("deleted", q.name, "reader"))
                  if answers[key] != kind_full]
        if oracle.outcome(kind_full) != oracle.expected(world, q):
            diffs.append(f"{spec.name} {q.name} model: {oracle.outcome(kind_full)} != {oracle.expected(world, q)}")
    return diffs


async def _restricted_both_drivers(store: Store, seed: int, monkeypatch: Any) -> list[str]:  # noqa: ANN401
    diffs = []
    for name, (w, without) in (("restricted", rp.generated_world(seed)),
                               ("copies", (cw := rp.generated_copies_world(seed), rp.readable_part(cw)))):
        filters = rp.GENERATED_FILTERS if name == "restricted" else tuple(f for f, _ in rp.COPY_FILTERS)
        windows = (None,) * len(filters) if name == "restricted" else tuple(t for _, t in rp.COPY_FILTERS)
        answers: dict[tuple[str, int, int, str], Any] = {}
        for which, one in (("full", w), ("without", without)):
            await store.load(one)
            for f, (flt, window) in enumerate(zip(filters, windows, strict=True)):
                for limit in (1, 4):
                    for driver in ("kind", "reader"):
                        monkeypatch.setenv("RECORD_FILTER_DRIVER", driver)
                        answers[(which, f, limit, driver)] = (await rp.search(store, one, flt, limit=limit, time_range=window))[0]
            await store.clear(one)
        for (which, f, limit, driver), got in answers.items():
            base = answers[("full", f, limit, "kind")]
            if got != base:
                diffs.append(f"{name} seed {seed} filter {f} limit {limit} {which}/{driver}: {got} != {base}")
    return diffs


async def check_drivers_agree(store: Store, family: str, monkeypatch: Any) -> None:  # noqa: ANN401
    """Both drivers, same seeds, the same full answer; the deleted world too. The spy proves the reader drove."""
    spy = WalkSpy(store, monkeypatch)
    diffs: list[str] = []
    if family == "generated":
        monkeypatch.setenv("RECORD_FILTER_K", str(oracle.TEST_K))
        for spec in oracle.SPECS:
            diffs += await _oracle_world_both_drivers(store, spec, monkeypatch)
    elif family == "authorship":
        monkeypatch.setenv("RECORD_FILTER_K", str(oracle.TEST_K))
        for spec in AUTHORSHIP_SPECS:
            diffs += await _oracle_world_both_drivers(store, spec, monkeypatch)
    elif family == "restricted":
        for seed in range(4):
            diffs += await _restricted_both_drivers(store, seed, monkeypatch)
    else:
        raise AssertionError(family)
    assert not diffs, f"{store.kind} {family}:\n" + "\n".join(diffs[:20])
    assert spy.complete > 0, f"{store.kind} {family}: the reader driver never ran (no complete walk)"


async def check_kinds_with_the_reader_driver(store: Store, spec: oracle.Spec, monkeypatch: Any) -> None:  # noqa: ANN401
    """The registry's kinds and the membership kind, alone and ANDed, driven from the reader: equal to the model and
    the deleted world (``oracle.assert_kinds``)."""
    monkeypatch.setenv("RECORD_FILTER_DRIVER", "reader")
    spy = WalkSpy(store, monkeypatch)
    await oracle.assert_kinds(store, spec, monkeypatch)
    assert spy.complete > 0, f"{store.kind} {spec.name}: the reader driver never ran"


FAMILIES = ("generated", "restricted", "authorship")

__all__ = ["AUTHORSHIP_SPECS", "FAMILIES", "WalkSpy", "check_drivers_agree", "check_kinds_with_the_reader_driver",
           "check_readable_equals_the_copies_walk"]
