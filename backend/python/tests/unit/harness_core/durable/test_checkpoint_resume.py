"""A run resumed from its yield checkpoint reads the session's journal once and folds only what came after it.

The ledger needs the session's whole stream and a restore this run's events; each used to read the stream again on top
of the read past the checkpoint, so a checkpoint made a resume read more than a fold from the start.
"""

from __future__ import annotations

import dataclasses
from typing import TYPE_CHECKING, Any, override

from harness_core.engines.durable.ledger import ItemLabelLedger
from harness_core.kernel.durable import driver as durable_driver

from .support import RUN, SESSION, World, reply, scripted

if TYPE_CHECKING:
    from collections.abc import Sequence

    import pytest

    from harness_core.journal import JournalEvent

PRIOR_RUNS = 20


class _Ledger(ItemLabelLedger):
    def __init__(self) -> None:
        super().__init__()
        self.seqs: list[int] = []

    @override
    def apply(self, events: Sequence[JournalEvent]) -> None:
        self.seqs.extend(e.seq for e in events)
        super().apply(events)


class _Restore:
    """Records the events it is given, and how many journal reads the load had made by then."""

    def __init__(self, reads: list[int]) -> None:
        self.events: list[tuple[int, str]] = []
        self._reads = reads
        self.reads_before: int | None = None

    async def restore(self, events: Sequence[JournalEvent]) -> None:
        self.reads_before = len(self._reads)
        self.events = [(e.seq, e.type) for e in events]


async def _yielded_after_a_long_session() -> World:
    world = World()
    for i in range(PRIOR_RUNS):
        world.admit(f"prior{i}", text=f"question {i}")
        _, port = scripted(reply("", ("lookup", {"q": str(i)})), reply(f"answer {i}"))
        assert (await world.run(world.kernel(port), f"prior{i}")).status == "completed"
    world.admit()
    _, port = scripted(reply("", ("lookup", {"q": "a"})))
    kernel = world.kernel(port)
    world.on_read = lambda _w: kernel.request_drain()
    assert (await world.run(kernel)).status == "yielded"
    world.on_read = None
    return world


async def _resume(
    world: World, monkeypatch: pytest.MonkeyPatch, *, from_checkpoint: bool
) -> tuple[list[JournalEvent], list[int], list[int], _Ledger, _Restore]:
    """Resume the yielded run; the stream as claimed, then each read's and each fold's event count."""
    reads: list[int] = []
    folded: list[int] = []
    journal_read = world.journal.read
    fold_run = durable_driver.fold_run

    async def counted_read(stream_id: str, **kwargs: Any) -> list[JournalEvent]:  # noqa: ANN401
        events = await journal_read(stream_id, **kwargs)
        reads.append(len(events))
        return events

    def counted_fold(events: Sequence[JournalEvent], **kwargs: Any) -> Any:  # noqa: ANN401
        folded.append(len(events))
        return fold_run(events, **kwargs)

    claim = await world.claim()
    assert claim.checkpoint_ref is not None
    stream = world.journal.events(SESSION)
    if not from_checkpoint:
        claim = dataclasses.replace(claim, checkpoint_ref=None)
    ledger, restore = _Ledger(), _Restore(reads)
    _, port = scripted(reply("done"))
    with monkeypatch.context() as patch:
        patch.setattr(world.journal, "read", counted_read)
        patch.setattr(durable_driver, "fold_run", counted_fold)
        done = await world.kernel(port, ledger=ledger, restore=restore).run_claimed(claim)
    assert done.status == "completed"
    return stream, reads, folded, ledger, restore


async def test_a_resume_from_a_checkpoint_reads_the_stream_once_and_folds_only_past_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = await _yielded_after_a_long_session()
    ref = world.journal.checkpoint_ref(RUN)
    assert ref is not None
    checkpoint = await world.checkpoints.load(ref)
    assert checkpoint is not None

    stream, reads, folded, ledger, restore = await _resume(world, monkeypatch, from_checkpoint=True)
    past = [e for e in stream if e.seq > checkpoint.seq]

    # The load: one read of the whole stream and no other, then only the events past the checkpoint are folded.
    assert restore.reads_before == 1
    assert reads[0] == len(stream)
    assert len([n for n in reads if n == len(stream)]) == 1
    assert folded[0] == len(past)
    assert len(past) * 10 < len(stream)
    # The ledger saw every event of the session once, and the restore this run's events up to the head.
    assert ledger.seqs[: len(stream)] == [e.seq for e in stream]
    assert restore.events == [(e.seq, e.type) for e in stream if e.run_id == RUN]


async def test_a_checkpointed_resume_restores_what_a_fold_from_the_start_restores(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folds: dict[bool, tuple[int, list[tuple[int, str]], list[int], int]] = {}
    for from_checkpoint in (True, False):
        world = await _yielded_after_a_long_session()
        stream, reads, folded, ledger, restore = await _resume(world, monkeypatch, from_checkpoint=from_checkpoint)
        folds[from_checkpoint] = (folded[0], restore.events, ledger.seqs[: len(stream)], reads[0])
    with_checkpoint, from_start = folds[True], folds[False]
    assert with_checkpoint[1:] == from_start[1:]
    assert with_checkpoint[0] * 10 < from_start[0]
