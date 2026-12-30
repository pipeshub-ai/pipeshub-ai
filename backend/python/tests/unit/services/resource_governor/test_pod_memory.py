"""The pod memory guard: the rule, the two refusals, modes, reclaim and the leak-free ticket."""
from __future__ import annotations

import ast
import asyncio
import pathlib

import pytest

from app.services.resource_governor import pod_memory
from app.services.resource_governor.pod_footprint import (
    DOCLING_MODEL_BYTES,
    POD_BASE_BYTES,
    TableFootprint,
)
from app.services.resource_governor.pod_memory import (
    DoclingView,
    Full,
    Mode,
    NeverFits,
    PodMemoryGuard,
    Ticket,
    resolve_mode,
)
from tests.unit.services.resource_governor.pod_memory_fakes import (
    MIB,
    SETTLED_AFTER_DOCLING,
    SETTLED_WARM,
    Clock,
    FakeDocling,
    FakeReclaimer,
    FakeView,
    FixedFootprint,
)

GIB = 1024 * MIB
SMALL_PDF = 1625 * MIB  # an arbitrary large footprint for the rule's own tests; the real rows are in test_pod_footprint
LONG_PDF = 1085 * MIB  # a PDF over the page limit: the layout row only
FOOT = FixedFootprint({"small": SMALL_PDF, "long": LONG_PDF, "mid": 1000 * MIB})


def _guard(limit: int, used: int, *, mode: Mode = Mode.ENFORCE, docling: FakeDocling | None = None,
           reclaimer: FakeReclaimer | None = None, clock: Clock | None = None) -> tuple[PodMemoryGuard, FakeView, Clock]:
    view = FakeView(limit, used)
    clk = clock or Clock()
    guard = PodMemoryGuard(view, FOOT, reclaimer or FakeReclaimer(), docling or FakeDocling(), mode=mode, clock=clk)
    return guard, view, clk


async def _admit(guard: PodMemoryGuard, reader: str = "long") -> object:
    return await guard.admit(reader, 1, None)


@pytest.mark.asyncio
async def test_a_pdf_fits_in_4gi() -> None:
    guard, _, _ = _guard(4096 * MIB, SETTLED_AFTER_DOCLING)
    assert isinstance(await _admit(guard, "long"), Ticket)


@pytest.mark.asyncio
async def test_2560_by_route() -> None:
    # A small pod: PDFs of 30 pages or fewer can never fit, a long one fits only while nothing is left behind.
    guard, view, _ = _guard(2560 * MIB, SETTLED_WARM)
    assert isinstance(await _admit(guard, "small"), NeverFits)
    assert isinstance(await _admit(guard, "long"), Ticket)
    guard2, _, _ = _guard(2560 * MIB, SETTLED_AFTER_DOCLING)
    assert isinstance(await _admit(guard2, "long"), Full)
    assert guard2.refused["full"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("limit_mib", [2560, 4096, 8192])
async def test_the_admit_boundary_is_exact(limit_mib: int) -> None:
    limit = limit_mib * MIB
    foot = LONG_PDF
    # a pod with nothing running: one parse is admitted against the idle headroom (160 MiB)
    edge = limit - 160 * MIB - foot
    fits, _, _ = _guard(limit, edge)
    assert isinstance(await _admit(fits), Ticket)
    over, _, _ = _guard(limit, edge + 1)
    assert not isinstance(await _admit(over), Ticket)
    # beside a parse without a ticket the full headroom applies
    full_headroom = max(256 * MIB, int(limit * 0.05))
    edge = limit - full_headroom - foot
    busy, _, _ = _guard(limit, edge)
    with busy.unguarded():
        assert isinstance(await _admit(busy), Ticket)
    busy2, _, _ = _guard(limit, edge + 1)
    with busy2.unguarded():
        assert not isinstance(await _admit(busy2), Ticket)


@pytest.mark.asyncio
async def test_tickets_count_before_they_allocate() -> None:
    guard, _, _ = _guard(4096 * MIB, SETTLED_AFTER_DOCLING)
    first = await _admit(guard, "small")
    assert isinstance(first, Ticket)
    # used has not moved (the first parse has allocated nothing yet): the ledger is what refuses the second
    assert isinstance(await _admit(guard, "small"), Full)
    first.release()
    first.release()
    assert guard.stats()["in_flight_bytes"] == 0
    assert isinstance(await _admit(guard, "small"), Ticket)


@pytest.mark.asyncio
async def test_settled_is_valid_within_its_generation() -> None:
    # a release between the settled sample and the next admit leaves residue the settled reading does not hold
    guard, view, _ = _guard(4608 * MIB, 1535 * MIB)
    docling_ticket = await guard.admit("mid", 1, None)
    pool_ticket = await guard.admit("mid", 1, None)
    assert isinstance(docling_ticket, Ticket) and isinstance(pool_ticket, Ticket)
    pool_ticket.release()
    view.used = (1535 + 815) * MIB  # the lingering worker
    # settled(1535) + ticket(1000) + 938 + headroom would fit; used + tickets = 2350 + 1000 + 938 + 256 also fits at 4608,
    # so tighten the pod until only the generation-aware form refuses
    view.limit = 4400 * MIB
    result = await guard.admit("mid", 1, None)
    assert isinstance(result, Full)


@pytest.mark.asyncio
async def test_settled_ages_out() -> None:
    guard, view, clock = _guard(4096 * MIB, SETTLED_AFTER_DOCLING)
    held = await _admit(guard, "mid")
    assert isinstance(held, Ticket)
    view.used = 1700 * MIB  # growth the stale settled would not see
    clock.advance(61)
    stats = guard.stats()
    assert stats["settled_bytes"] == SETTLED_AFTER_DOCLING
    # past the age the stricter form is used: used + tickets
    refused = await _admit(guard, "small")
    assert isinstance(refused, Full)
    assert refused.occupied_bytes == 1700 * MIB + 1000 * MIB


@pytest.mark.asyncio
async def test_never_fits_is_decided_from_the_floor_and_pod_base() -> None:
    # A first sample taken after a worker lingered (lanes pool, reclaim does nothing): not a reason to fail for good
    guard, view, _ = _guard(3584 * MIB, 1958 * MIB)
    first = await _admit(guard, "small")
    assert not isinstance(first, NeverFits)  # Full: the pod holds a worker it will give back
    assert guard.stats()["undersized"] is False
    # the same pod with nothing left behind: parses
    view.used = SETTLED_WARM
    assert isinstance(await _admit(guard, "small"), Ticket)


@pytest.mark.asyncio
async def test_never_fits_names_the_limit_it_needs() -> None:
    guard, _, _ = _guard(2560 * MIB, 1500 * MIB)
    result = await _admit(guard, "small")
    assert isinstance(result, NeverFits)
    assert result.min_limit_bytes > result.limit_bytes
    assert POD_BASE_BYTES + SMALL_PDF <= result.min_limit_bytes
    assert guard.stats()["undersized"] is True


@pytest.mark.asyncio
async def test_never_fits_needs_a_quiet_ready_pod() -> None:
    guard, _, _ = _guard(2800 * MIB, 1100 * MIB)
    held = await guard.admit("long", 1, None)  # a ticket in flight
    assert isinstance(held, Ticket)
    assert isinstance(await _admit(guard, "small"), Full)
    held.release()
    with guard.unguarded():
        assert isinstance(await _admit(guard, "small"), Full)
    assert isinstance(await _admit(guard, "small"), NeverFits)  # quiet again
    guard2, _, _ = _guard(2800 * MIB, 1100 * MIB, docling=FakeDocling(ready=False))
    assert isinstance(await _admit(guard2, "small"), Full)


@pytest.mark.asyncio
async def test_persistent_full_is_a_flag_and_the_idle_pod_then_admits() -> None:
    guard, view, clock = _guard(3000 * MIB, SETTLED_AFTER_DOCLING + 700 * MIB)
    assert isinstance(await _admit(guard, "long"), Full)
    result = None
    for _ in range(6):  # refusals keep coming, every minute, for more than five minutes
        clock.advance(60)
        result = await _admit(guard, "long")
        if isinstance(result, Ticket):
            break
    # five minutes with nothing running, reclaim done, a fresh pod of this size holds the file: waiting frees nothing,
    # so it is admitted as it was before the guard existed, and the flag says why
    assert isinstance(result, Ticket)
    assert guard.stats()["persistently_full"] is True and guard.stats()["undersized"] is False
    result.release()
    view.used = SETTLED_WARM  # the leftovers are gone: the same pod admits normally and the flag clears
    again = await _admit(guard, "long")
    assert isinstance(again, Ticket) and guard.stats()["persistently_full"] is False


@pytest.mark.asyncio
async def test_concurrent_admits_never_overbook() -> None:
    limit = 8 * GIB
    guard, _, _ = _guard(limit, SETTLED_WARM)
    foot = FOOT.table["mid"]
    results = await asyncio.gather(*[guard.admit("mid", 1, None) for _ in range(50)])
    tickets = [r for r in results if isinstance(r, Ticket)]
    headroom = max(256 * MIB, int(limit * 0.05))
    assert tickets and len(tickets) * foot + SETTLED_WARM + headroom <= limit
    assert len(tickets) + sum(isinstance(r, Full) for r in results) == 50


@pytest.mark.asyncio
async def test_docling_term_is_pod_level() -> None:
    # Docling died 5 s ago, the reading lacks its whole process
    docling = FakeDocling(ready=False, loaded=False)
    guard, _, _ = _guard(2560 * MIB, 551 * MIB, docling=docling)
    assert isinstance(await _admit(guard, "long"), Full)
    # models not loaded adds the term for every kind, not only a PDF
    docling.state = DoclingView(True, False, "a")
    big = DOCLING_MODEL_BYTES
    guard2, _, _ = _guard(int(1000 * MIB + big + 256 * MIB + 1), 1000 * MIB, docling=docling)
    assert isinstance(await _admit(guard2, "mid"), Full)
    docling.state = DoclingView(True, True, "a")
    assert isinstance(await _admit(guard2, "mid"), Ticket)


@pytest.mark.asyncio
async def test_a_docling_restart_drops_settled_and_floor() -> None:
    docling = FakeDocling(start_id="a")
    guard, view, _ = _guard(4096 * MIB, SETTLED_WARM, docling=docling)
    (await _admit(guard, "long")).release()
    assert guard.stats()["floor_bytes"] == SETTLED_WARM
    docling.state = DoclingView(True, True, "b")
    view.used = 1900 * MIB
    (await _admit(guard, "long")).release()
    assert guard.stats()["floor_bytes"] == 1900 * MIB


@pytest.mark.asyncio
async def test_docling_state_with_no_answer_is_not_ready() -> None:
    docling = FakeDocling()
    docling.hang = True
    guard, _, _ = _guard(4096 * MIB, SETTLED_WARM, docling=docling)
    result = await asyncio.wait_for(_admit(guard, "long"), timeout=3)
    # not ready: the model term is added, nothing is sampled as settled
    assert guard.stats()["settled_bytes"] is None
    assert isinstance(result, (Ticket, Full))


@pytest.mark.asyncio
async def test_reclaim_runs_only_on_need() -> None:
    reclaimer = FakeReclaimer()
    guard, _, _ = _guard(8 * GIB, SETTLED_WARM, reclaimer=reclaimer)
    assert isinstance(await _admit(guard, "long"), Ticket)
    assert reclaimer.calls == 0
    full, view, _ = _guard(4096 * MIB, 2900 * MIB, reclaimer=FakeReclaimer())
    cure_calls: list[int] = []

    def cure() -> None:
        cure_calls.append(1)
        view.used = SETTLED_WARM

    full._reclaimer = FakeReclaimer(on_reclaim=cure)
    assert isinstance(await _admit(full, "long"), Ticket)
    assert cure_calls == [1]


@pytest.mark.asyncio
async def test_modes() -> None:
    off, view, _ = _guard(1 * GIB, 999 * MIB, mode=Mode.OFF)
    assert await _admit(off, "long") is None and view.reads == 0
    observe, _, _ = _guard(1 * GIB, 999 * MIB, mode=Mode.OBSERVE)
    assert await _admit(observe, "long") is None
    assert observe.stats()["would_refuse"]["never_fits"] + observe.stats()["would_refuse"]["full"] == 1
    assert observe.stats()["in_flight_bytes"] == 0
    unguarded, _, _ = _guard(1 * GIB, 999 * MIB)
    assert await _admit(unguarded, "text") is None  # no measured row: never refused


def test_mode_defaults() -> None:
    cg = "mem=cgroup_v2,cpu=cgroup_v2"
    assert resolve_mode({}, role="parsing", source=cg, workers=1, docling_workers=1)[0] is Mode.ENFORCE
    assert resolve_mode({}, role="all", source=cg, workers=1, docling_workers=1)[0] is Mode.OBSERVE
    assert resolve_mode({}, role="parsing", source="mem=psutil,cpu=os_times", workers=1, docling_workers=1)[0] is Mode.OBSERVE
    assert resolve_mode({}, role="parsing", source="mem=proc_meminfo", workers=1, docling_workers=1)[0] is Mode.OBSERVE
    assert resolve_mode({}, role="parsing", source="mem=cgroup_v1", workers=1, docling_workers=1)[0] is Mode.ENFORCE
    assert resolve_mode({}, role="parsing", source=cg, workers=2, docling_workers=1)[0] is Mode.OBSERVE
    assert resolve_mode({}, role="parsing", source=cg, workers=1, docling_workers=2)[0] is Mode.OBSERVE
    assert resolve_mode({"POD_MEMORY_GUARD": "off"}, role="parsing", source=cg, workers=1, docling_workers=1)[0] is Mode.OFF
    assert resolve_mode({"POD_MEMORY_GUARD": "enforce"}, role="all", source=cg, workers=1, docling_workers=1)[0] is Mode.ENFORCE
    assert resolve_mode({"POD_MEMORY_GUARD": "enforce"}, role="all", source="mem=psutil", workers=1, docling_workers=1)[0] is Mode.OBSERVE


@pytest.mark.asyncio
async def test_an_unreadable_probe_is_blind_not_an_outage() -> None:
    guard, view, clock = _guard(4096 * MIB, SETTLED_WARM)
    assert isinstance(await _admit(guard, "long"), Ticket)
    view.blind = True
    assert isinstance(await _admit(guard, "long"), Ticket)  # last good reading
    clock.advance(61)
    assert isinstance(await _admit(guard, "long"), Ticket)  # then admitted blind
    assert guard.stats()["blind"] is True


def test_the_footprint_never_reads_memory_itself() -> None:
    src = pathlib.Path(pod_memory.__file__).read_text()
    tree = ast.parse(src)
    imports = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    imports |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert not any(m.startswith(("psutil", "app.capacity")) for m in imports)
    assert "/proc" not in src and "/sys/" not in src


def test_the_table_footprint_is_the_guards_default() -> None:
    assert TableFootprint().peak_bytes("pdf", 1, 10) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("settled_mib", [1118, 1158, 1349, 1442, 1486, 1489, 1529])
@pytest.mark.parametrize(("pages", "kind"), [(10, "pdf"), (30, "pdf"), (31, "pdf"), (49, "pdf")])
async def test_a_corpus_of_157_kb_pdfs_is_admitted_by_a_2560_pod_that_is_idle(settled_mib: int, pages: int, kind: str) -> None:
    # 157 KB text PDFs of 10 to 49 pages, parsed one at a time at 2560 MiB without a kill (the bench's sequential run):
    # a guard that answers anything but a ticket here fails documents the pod demonstrably parses.
    view = FakeView(2560 * MIB, settled_mib * MIB)
    guard = PodMemoryGuard(view, TableFootprint(), FakeReclaimer(), FakeDocling(), mode=Mode.ENFORCE, clock=Clock())
    result = await guard.admit(kind, 157_000, pages)
    assert isinstance(result, Ticket), (settled_mib, pages, result)


@pytest.mark.asyncio
async def test_a_small_office_file_is_admitted_by_a_2560_pod_that_is_idle() -> None:
    for reader, size in (("docx", 50_000), ("xlsx", 250_000)):
        view = FakeView(2560 * MIB, 1442 * MIB)
        guard = PodMemoryGuard(view, TableFootprint(), FakeReclaimer(), FakeDocling(), mode=Mode.ENFORCE, clock=Clock())
        assert isinstance(await guard.admit(reader, size, None), Ticket), reader


@pytest.mark.asyncio
async def test_a_second_pdf_is_a_429_not_a_terminal_answer_on_a_busy_pod() -> None:
    view = FakeView(2560 * MIB, 1442 * MIB)
    guard = PodMemoryGuard(view, TableFootprint(), FakeReclaimer(), FakeDocling(), mode=Mode.ENFORCE, clock=Clock())
    first = await guard.admit("pdf", 157_000, 49)
    assert isinstance(first, Ticket)
    assert isinstance(await guard.admit("pdf", 157_000, 49), Full)  # the pair does not fit 2560: wait, never fail


@pytest.mark.asyncio
async def test_terminal_only_when_the_lightest_path_cannot_fit_an_idle_pod() -> None:
    # a 1.5 GiB pod: not even a short PDF's Docling parse fits above the pod base and the headroom
    small = PodMemoryGuard(FakeView(1536 * MIB, 1100 * MIB), TableFootprint(), FakeReclaimer(), FakeDocling(), mode=Mode.ENFORCE, clock=Clock())
    assert isinstance(await small.admit("pdf", 157_000, 10), NeverFits)
    # the same pod with a parse in flight: waiting, never terminal
    busy = PodMemoryGuard(FakeView(1536 * MIB, 1100 * MIB), TableFootprint(), FakeReclaimer(), FakeDocling(), mode=Mode.ENFORCE, clock=Clock())
    with busy.unguarded():
        assert isinstance(await busy.admit("pdf", 157_000, 10), Full)
    # a 2560 pod never finds a measured file terminal
    for pages, size in ((10, 30 * MIB), (49, 30 * MIB)):
        pod = PodMemoryGuard(FakeView(2560 * MIB, 1100 * MIB), TableFootprint(), FakeReclaimer(), FakeDocling(), mode=Mode.ENFORCE, clock=Clock())
        assert not isinstance(await pod.admit("pdf", size, pages), NeverFits)


@pytest.mark.asyncio
async def test_a_pdf_the_look_sends_to_ocr_is_priced_by_its_text_route_but_never_terminal() -> None:
    """The text row's measurement does not apply to a PDF that may run OCR (unmeasured): on the pod that refuses the
    same text PDF for good, it is admitted while alone, waits beside another parse, and keeps the text route's price."""
    def pod() -> PodMemoryGuard:
        return PodMemoryGuard(FakeView(1536 * MIB, 1100 * MIB), TableFootprint(), FakeReclaimer(), FakeDocling(),
                              mode=Mode.ENFORCE, clock=Clock())

    assert isinstance(await pod().admit("pdf", 157_000, 10, pdf_route="docling"), NeverFits)  # the text PDF
    alone = pod()
    ticket = await alone.admit("pdf", 157_000, 10, pdf_route="docling", needs_ocr=True)
    assert isinstance(ticket, Ticket)
    assert alone.stats()["in_flight_bytes"] == TableFootprint().peak_bytes("pdf", 157_000, 10, "docling")
    busy = pod()
    with busy.unguarded():
        assert isinstance(await busy.admit("pdf", 157_000, 10, pdf_route="docling", needs_ocr=True), Full)


@pytest.mark.asyncio
@pytest.mark.parametrize("pages", [31, 49])
async def test_an_idle_2560_pod_holding_more_than_the_boundary_waits_and_never_fails_the_file(pages: int) -> None:
    # settled + 871 + 160 <= 2560 admits (1529); one MiB more, or the 1589 MiB seen after a DOCX, answers 429 on an idle pod
    for settled in (1530, 1589, 1700):
        view = FakeView(2560 * MIB, settled * MIB)
        guard = PodMemoryGuard(view, TableFootprint(), FakeReclaimer(), FakeDocling(), mode=Mode.ENFORCE, clock=Clock())
        result = await guard.admit("pdf", 157_000, pages)
        assert isinstance(result, Full), (settled, result)
        assert guard.stats()["undersized"] is False


@pytest.mark.asyncio
async def test_a_second_parse_keeps_the_full_headroom() -> None:
    view = FakeView(2560 * MIB, 1100 * MIB)
    guard = PodMemoryGuard(view, TableFootprint(), FakeReclaimer(), FakeDocling(), mode=Mode.ENFORCE, clock=Clock())
    first = await guard.admit("pdf", 157_000, 10)
    assert isinstance(first, Ticket)
    # with a ticket held the pod is not quiet: 1100 + 542 + 542 + 256 fits, a 49-page PDF beside it does not
    assert isinstance(await guard.admit("pdf", 157_000, 49), Full)


@pytest.mark.asyncio
async def test_a_file_above_every_measured_size_waits_while_others_run_and_is_admitted_when_alone() -> None:
    # 60 MiB is above the sizes the rows were measured at: its price is an extrapolation. A 2560 pod that holds 1500 MiB
    # cannot take it by that price (1500 + 1140 + 160). With another parse in flight it waits (429); alone, nothing frees,
    # a price that is not a measurement never holds back a pod that runs nothing, and never fails for good.
    pod = PodMemoryGuard(FakeView(2560 * MIB, 1500 * MIB), TableFootprint(), FakeReclaimer(), FakeDocling(), mode=Mode.ENFORCE, clock=Clock())
    assert isinstance(await pod.admit("pdf", 60 * MIB, 10), Ticket)
    busy = PodMemoryGuard(FakeView(2560 * MIB, 1500 * MIB), TableFootprint(), FakeReclaimer(), FakeDocling(), mode=Mode.ENFORCE, clock=Clock())
    with busy.unguarded():
        assert isinstance(await busy.admit("pdf", 60 * MIB, 10), Full)


@pytest.mark.asyncio
async def test_the_terminal_sentence_names_at_least_the_documented_minimum() -> None:
    pod = PodMemoryGuard(FakeView(1536 * MIB, 1100 * MIB), TableFootprint(), FakeReclaimer(), FakeDocling(), mode=Mode.ENFORCE, clock=Clock())
    result = await pod.admit("pdf", 157_000, 10)
    assert isinstance(result, NeverFits)
    from app.services.resource_governor.pod_footprint import (
        documented_minimum_limit_bytes,
    )

    assert result.min_limit_bytes >= documented_minimum_limit_bytes()


@pytest.mark.asyncio
@pytest.mark.parametrize("limit_mib", [1536, 1800, 2048, 2560])
@pytest.mark.parametrize(("reader", "size", "pages"), [("pdf", 157_000, 10), ("pdf", 157_000, 49), ("docx", 50_000, None), ("xlsx", 250_000, None)])
async def test_one_pod_never_gives_a_ticket_and_a_terminal_answer_for_the_same_file(limit_mib: int, reader: str, size: int, pages: int | None) -> None:
    answers = set()
    for used in range(1024, 1701, 8):
        pod = PodMemoryGuard(FakeView(limit_mib * MIB, used * MIB), TableFootprint(), FakeReclaimer(), FakeDocling(), mode=Mode.ENFORCE, clock=Clock())
        answers.add(type(await pod.admit(reader, size, pages)).__name__)
    assert not ({"Ticket", "NeverFits"} <= answers), (limit_mib, reader, answers)


@pytest.mark.asyncio
@pytest.mark.parametrize(("reader", "size", "pages"), [("pdf", 200 * MIB, 10), ("pdf", 200 * MIB, 200), ("docx", 400 * MIB, None), ("xlsx", 100 * MIB, None), ("xlsx", 32 * MIB, None), ("pdf", 61 * MIB, 40), ("pdf", 101 * MIB, 40)])
@pytest.mark.parametrize("limit_mib", [2560, 2816, 3072])
async def test_a_file_priced_beyond_every_measurement_is_never_terminal_and_never_a_429_that_cannot_clear(reader: str, size: int, pages: int | None, limit_mib: int) -> None:
    # an idle pod at the measured idle reading: the same price admission uses decides, and an extrapolation is not evidence
    pod = PodMemoryGuard(FakeView(limit_mib * MIB, 1149 * MIB), TableFootprint(), FakeReclaimer(), FakeDocling(), mode=Mode.ENFORCE, clock=Clock())
    result = await pod.admit(reader, size, pages)
    assert isinstance(result, Ticket), result
    # with another parse running the pod waits instead, and never answers for good
    with pod.unguarded():
        assert not isinstance(await pod.admit(reader, size, pages), NeverFits)


@pytest.mark.asyncio
async def test_a_long_pdf_after_a_docx_is_admitted_once_the_idle_workers_are_given_back() -> None:
    # A 2560 MiB pod: the DOCX conversion worker is alive (reading 1599 MiB), the pod is idle. The guard asks the pod to give back
    # what it only keeps warm, reads again (1149 MiB) and admits: a 429 that cannot clear on an idle pod would be a bug.
    view = FakeView(2560 * MIB, 1599 * MIB)
    reclaimer = FakeReclaimer(on_reclaim=lambda: setattr(view, "used", 1149 * MIB))
    pod = PodMemoryGuard(view, TableFootprint(), reclaimer, FakeDocling(), mode=Mode.ENFORCE, clock=Clock())
    assert isinstance(await pod.admit("pdf", 157_000, 49), Ticket)
    assert reclaimer.calls == 1
    assert pod.stats()["settled_bytes"] == 1149 * MIB


@pytest.mark.asyncio
async def test_a_measured_file_on_an_idle_pod_that_cannot_fit_it_after_reclaim_is_admitted_after_five_minutes_with_a_flag() -> None:
    clock = Clock()
    pod = PodMemoryGuard(FakeView(2560 * MIB, 1700 * MIB), TableFootprint(), FakeReclaimer(), FakeDocling(), mode=Mode.ENFORCE, clock=clock)
    assert isinstance(await pod.admit("pdf", 157_000, 49), Full)
    clock.advance(240)
    assert isinstance(await pod.admit("pdf", 157_000, 49), Full)  # four minutes: still waiting
    clock.advance(61)
    result = await pod.admit("pdf", 157_000, 49)
    assert isinstance(result, Ticket) and pod.stats()["persistently_full"] is True

    # one old refusal an hour ago is not five minutes of evidence: a new run of refusals starts its own clock
    pod2 = PodMemoryGuard(FakeView(2560 * MIB, 1700 * MIB), TableFootprint(), FakeReclaimer(), FakeDocling(), mode=Mode.ENFORCE, clock=clock)
    assert isinstance(await pod2.admit("pdf", 157_000, 49), Full)
    clock.advance(3600)
    assert isinstance(await pod2.admit("pdf", 157_000, 49), Full)


@pytest.mark.asyncio
async def test_no_terminal_answer_while_docling_reports_a_conversion_running_or_for_a_price_that_fits() -> None:
    clock = Clock()
    busy = FakeDocling()
    busy.state = DoclingView(True, True, "a", busy=True)
    pod = PodMemoryGuard(FakeView(2560 * MIB, 1700 * MIB), TableFootprint(), FakeReclaimer(), busy, mode=Mode.ENFORCE, clock=clock)
    for _ in range(8):
        clock.advance(60)
        assert not isinstance(await pod.admit("pdf", 157_000, 49), NeverFits)
    # a 100 MiB 20-page PDF (priced beyond every measurement) is never a terminal answer, whatever the pod holds
    fits = PodMemoryGuard(FakeView(3072 * MIB, 1489 * MIB), TableFootprint(), FakeReclaimer(), FakeDocling(), mode=Mode.ENFORCE, clock=clock)
    for _ in range(8):
        clock.advance(60)
        assert not isinstance(await fits.admit("pdf", 100 * MIB, 20), NeverFits)


@pytest.mark.asyncio
async def test_a_fallback_is_priced_when_it_starts_and_refused_when_the_pod_cannot_hold_it() -> None:
    from app.services.resource_governor.pod_footprint import fallback_pdf_bytes
    from app.services.resource_governor.pod_memory import (
        FallbackDeclined,
        PodMemoryFull,
        bind_fallback_memory,
        request_fallback_memory,
        unbind_fallback_memory,
    )

    await request_fallback_memory(10**12)  # nothing bound: no check
    view = FakeView(2560 * MIB, 1156 * MIB)
    pod = PodMemoryGuard(view, TableFootprint(), FakeReclaimer(), FakeDocling(), mode=Mode.ENFORCE, clock=Clock())
    ticket = await pod.admit("pdf", 42_000, 30)
    assert isinstance(ticket, Ticket)
    before = ticket.nbytes
    token = bind_fallback_memory(lambda extra: pod.extend(ticket, extra))
    try:
        await request_fallback_memory(fallback_pdf_bytes(42_000))  # 1156 + 940 + headroom fits 2560
        assert ticket.nbytes == before + fallback_pdf_bytes(42_000)
        assert pod.stats()["in_flight_bytes"] == ticket.nbytes
        view.used = 1469 * MIB  # Docling kept what it grew
        with pytest.raises(FallbackDeclined):  # alone in the pod: waiting frees nothing, the fallback is skipped (no 429 loop)
            await request_fallback_memory(fallback_pdf_bytes(42_000))  # 1469 + 940 + 160 > 2560
        other = await pod.admit("pdf", 42_000, 30)  # another parse in flight: now waiting may help
        if isinstance(other, Ticket):
            with pytest.raises(PodMemoryFull):
                await request_fallback_memory(fallback_pdf_bytes(42_000))
    finally:
        unbind_fallback_memory(token)
    ticket.release()
    assert pod.stats()["in_flight_bytes"] == 0


def test_the_fallback_price_covers_the_measured_growth() -> None:
    from app.services.resource_governor.pod_footprint import fallback_pdf_bytes

    assert fallback_pdf_bytes(42_000) >= 936 * MIB


@pytest.mark.asyncio
async def test_extend_reclaims_before_it_declines() -> None:
    view = FakeView(2560 * MIB, 1156 * MIB)
    reclaimer = FakeReclaimer(on_reclaim=lambda: setattr(view, "used", 1149 * MIB))
    pod = PodMemoryGuard(view, TableFootprint(), reclaimer, FakeDocling(), mode=Mode.ENFORCE, clock=Clock())
    ticket = await pod.admit("pdf", 42_000, 30)
    assert isinstance(ticket, Ticket)
    view.used = 1700 * MIB  # something the pool or the worker holds that reclaim gives back
    assert await pod.extend(ticket, 700 * MIB) is not None or reclaimer.calls == 1
    view.used = 1700 * MIB
    reclaimer.calls = 0
    result = await pod.extend(ticket, 700 * MIB)
    assert reclaimer.calls == 1 and result is None  # 1149 + 700 + 256 fits after the reclaim


@pytest.mark.asyncio
async def test_extend_alone_uses_the_idle_headroom_and_with_others_the_full_one() -> None:
    from app.services.resource_governor.pod_memory import FallbackDeclined

    limit, used = 3072 * MIB, 1100 * MIB
    extra = limit - 160 * MIB - used  # fits against the idle headroom (160), not against the full one (256)
    pod = PodMemoryGuard(FakeView(limit, used), TableFootprint(), FakeReclaimer(), FakeDocling(), mode=Mode.ENFORCE, clock=Clock())
    held = await pod.admit("pdf", 42_000, 30)
    assert isinstance(held, Ticket)
    assert await pod.extend(held, extra) is None
    pod2 = PodMemoryGuard(FakeView(limit, used), TableFootprint(), FakeReclaimer(), FakeDocling(), mode=Mode.ENFORCE, clock=Clock())
    a = await pod2.admit("pdf", 42_000, 30)
    b = await pod2.admit("pdf", 42_000, 30)
    assert isinstance(a, Ticket) and isinstance(b, Ticket)
    refused = await pod2.extend(a, extra)
    assert isinstance(refused, Full) and not isinstance(refused, FallbackDeclined)


@pytest.mark.asyncio
async def test_extend_counts_the_other_tickets() -> None:
    # 3072 pod at 1100 MiB; another parse's ticket (542) has not grown yet. A 1300 MiB extension fits `used` alone
    # (1100 + 1300 + 256) and does not fit once the other ticket counts.
    pod = PodMemoryGuard(FakeView(3072 * MIB, 1100 * MIB), TableFootprint(), FakeReclaimer(), FakeDocling(), mode=Mode.ENFORCE, clock=Clock())
    a = await pod.admit("pdf", 42_000, 30)
    b = await pod.admit("pdf", 42_000, 30)
    assert isinstance(a, Ticket) and isinstance(b, Ticket)
    assert isinstance(await pod.extend(a, 1300 * MIB), Full)


@pytest.mark.asyncio
async def test_a_docling_restart_restarts_the_five_minutes() -> None:
    clock = Clock()
    docling = FakeDocling(start_id="a")
    pod = PodMemoryGuard(FakeView(2560 * MIB, 1700 * MIB), TableFootprint(), FakeReclaimer(), docling, mode=Mode.ENFORCE, clock=clock)
    for _ in range(4):
        assert isinstance(await pod.admit("pdf", 157_000, 49), Full)
        clock.advance(60)
    docling.state = DoclingView(True, True, "b")  # Docling restarted: what the pod held before is not evidence now
    for _ in range(3):
        assert isinstance(await pod.admit("pdf", 157_000, 49), Full)
        clock.advance(60)


@pytest.mark.asyncio
async def test_a_failed_docling_health_read_does_not_restart_the_five_minutes() -> None:
    # A health read that fails or times out has no start id. It is not a restart: the same Docling answering again must
    # not start the five minutes over, or one blip keeps a quiet, full pod refusing a measured file for ever.
    clock = Clock()
    docling = FakeDocling(start_id="a")
    pod = PodMemoryGuard(FakeView(2560 * MIB, 1700 * MIB), TableFootprint(), FakeReclaimer(), docling, mode=Mode.ENFORCE, clock=clock)
    for _ in range(4):
        assert isinstance(await pod.admit("pdf", 157_000, 49), Full)
        clock.advance(60)
    docling.state = DoclingView(False, False, None)  # one failed health read
    assert isinstance(await pod.admit("pdf", 157_000, 49), Full)
    docling.state = DoclingView(True, True, "a")  # the same Docling answers again
    clock.advance(60)
    result = await pod.admit("pdf", 157_000, 49)
    assert isinstance(result, Ticket) and pod.stats()["persistently_full"] is True


@pytest.mark.asyncio
async def test_the_terminal_answer_comes_from_the_pods_base_and_names_a_limit_above_the_pods_own() -> None:
    # 1536 MiB: a fresh pod (base 1024 + 542 + 160) cannot hold a 30-page PDF, whatever the pod holds now
    pod = PodMemoryGuard(FakeView(1536 * MIB, 1100 * MIB), TableFootprint(), FakeReclaimer(), FakeDocling(), mode=Mode.ENFORCE, clock=Clock())
    result = await pod.admit("pdf", 157_000, 30)
    assert isinstance(result, NeverFits) and result.min_limit_bytes > 1536 * MIB
    # a pod that holds only leftovers (4 GiB at 3500 MiB) is never answered terminally: a fresh pod of that size admits
    clock = Clock()
    big = PodMemoryGuard(FakeView(4096 * MIB, 3500 * MIB), TableFootprint(), FakeReclaimer(), FakeDocling(), mode=Mode.ENFORCE, clock=clock)
    for _ in range(7):
        assert not isinstance(await big.admit("pdf", 157_000, 49), NeverFits)
        clock.advance(60)


@pytest.mark.asyncio
async def test_a_caller_that_retries_every_ten_minutes_still_gets_its_document_in() -> None:
    clock = Clock()
    pod = PodMemoryGuard(FakeView(2560 * MIB, 1700 * MIB), TableFootprint(), FakeReclaimer(), FakeDocling(), mode=Mode.ENFORCE, clock=clock)
    result = None
    for _ in range(4):
        result = await pod.admit("pdf", 157_000, 49)
        if isinstance(result, Ticket):
            break
        clock.advance(600)
    assert isinstance(result, Ticket) and pod.stats()["persistently_full"] is True


@pytest.mark.asyncio
async def test_extend_does_not_call_the_pod_alone_while_docling_converts_for_nobody() -> None:
    from app.services.resource_governor.pod_memory import FallbackDeclined

    docling = FakeDocling()
    docling.state = DoclingView(True, True, "a", busy=True)
    pod = PodMemoryGuard(FakeView(2560 * MIB, 1100 * MIB), TableFootprint(), FakeReclaimer(), docling, mode=Mode.ENFORCE, clock=Clock())
    held = await pod.admit("pdf", 42_000, 30)
    assert isinstance(held, Ticket)
    refused = await pod.extend(held, 1800 * MIB)
    assert isinstance(refused, Full) and not isinstance(refused, FallbackDeclined)  # waiting may free the memory Docling holds


@pytest.mark.asyncio
async def test_observe_mode_only_reads_memory() -> None:
    """Observe: no reclaim, no call to Docling, no ticket, no change to the pod; it only counts what it would refuse."""
    docling = FakeDocling()
    calls = {"view": 0}
    original = docling.view

    async def counting_view() -> DoclingView:
        calls["view"] += 1
        return await original()

    docling.view = counting_view  # type: ignore[method-assign]
    reclaimer = FakeReclaimer()
    view = FakeView(2560 * MIB, 2400 * MIB)
    pod = PodMemoryGuard(view, TableFootprint(), reclaimer, docling, mode=Mode.OBSERVE, clock=Clock())
    for _ in range(5):
        assert await pod.admit("pdf", 157_000, 49) is None
    assert reclaimer.calls == 0 and calls["view"] == 0
    assert pod.stats()["would_refuse"]["full"] == 5 and pod.stats()["in_flight_bytes"] == 0
    assert view.reads == 5  # one read each, no second read after a reclaim


@pytest.mark.asyncio
async def test_a_docling_conversion_stuck_for_ten_minutes_is_flagged_and_the_answer_is_bounded() -> None:
    clock = Clock()
    docling = FakeDocling()
    docling.state = DoclingView(True, True, "a", busy=True)
    pod = PodMemoryGuard(FakeView(2560 * MIB, 1700 * MIB), TableFootprint(), FakeReclaimer(), docling, mode=Mode.ENFORCE, clock=clock)
    for _ in range(10):  # nine minutes: a busy Docling is a pod that is not idle
        assert isinstance(await pod.admit("pdf", 157_000, 49), Full)
        clock.advance(60)
    assert pod.stats()["docling_stuck"] is False
    clock.advance(120)
    assert isinstance(await pod.admit("pdf", 157_000, 49), Full) and pod.stats()["docling_stuck"] is True
    clock.advance(301)  # then the ordinary five minutes of an idle pod, and the document is let in with the flags
    assert isinstance(await pod.admit("pdf", 157_000, 49), Ticket)
    assert pod.stats()["persistently_full"] is True


def _leftovers_pod(used_mib: int = 1560, limit_mib: int = 2560, docling: FakeDocling | None = None) -> tuple[PodMemoryGuard, FakeView, Clock]:
    clock = Clock()
    view = FakeView(limit_mib * MIB, used_mib * MIB)
    pod = PodMemoryGuard(view, TableFootprint(), FakeReclaimer(), docling or FakeDocling(), mode=Mode.ENFORCE, clock=clock)
    return pod, view, clock


@pytest.mark.asyncio
async def test_the_five_minutes_are_paid_once_not_by_every_file() -> None:
    """A pod that holds leftovers: a short PDF that fits, or a second caller, does not restart the wait of the long PDF."""
    pod, _, clock = _leftovers_pod()
    assert isinstance(await pod.admit("pdf", 157_000, 49), Full)  # the first refusal starts the clock
    clock.advance(301)
    first = await pod.admit("pdf", 157_000, 49)
    assert isinstance(first, Ticket) and pod.stats()["persistently_full"] is True
    # a second long PDF arrives while the first runs: it waits for the pod to be alone, not for five more minutes
    assert isinstance(await pod.admit("pdf", 157_000, 49), Full)
    first.release()
    second = await pod.admit("pdf", 157_000, 49)
    assert isinstance(second, Ticket)
    second.release()
    # a short PDF that fits is an ordinary admission; the next long PDF still goes in at once
    short = await pod.admit("pdf", 42_000, 30)
    assert isinstance(short, Ticket)
    short.release()
    again = await pod.admit("pdf", 157_000, 49)
    assert isinstance(again, Ticket)


@pytest.mark.asyncio
async def test_a_docling_restart_still_restarts_the_wait_on_a_pod_with_leftovers() -> None:
    docling = FakeDocling()
    pod, _, clock = _leftovers_pod(docling=docling)
    assert isinstance(await pod.admit("pdf", 157_000, 49), Full)
    clock.advance(200)
    docling.state = DoclingView(True, True, "b")  # Docling restarted: the leftovers are gone with it
    assert isinstance(await pod.admit("pdf", 157_000, 49), Full)
    clock.advance(200)
    assert isinstance(await pod.admit("pdf", 157_000, 49), Full)


@pytest.mark.asyncio
async def test_a_file_that_only_fits_alone_keeps_its_place_in_line_behind_a_steady_stream() -> None:
    pod, view, clock = _leftovers_pod(used_mib=1349)
    stream = await pod.admit("pdf", 42_000, 30)  # caller A's file is running
    assert isinstance(stream, Ticket)
    waiter_refused = 0
    for _ in range(13):  # B's 49-page PDF retries every 5 s and is refused beside A's file
        assert isinstance(await pod.admit("pdf", 157_000, 49), Full)
        waiter_refused += 1
        clock.advance(5)
    stream.release()
    # A's next file arrives before B's retry: it makes way for B, which has waited more than a minute
    next_of_a = await pod.admit("pdf", 42_000, 30)
    assert isinstance(next_of_a, Full)
    assert isinstance(await pod.admit("pdf", 157_000, 49), Ticket)  # B's retry: the pod is alone and it goes in
    assert waiter_refused == 13


@pytest.mark.asyncio
async def test_a_waiter_that_stays_away_or_waits_too_long_does_not_hold_the_line() -> None:
    pod, _, clock = _leftovers_pod(used_mib=1349)
    stream = await pod.admit("pdf", 42_000, 30)
    assert isinstance(stream, Ticket)
    for _ in range(14):
        await pod.admit("pdf", 157_000, 49)
        clock.advance(5)
    stream.release()
    clock.advance(130)  # B has not come back for more than two minutes: forgotten
    other = await pod.admit("pdf", 42_000, 30)
    assert isinstance(other, Ticket)
    other.release()
    # a waiter that keeps coming back for ten minutes without getting in stops being served first
    pod2, _, clock2 = _leftovers_pod(used_mib=1349, limit_mib=2816)
    stream2 = await pod2.admit("pdf", 42_000, 30)
    assert isinstance(stream2, Ticket)
    for _ in range(130):
        await pod2.admit("pdf", 157_000, 49)
        clock2.advance(5)
    assert isinstance(await pod2.admit("pdf", 30_000, 10), Ticket)  # beside A's file: 1349 + 541 + 541 + 256 fits at 2816


@pytest.mark.asyncio
async def test_a_fallback_that_runs_unpriced_is_on_the_ledger_so_no_second_parse_starts_beside_it() -> None:
    from app.services.resource_governor.pod_memory import FallbackDeclined

    pod, view, _ = _leftovers_pod(used_mib=1200)
    held = await pod.admit("pdf", 42_000, 30)
    assert isinstance(held, Ticket)
    view.used = 1513 * MIB  # Docling failed and kept 313 MiB
    assert isinstance(await pod.extend(held, 940 * MIB), FallbackDeclined)
    assert pod.stats()["in_flight_bytes"] >= 940 * MIB
    assert isinstance(await pod.admit("docx", 48_000, None), Full)  # beside the fallback: it waits
    held.release()
    assert pod.stats()["in_flight_bytes"] == 0


@pytest.mark.asyncio
async def test_an_unpriced_file_admitted_alone_is_charged_so_a_second_file_waits() -> None:
    pod, _, _ = _leftovers_pod(used_mib=1349)
    big = await pod.admit("xlsx", 32 * MIB, None)
    assert isinstance(big, Ticket) and pod.stats()["admitted_alone"]["unpriced"] == 1
    assert pod.stats()["in_flight_bytes"] > 0
    assert isinstance(await pod.admit("xlsx", 32 * MIB, None), Full)
    big.release()
    assert isinstance(await pod.admit("xlsx", 32 * MIB, None), Ticket)


@pytest.mark.asyncio
async def test_an_unpriced_admission_is_logged_even_just_after_a_refusal(caplog: pytest.LogCaptureFixture) -> None:
    import logging

    from tests.support.log_capture import logged_line

    caplog.set_level(logging.WARNING, logger="pod_memory_test")
    logger = logging.getLogger("pod_memory_test")
    clock = Clock()
    pod = PodMemoryGuard(FakeView(2560 * MIB, 1600 * MIB), TableFootprint(), FakeReclaimer(), FakeDocling(), mode=Mode.ENFORCE, clock=clock, logger=logger)
    with pod.unguarded():
        assert isinstance(await pod.admit("pdf", 157_000, 49), Full)  # a refusal, logged
    clock.advance(1)
    assert isinstance(await pod.admit("xlsx", 32 * MIB, None), Ticket)
    assert logged_line(caplog.records, logging.WARNING, "parse.refused_memory").reason == "full"
    logged_line(caplog.records, logging.WARNING, "parse.admitted_unpriced")


@pytest.mark.asyncio
async def test_docling_not_reporting_its_models_for_ten_minutes_on_a_pod_that_holds_a_base_is_flagged_and_bounded() -> None:
    docling = FakeDocling(ready=True, loaded=False)
    pod, _, clock = _leftovers_pod(used_mib=1349, limit_mib=2560, docling=docling)
    for _ in range(10):
        assert isinstance(await pod.admit("pdf", 157_000, 49), Full)  # +1 GiB for models it does not say are loaded
        clock.advance(60)
    clock.advance(60)
    result = await pod.admit("pdf", 157_000, 49)
    assert pod.stats()["docling_models_unreported"] is True
    assert isinstance(result, Ticket)  # 1349 + 871 + 256 fits once the model term is not added


@pytest.mark.asyncio
async def test_a_busy_report_that_flickers_does_not_hide_a_stuck_conversion() -> None:
    docling = FakeDocling()
    pod, _, clock = _leftovers_pod(used_mib=1600, docling=docling)
    for _ in range(14):
        docling.state = DoclingView(True, True, "a", busy=True)
        await pod.admit("pdf", 157_000, 49)
        clock.advance(60)
        with pod.unguarded():  # a parse of ours comes and goes between the retries; it must not restart the ten minutes
            assert isinstance(await pod.admit("pdf", 157_000, 49), Full)
    assert pod.stats()["docling_stuck"] is True



@pytest.mark.asyncio
async def test_a_waiter_is_known_by_its_request_so_an_equal_price_stream_does_not_give_its_place_up() -> None:
    """Every small DOCX has the same price: caller A's DOCX files must make way for caller B's DOCX, not clear its place."""
    pod, _, clock = _leftovers_pod(used_mib=1400)
    a = await pod.admit("docx", 70_000, None)
    assert isinstance(a, Ticket)
    for _ in range(13):  # B's DOCX does not fit beside A's (1400 + 460 + 460 + 256 > 2560) and keeps coming back
        assert isinstance(await pod.admit("docx", 48_000, None), Full)
        clock.advance(5)
    a.release()
    assert isinstance(await pod.admit("docx", 70_000, None), Full)  # A's next file makes way
    b = await pod.admit("docx", 48_000, None)
    assert isinstance(b, Ticket)  # B goes in; its place is given up
    b.release()
    assert isinstance(await pod.admit("docx", 70_000, None), Ticket)  # nobody is made to wait for a waiter that is gone


@pytest.mark.asyncio
async def test_a_waiter_that_outlives_ten_minutes_gives_the_place_up_and_another_can_earn_it() -> None:
    pod, _, clock = _leftovers_pod(used_mib=1349, limit_mib=2560)
    stream = await pod.admit("pdf", 42_000, 30)
    assert isinstance(stream, Ticket)
    for _ in range(130):  # 650 s of the same refused request
        await pod.admit("pdf", 157_000, 49)
        clock.advance(5)
    await pod.admit("xlsx", 32 * MIB, None)  # a second kind of waiter is refused too and is no longer shut out
    assert pod._waiting is None or pod._waiting[0] != ("pdf", 157_000, 49)


@pytest.mark.asyncio
async def test_the_unreported_models_state_survives_a_second_callers_requests() -> None:
    docling = FakeDocling(ready=True, loaded=False)
    pod, _, clock = _leftovers_pod(used_mib=1349, docling=docling)
    for _ in range(11):
        got = await pod.admit("pdf", 157_000, 49)
        if isinstance(got, Ticket):
            got.release()
        clock.advance(60)
    assert pod.stats()["docling_models_unreported"] is True
    first = await pod.admit("pdf", 42_000, 30)
    assert isinstance(first, Ticket)
    # a second caller's request arrives while the first parse runs: the state is not cleared by it
    await pod.admit("pdf", 42_000, 30)
    assert pod.stats()["docling_models_unreported"] is True
    first.release()
    docling.state = DoclingView(True, True, "a")  # Docling reports its models: the flag clears
    assert isinstance(await pod.admit("pdf", 42_000, 30), Ticket) and pod.stats()["docling_models_unreported"] is False


@pytest.mark.asyncio
async def test_extend_reads_docling_again_so_a_finished_conversion_does_not_make_the_parse_wait() -> None:
    from app.services.resource_governor.pod_memory import FallbackDeclined

    docling = FakeDocling()
    pod, view, _ = _leftovers_pod(used_mib=1400, docling=docling)
    held = await pod.admit("pdf", 42_000, 30)
    assert isinstance(held, Ticket)
    docling.state = DoclingView(True, True, "a", busy=True)
    assert isinstance(await pod.admit("pdf", 42_000, 30), Full)  # another caller's request saw Docling busy with this parse's conversion
    docling.state = DoclingView(True, True, "a", busy=False)  # the conversion failed and ended
    view.used = 1513 * MIB
    assert isinstance(await pod.extend(held, 940 * MIB), FallbackDeclined)


@pytest.mark.asyncio
async def test_a_ticket_issued_clears_the_stuck_clock() -> None:
    docling = FakeDocling()
    docling.state = DoclingView(True, True, "a", busy=True)
    pod, _, clock = _leftovers_pod(used_mib=1349, limit_mib=4096, docling=docling)
    for _ in range(11):
        got = await pod.admit("pdf", 42_000, 30)  # admitted beside the busy Docling at 4 GiB, each one clears the clock
        assert isinstance(got, Ticket)
        got.release()
        clock.advance(70)
    assert pod.stats()["docling_stuck"] is False


@pytest.mark.asyncio
async def test_extend_on_a_released_ticket_adds_nothing_to_the_ledger() -> None:
    pod, _, _ = _leftovers_pod(used_mib=1200)
    held = await pod.admit("pdf", 42_000, 30)
    assert isinstance(held, Ticket)
    held.release()
    assert await pod.extend(held, 940 * MIB) is None
    assert pod.stats()["in_flight_bytes"] == 0


@pytest.mark.asyncio
async def test_an_unpriced_admission_does_not_start_the_five_minutes_of_a_measured_file() -> None:
    pod, _, clock = _leftovers_pod(used_mib=1560)
    only = await pod.admit("xlsx", 32 * MIB, None)
    assert isinstance(only, Ticket)
    only.release()
    clock.advance(301)
    assert isinstance(await pod.admit("pdf", 157_000, 49), Full)  # the first refusal of this file starts its own five minutes
    assert pod.stats()["persistently_full"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["busy", "no_models"])
async def test_a_request_that_waits_for_docling_does_not_hold_other_files_back(state: str) -> None:
    """Docling converts for nobody (or does not have its models): making way cannot help the waiter, so the stream runs."""
    docling = FakeDocling(ready=True, loaded=(state == "busy"))
    if state == "busy":
        docling.state = DoclingView(True, True, "a", busy=True)
    pod, _, clock = _leftovers_pod(used_mib=1600 if state == "busy" else 600, docling=docling)
    parsed = 0
    for _ in range(120):  # 20 minutes: a stream of DOCX files and a waiter retrying every 5 s
        await pod.admit("pdf", 157_000, 49)
        clock.advance(5)
        got = await pod.admit("docx", 70_000, None)
        if isinstance(got, Ticket):
            parsed += 1
            got.release()
        clock.advance(5)
    assert parsed >= 100, parsed


@pytest.mark.asyncio
async def test_a_flagged_admission_gives_the_waiters_place_up() -> None:
    pod, _, clock = _leftovers_pod(used_mib=1560)
    assert isinstance(await pod.admit("pdf", 157_000, 49), Full)
    clock.advance(301)
    got = await pod.admit("pdf", 157_000, 49)
    assert isinstance(got, Ticket)
    got.release()
    assert pod._waiting is None
    assert isinstance(await pod.admit("pdf", 42_000, 30), Ticket)  # nobody makes way for a waiter that is gone


@pytest.mark.asyncio
async def test_a_docling_restart_clears_the_unreported_models_state() -> None:
    docling = FakeDocling(ready=True, loaded=False)
    pod, _, clock = _leftovers_pod(used_mib=1349, docling=docling)
    for _ in range(11):
        got = await pod.admit("pdf", 157_000, 49)
        if isinstance(got, Ticket):
            got.release()
        clock.advance(60)
    assert pod.stats()["docling_models_unreported"] is True
    docling.state = DoclingView(True, False, "b")  # Docling restarted and is loading again
    await pod.admit("pdf", 157_000, 49)
    assert pod.stats()["docling_models_unreported"] is False


@pytest.mark.asyncio
async def test_extend_unguarded_after_the_parse_ended_adds_nothing() -> None:
    pod, _, _ = _leftovers_pod(used_mib=1200)
    parse = pod.begin_unguarded()
    parse.done()
    assert await pod.extend_unguarded(parse, 460 * MIB) is None
    assert pod.stats()["in_flight_bytes"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("used_mib", [1200, 1700])  # the extension fits / it does not fit and the parse is alone
async def test_a_ticket_released_while_extend_waits_leaves_nothing_on_the_ledger(used_mib: int) -> None:
    docling = FakeDocling()
    pod, _, _ = _leftovers_pod(used_mib=used_mib, docling=docling)
    held = await pod.admit("pdf", 42_000, 30)
    assert isinstance(held, Ticket)
    original = docling.view

    async def view_then_release() -> DoclingView:
        held.release()  # the request ends while extend waits for Docling's answer
        return await original()

    docling.view = view_then_release  # type: ignore[method-assign]
    assert await pod.extend(held, 940 * MIB) is None
    assert pod.stats()["in_flight_bytes"] == 0


def test_the_models_in_child_processes_turn_the_guard_to_observe() -> None:
    import asyncio

    from app.services.parsing.pod_memory_wiring import build_pod_memory_guard
    from app.services.resource_governor.pod_memory import MemoryReading

    class View:
        async def read(self) -> object:
            return MemoryReading(2560 * MIB, 1200 * MIB, "mem=cgroup_v2,cpu=cgroup_v2")

    class Governor:
        def memory_view(self) -> object:
            return View()

    import logging

    async def mode(extra: dict[str, str]) -> str:
        env = {"PIPESHUB_ROLE": "parsing", **extra}
        guard = await build_pod_memory_guard(Governor(), worker_count=1, logger=logging.getLogger("t"), environ=env)  # type: ignore[arg-type]
        return guard.mode.value

    assert asyncio.run(mode({})) == "enforce"
    assert asyncio.run(mode({"LOCAL_DOCLING_PARSE_WORKERS": "1"})) == "enforce"
    for extra in ({"LOCAL_DOCLING_PARSE_WORKERS": "2"}, {"LOCAL_DOCLING_PARSE_WORKERS": " 3 "}, {"LOCAL_DOCLING_PARSE_WORKERS": "auto"}, {"DOCLING_UVICORN_WORKERS": "2"}):
        assert asyncio.run(mode(extra)) == "observe", extra


@pytest.mark.asyncio
async def test_the_same_file_from_two_callers_is_two_requests_and_the_waiter_gets_in() -> None:
    """Copies of one file (same reader, size, pages) from another caller must make way for the one that has waited."""
    pod, _, clock = _leftovers_pod(used_mib=1349)
    stream = await pod.admit("pdf", 42_000, 30, request_key="other-0")
    assert isinstance(stream, Ticket)
    for _ in range(13):  # B's copy of the same 30-page PDF waits beside A's and keeps coming back under its own key
        assert isinstance(await pod.admit("pdf", 157_000, 49, request_key="b"), Full)
        clock.advance(5)
    stream.release()
    # A's next file is a twin of B's by price and shape, but another request: it makes way
    assert isinstance(await pod.admit("pdf", 157_000, 49, request_key="a-next"), Full)
    got = await pod.admit("pdf", 157_000, 49, request_key="b")
    assert isinstance(got, Ticket)


@pytest.mark.asyncio
async def test_twins_in_the_stream_do_not_starve_a_waiter_for_hours() -> None:
    pod, _, clock = _leftovers_pod(used_mib=1349, limit_mib=2560)
    waited = None
    held = None
    for step in range(1200):  # 100 minutes: A sends the same file again and again (each its own request), B retries every 5 s
        if held is None:
            held = await pod.admit("xlsx", 32 * MIB, None, request_key=f"a-{step}")
            if not isinstance(held, Ticket):
                held = None
        got = await pod.admit("xlsx", 32 * MIB, None, request_key="b")
        if isinstance(got, Ticket):
            waited = step * 5
            got.release()
            break
        clock.advance(5)
        if held is not None and step % 4 == 3:
            held.release()
            held = None
    assert waited is not None and waited < 600, waited


@pytest.mark.parametrize(
    ("fraction", "mib", "want"),
    [
        ("1", "256", (0.05, 256 * MIB)),  # a fraction of 1 leaves no limit that holds anything (and divides by zero)
        ("1.5", "inf", (0.05, 256 * MIB)),
        ("nan", "nan", (0.05, 256 * MIB)),
        ("0.1", "300", (0.1, 300 * MIB)),
        ("0", "0", (0.0, 0)),
    ],
)
def test_headroom_settings_are_finite_and_below_the_whole_limit(monkeypatch: pytest.MonkeyPatch, fraction: str, mib: str, want: tuple) -> None:
    monkeypatch.setenv(pod_memory.HEADROOM_FRACTION_ENV, fraction)
    monkeypatch.setenv(pod_memory.HEADROOM_MIB_ENV, mib)
    got = PodMemoryGuard.headroom_settings()
    assert got == want
    guard = PodMemoryGuard(FakeView(4 * GIB, GIB), FOOT, FakeReclaimer(), FakeDocling(), mode=Mode.ENFORCE, fraction=got[0], floor_bytes=got[1])
    assert guard.stats()["documented_minimum_limit_bytes"] > 0


@pytest.mark.asyncio
async def test_memory_is_read_after_docling_says_its_models_are_loaded() -> None:
    view = FakeView(2560 * MIB, 300 * MIB)  # the models are still loading when nothing has asked Docling yet

    class Loading(FakeDocling):
        async def view(self) -> DoclingView:
            view.used = 1600 * MIB  # loaded by the time Docling answers
            return self.state

    guard = PodMemoryGuard(view, FOOT, FakeReclaimer(), Loading(), mode=Mode.ENFORCE, clock=Clock())
    assert isinstance(await _admit(guard, "long"), Full)


@pytest.mark.asyncio
async def test_a_release_during_the_read_does_not_settle_an_older_reading() -> None:
    guard, view, _ = _guard(8 * GIB, SETTLED_WARM)
    held = await _admit(guard, "mid")
    assert isinstance(held, Ticket)
    read = view.read

    async def releasing_read() -> object:
        held.release()  # the reading below still holds the released parse's memory
        return await read()

    view.read = releasing_read  # type: ignore[method-assign]
    view.used = SETTLED_WARM + 1000 * MIB
    assert isinstance(await _admit(guard, "mid"), Ticket)
    assert guard.stats()["settled_bytes"] == SETTLED_WARM  # the reading that still held the released parse is not the base


@pytest.mark.asyncio
async def test_a_reclaim_that_does_not_finish_does_not_hold_admission(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pod_memory, "RECLAIM_TIMEOUT_SECONDS", 0.05)

    class Stalled(FakeReclaimer):
        async def reclaim(self) -> None:
            self.calls += 1
            await asyncio.sleep(3600)

    reclaimer = Stalled()
    guard, view, _ = _guard(2560 * MIB, 2000 * MIB, reclaimer=reclaimer)
    with guard.unguarded():
        decision = await asyncio.wait_for(_admit(guard, "long"), timeout=5)
        assert isinstance(decision, Full) and reclaimer.calls == 1
        assert view.reads == 1  # nothing was confirmed given back: no second read


class _StalledReclaim(FakeReclaimer):
    """A reclaim still inside the pool's shutdown on another thread: it does not return in the guard's bound."""

    async def reclaim(self) -> None:
        self.calls += 1
        await asyncio.sleep(3600)


@pytest.mark.asyncio
async def test_a_fallback_alone_whose_reclaim_did_not_finish_waits_and_is_not_declined(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.resource_governor.pod_memory import FallbackDeclined

    monkeypatch.setattr(pod_memory, "RECLAIM_TIMEOUT_SECONDS", 0.05)
    view = FakeView(2560 * MIB, 1156 * MIB)
    reclaimer = _StalledReclaim()
    pod = PodMemoryGuard(view, TableFootprint(), reclaimer, FakeDocling(), mode=Mode.ENFORCE, clock=Clock())
    ticket = await pod.admit("pdf", 42_000, 30)
    assert isinstance(ticket, Ticket)
    view.used = 1700 * MIB  # an idle pool worker the stalled reclaim is still shutting down
    before = ticket.nbytes
    refused = await asyncio.wait_for(pod.extend(ticket, 940 * MIB), timeout=5)
    assert reclaimer.calls == 1
    # Nothing was confirmed given back: the heavier parser must not start beside the worker (429, not "waiting frees nothing").
    assert isinstance(refused, Full) and not isinstance(refused, FallbackDeclined)
    assert ticket.nbytes == before and pod.refused["fallback_declined"] == 0


@pytest.mark.asyncio
async def test_a_pod_alone_whose_reclaim_did_not_finish_does_not_admit_unpriced(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pod_memory, "RECLAIM_TIMEOUT_SECONDS", 0.05)
    reclaimer = _StalledReclaim()
    pod = PodMemoryGuard(FakeView(2560 * MIB, 2300 * MIB), TableFootprint(), reclaimer, FakeDocling(), mode=Mode.ENFORCE, clock=Clock())
    decision = await asyncio.wait_for(pod.admit("xlsx", 32 * MIB, None), timeout=5)
    assert reclaimer.calls == 1
    assert isinstance(decision, Full) and pod.admitted_alone["unpriced"] == 0
    assert pod.stats()["in_flight_bytes"] == 0


class _JoinStillRunning(FakeReclaimer):
    """PoolReclaimer's shape: the first call drops the idle worker's handle and waits for the process to exit; a call made
    during that wait finds no handle and returns at once, having confirmed nothing."""

    def __init__(self) -> None:
        super().__init__()
        self.exited = asyncio.Event()

    async def reclaim(self) -> None:
        self.calls += 1
        if self.calls == 1:
            await self.exited.wait()


@pytest.mark.asyncio
async def test_a_reclaim_still_waiting_for_a_worker_to_exit_keeps_a_fallback_alone_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.resource_governor.pod_memory import FallbackDeclined

    monkeypatch.setattr(pod_memory, "RECLAIM_TIMEOUT_SECONDS", 0.05)
    view = FakeView(2560 * MIB, 1156 * MIB)
    reclaimer = _JoinStillRunning()
    pod = PodMemoryGuard(view, TableFootprint(), reclaimer, FakeDocling(), mode=Mode.ENFORCE, clock=Clock())
    ticket = await pod.admit("pdf", 42_000, 30)
    assert isinstance(ticket, Ticket)
    view.used = 1700 * MIB  # the worker the first reclaim is still waiting for
    for _ in range(2):  # the second call must not take an instant "nothing to reclaim" for a finished one
        refused = await asyncio.wait_for(pod.extend(ticket, 940 * MIB), timeout=5)
        assert isinstance(refused, Full) and not isinstance(refused, FallbackDeclined)
    assert pod.refused["fallback_declined"] == 0
    reclaimer.exited.set()  # the worker has exited; what is still resident is not the reclaim's to give back
    await asyncio.sleep(0)
    assert isinstance(await asyncio.wait_for(pod.extend(ticket, 940 * MIB), timeout=5), FallbackDeclined)


@pytest.mark.asyncio
async def test_a_reclaim_still_waiting_for_a_worker_to_exit_does_not_admit_unpriced_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pod_memory, "RECLAIM_TIMEOUT_SECONDS", 0.05)
    reclaimer = _JoinStillRunning()
    pod = PodMemoryGuard(FakeView(2560 * MIB, 2300 * MIB), TableFootprint(), reclaimer, FakeDocling(), mode=Mode.ENFORCE, clock=Clock())
    for _ in range(2):
        assert isinstance(await asyncio.wait_for(pod.admit("xlsx", 32 * MIB, None), timeout=5), Full)
    assert pod.admitted_alone["unpriced"] == 0
    reclaimer.exited.set()
    await asyncio.sleep(0)
    assert isinstance(await pod.admit("xlsx", 32 * MIB, None), Ticket)


@pytest.mark.asyncio
async def test_with_no_headroom_configured_the_terminal_answer_uses_the_same_idle_headroom_as_admission() -> None:
    clock = Clock()
    view = FakeView(1700 * MIB, 1200 * MIB)
    guard = PodMemoryGuard(view, TableFootprint(), FakeReclaimer(), FakeDocling(), mode=Mode.ENFORCE, fraction=0.0, floor_bytes=0, clock=clock)
    # A fresh 1700 MiB pod at 1118 MiB admits this PDF with no headroom: one holding 1200 after reclaim is full, not too small.
    decision = await guard.admit("pdf", 157_000, 10)
    assert isinstance(decision, Full)


@pytest.mark.asyncio
async def test_a_refused_fallback_keeps_its_place_through_the_requests_next_admission() -> None:
    clock = Clock()
    view = FakeView(5120 * MIB, SETTLED_WARM)
    guard = PodMemoryGuard(view, FOOT, FakeReclaimer(), FakeDocling(), mode=Mode.ENFORCE, clock=clock)
    first = await guard.admit("mid", 1, None, request_key="a")
    other = await guard.admit("mid", 2, None, request_key="b")
    assert isinstance(first, Ticket) and isinstance(other, Ticket)
    assert isinstance(await guard.extend(first, 2900 * MIB), Full)  # the fallback does not fit beside the other parse
    first.release()  # the route answers 429 and frees the ticket
    clock.advance(1)
    again = await guard.admit("mid", 1, None, request_key="a")  # the retry gets its initial ticket
    assert isinstance(again, Ticket)
    clock.advance(39)
    assert isinstance(await guard.extend(again, 2900 * MIB), Full)
    clock.advance(21)
    assert isinstance(await guard.admit("mid", 3, None, request_key="c"), Full)  # a newcomer makes way
    assert guard.refused["full"] >= 3


@pytest.mark.asyncio
async def test_a_terminal_answer_gives_up_the_requests_place_and_is_logged_after_a_warning(caplog: pytest.LogCaptureFixture) -> None:
    import logging

    from tests.support.log_capture import logged_line

    caplog.set_level(logging.WARNING, logger="pod_memory_terminal")
    foot = FixedFootprint({"huge": 3000 * MIB})
    guard = PodMemoryGuard(FakeView(4096 * MIB, SETTLED_WARM), foot, FakeReclaimer(), FakeDocling(), mode=Mode.ENFORCE,
                           clock=Clock(), logger=logging.getLogger("pod_memory_terminal"))
    with guard.unguarded():
        assert isinstance(await guard.admit("huge", 1, None, request_key="x"), Full)
    assert guard._waiting is not None
    assert isinstance(await guard.admit("huge", 1, None, request_key="x"), NeverFits)
    assert guard._waiting is None
    full = logged_line(caplog.records, logging.WARNING, "parse.refused_memory")
    terminal = logged_line(caplog.records, logging.ERROR, "parse.refused_memory")
    assert full.reason == "full" and terminal.reason == "never_fits"


class _BlockingReclaimer:
    """A reclaim that runs until the test lets it end: an admit is held inside it, with the admission lock."""

    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.go = asyncio.Event()

    async def reclaim(self) -> None:
        self.entered.set()
        await self.go.wait()


@pytest.mark.asyncio
async def test_a_text_route_price_keeps_its_bytes_on_the_ledger_while_another_admit_waits_inside_reclaim() -> None:
    """The pod holds one ``mid`` parse. A holds it. B is refused that room and waits inside the reclaim (holding the admission
    lock) when A's text route is priced again. A's bytes must stay on the ledger until A's own decision: B, re-reading after
    the reclaim, still sees A and is refused, and A keeps its ticket. Given up first, B took a ticket beside A."""
    reclaimer = _BlockingReclaimer()
    guard = PodMemoryGuard(FakeView(3000 * MIB, SETTLED_AFTER_DOCLING), FOOT, reclaimer, FakeDocling(), mode=Mode.ENFORCE, clock=Clock())
    a = await guard.admit("mid", 1, None, request_key="a")
    assert isinstance(a, Ticket)
    b_task = asyncio.create_task(guard.admit("mid", 2, None, request_key="b"))
    await asyncio.wait_for(reclaimer.entered.wait(), 5)
    price_task = asyncio.create_task(guard.price_text_route(a, "mid", 1, None, None))
    for _ in range(5):
        await asyncio.sleep(0)
    reclaimer.go.set()
    b, priced = await asyncio.wait_for(asyncio.gather(b_task, price_task), 15)
    assert isinstance(b, Full), f"B was admitted beside A: {b!r}"
    assert priced is None and a.nbytes == 1000 * MIB
    assert guard._tickets == 1000 * MIB


@pytest.mark.asyncio
async def test_a_text_route_price_that_is_refused_gives_its_bytes_back() -> None:
    guard, view, _ = _guard(3000 * MIB, SETTLED_AFTER_DOCLING)
    a = await guard.admit("mid", 1, None, request_key="a")
    assert isinstance(a, Ticket)
    view.used = 2500 * MIB  # the pod filled up since: A's text route no longer fits
    refused = await guard.price_text_route(a, "mid", 1, None, None)
    assert isinstance(refused, (Full, NeverFits))
    assert a.nbytes == 0 and guard._tickets == 0
    a.release()
    assert guard._tickets == 0
