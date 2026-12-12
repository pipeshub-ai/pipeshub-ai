"""WP70-DONE: an engine that ends its turn normally ("done") with the requested file still a placeholder.

DEEPFINISH's placeholder failure without a limit: the turn completes, the controller finalized every draft, and the
178-byte placeholder stood as the deliverable. The run now writes the file from what was gathered (the wrap-up, on its
reserve), publishes it final over the placeholder, and says so; without a wrap-up answer the placeholder stays a draft
and the answer says the file is not written yet.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest

from harness_core.effects.types import ToolExecution
from harness_core.engines.durable import kernel as kernel_mod
from harness_core.engines.outcome.briefing import BRIEFING, OUTCOME_KEY, ChildReport
from harness_core.engines.outcome.ledger import OutcomeLedger
from harness_core.engines.outcome.outcome import (
    UNFINISHED,
    Delivered,
    Partial,
    outcome_wire,
    settle,
)
from harness_core.engines.outcome.presenter import PRESENTER
from harness_core.interactions.ports import RunBinding
from harness_core.kernel.core.turn_limit import is_cut_short_fallback
from harness_core.testing.engines.durable import (
    ORG,
    SESSION,
    EngineWorld,
    ScriptedEngineAdapter,
    engine_profile,
    engine_run_spec,
)
from harness_core.testing.engines.scripted_wrap_up import ScriptedWrapUp
from harness_core.workspace.types import ObjectScope

if TYPE_CHECKING:
    from collections.abc import Sequence

    from harness_core.effects.types import ToolContext
    from harness_core.engines.durable.ports import GatheredResult
    from harness_core.kernel.core.messages import ToolCall
    from harness_core.kernel.core.turn_limit import CutShort

RUN = "run-wp70-done"
REQUEST = "Research Onyx's connectors. Cite every finding with its URL. Write the report as report.md in your output folder."


async def _fetch(call: ToolCall, ctx: ToolContext) -> ToolExecution:
    del ctx
    url = str(call.arguments.get("url"))
    page = {"ok": True, "url": url, "title": "Onyx docs", "blocks": [{"type": "text", "content": f"Fact at {url}."}]}
    return ToolExecution(status="ok", content=json.dumps(page))


def _script() -> str:
    reads = [f'tool lookup {json.dumps({"url": f"https://docs.onyx.app/page-{n}"})}' for n in range(3)]
    return "\n".join([REQUEST, "write out/report.md Research in progress.", *reads, "say done"])


def _world(wrap_up: ScriptedWrapUp | None) -> EngineWorld:
    return EngineWorld(
        adapter=ScriptedEngineAdapter(), handlers={"lookup": _fetch},
        wrap_up=(lambda claim: wrap_up) if wrap_up is not None else None,
    )


async def _run(world: EngineWorld) -> str:
    world.admit(RUN, _script(), spec=engine_run_spec(engine_profile(max_steps=40)))
    assert (await world.attempt(RUN)).status == "completed"
    return await world.plain_answer(RUN)


async def _report(world: EngineWorld) -> tuple[str, int, str]:
    binding = RunBinding(ORG, SESSION, RUN)
    stored = await world.artifacts.find_by_name(binding, "report.md")
    assert stored is not None
    content = await world.artifacts.content(binding, stored.artifact_id, stored.version)
    return stored.lifecycle, stored.version, content.decode("utf-8")


async def test_wp70_done_a_placeholder_at_a_normal_end_becomes_the_cited_report() -> None:
    wrap_up = ScriptedWrapUp()
    world = _world(wrap_up)
    answer = await _run(world)
    completed = [e.data for e in world.events(RUN) if e.type == "run.completed"]
    assert completed == [{"outcome": "answered"}], "a normal end, not a limit"
    lifecycle, version, report = await _report(world)
    assert lifecycle == "final" and version >= 2 and "Research in progress" not in report
    assert "[source](https://docs.onyx.app/page-0)" in report
    assert len(wrap_up.prompts) == 1 and "Fact at https://docs.onyx.app/page-2." in wrap_up.prompts[0]
    assert "**report.md**" in answer and "[source](https://docs.onyx.app/page-0)" in answer
    assert answer.strip() != "done"
    head = await world.store.head(ObjectScope(ORG), f"ws:{SESSION}")
    assert "notes/handoff.json" in head.files, "continue can extend it"


async def test_wp70_done_without_a_wrap_up_the_placeholder_stays_a_draft_and_the_answer_says_so() -> None:
    world = _world(None)
    answer = await _run(world)
    lifecycle, version, report = await _report(world)
    assert (lifecycle, version) == ("draft", 1) and "Research in progress" in report
    assert answer.startswith("**report.md isn't written yet.**") and "https://docs.onyx.app/page-0" in answer
    assert '"continue"' in answer


async def test_wp70_done_a_real_report_at_a_normal_end_is_left_as_the_engine_wrote_it() -> None:
    wrap_up = ScriptedWrapUp()
    world = _world(wrap_up)
    body = "Onyx " * 400
    world.admit(RUN, "\n".join([REQUEST, f"write out/report.md {body}", "say done"]), spec=engine_run_spec(engine_profile(max_steps=40)))
    assert (await world.attempt(RUN)).status == "completed"
    assert wrap_up.prompts == []
    lifecycle, _, report = await _report(world)
    assert lifecycle == "final" and report.startswith("Onyx")


def test_wp70_done_what_a_normal_end_still_owes() -> None:
    from harness_core.engines.outcome.deliverable import resolve_deliverable
    from harness_core.engines.outcome.ledger import (
        PLACEHOLDER_MAX_BYTES,
        OutcomeLedger,
        is_placeholder_text,
        workspace_artifacts,
    )
    from harness_core.workspace.types import ObjectRef, WorkspaceFile

    def owed_at_end(request: str, files: dict[str, WorkspaceFile]) -> str | None:
        deliverable = resolve_deliverable(request)
        return OutcomeLedger(workspace_artifacts(files, 1, deliverable)).owed_at_end(deliverable)

    def file(path: str, size: int) -> WorkspaceFile:
        return WorkspaceFile(path, ObjectRef(f"o-{path}", "h", size))

    # Only a file the request names: "a file" answered in the chat, or at the person's path, is the engine's call.
    assert owed_at_end("Make a file of the open bugs.", {}) is None
    assert owed_at_end(REQUEST, {}) == "report.md"
    assert owed_at_end("Make location-summary.csv from it.", {}) == "location-summary.csv"
    assert owed_at_end(REQUEST, {"out/x.md": file("out/x.md", PLACEHOLDER_MAX_BYTES)}) is None
    assert owed_at_end(REQUEST, {"docs/report.md": file("docs/report.md", PLACEHOLDER_MAX_BYTES)}) is None
    # A small file is owed by size; the kernel then reads it: a short real file stands, a placeholder does not.
    assert is_placeholder_text("Research in progress. Final report will follow.")
    assert is_placeholder_text("  ") and is_placeholder_text("TODO")
    assert not is_placeholder_text("Location,Headcount\nLisbon,14\n") and not is_placeholder_text("quarterly")


async def test_wp70_done_an_expired_approval_settles_the_end_as_a_normal_end_does() -> None:
    """APPROVAL-DEADLINE: the turn gathered its sources, left report.md a placeholder and asked for a call nobody
    approved. When the approval expires, the run's end is settled as a normal end is: the wrap-up writes the report,
    and the answer is that report, not the turn's "waiting"."""
    wrap_up = ScriptedWrapUp()
    world = EngineWorld(
        adapter=ScriptedEngineAdapter(), handlers={"lookup": _fetch}, approvals={"create": "ask"},
        wrap_up=lambda claim: wrap_up,
    )
    script = _script().replace("say done", 'tool create {"name": "a"}\nsay waiting')
    world.admit(RUN, script, spec=engine_run_spec(engine_profile(max_steps=40)))
    asked = await world.attempt(RUN)
    assert asked.status == "suspended" and asked.reason is not None
    world.journal.resolve_interaction(RUN, asked.reason, "expired")
    assert (await world.attempt(RUN)).status == "completed"
    assert world.types(RUN).count("turn.started") == 1
    lifecycle, _, report = await _report(world)
    assert lifecycle == "final" and "Research in progress" not in report
    answer = await world.plain_answer(RUN)
    assert "**report.md**" in answer and answer.strip() != "waiting"


async def test_wp70_done_an_expired_approval_on_a_continue_settles_the_file_its_handoff_owes() -> None:
    """APPROVAL-DEADLINE: a "continue" names no file; the open handoff does. The expiry's settlement reads it before
    the handoff closes, so the end is settled for report.md, not as an answer-only task."""
    wrap_up = ScriptedWrapUp()
    world = EngineWorld(
        adapter=ScriptedEngineAdapter(), handlers={"lookup": _fetch}, approvals={"create": "ask"},
        wrap_up=lambda claim: wrap_up if claim.run_id == "run-wp70-continue" else None,
    )
    world.admit(RUN, _script(), spec=engine_run_spec(engine_profile(max_steps=40)))
    assert (await world.attempt(RUN)).status == "completed"
    assert (await _report(world))[0] == "draft"
    cont = "run-wp70-continue"
    world.admit(cont, 'continue\ntool create {"name": "a"}\nsay waiting', spec=engine_run_spec(engine_profile(max_steps=40)))
    asked = await world.attempt(cont)
    assert asked.status == "suspended" and asked.reason is not None
    world.journal.resolve_interaction(cont, asked.reason, "expired")
    assert (await world.attempt(cont)).status == "completed"
    # It gathered nothing new, so the file stays a draft; the answer says so rather than "waiting".
    assert (await world.plain_answer(cont)).startswith("**report.md isn't written yet.**")


async def test_keep_answer_without_a_wrap_up_the_engines_whole_answer_is_kept_with_the_note() -> None:
    """KEEP-ANSWER (ADR-RUN-03 D6): the engine ended with a whole answer in chat and never wrote report.md, and no
    wrap-up answered. The answer is delivered, followed by a note that the file is not written and can be asked for again."""
    world = _world(None)
    reply = "Onyx ships connectors for Slack, Jira and Drive. " * 40
    script = _script().replace("say done", f"say {reply}")
    world.admit(RUN, script, spec=engine_run_spec(engine_profile(max_steps=40)))
    assert (await world.attempt(RUN)).status == "completed"
    answer = await world.plain_answer(RUN)
    assert answer.startswith("Onyx ships connectors for Slack")
    assert answer.endswith("**The answer is above; report.md isn't written yet.** Ask for the file again to get it.")
    assert "try the task again" not in answer and "gathered nothing" not in answer
    lifecycle, version, _ = await _report(world)
    assert (lifecycle, version) == ("draft", 1), "the engine's chat answer is not passed off as the file"


def test_keep_answer_an_empty_ledger_with_a_kept_answer_says_the_file_is_not_written() -> None:
    from harness_core.engines.outcome.ledger import OutcomeLedger
    from harness_core.engines.outcome.outcome import outcome_wire, settle
    from harness_core.engines.outcome.presenter import PRESENTER

    outcome = settle(OutcomeLedger(), file=None, owed="report.md", answered=True)
    framed = PRESENTER.frame(outcome, body="The answer.")
    assert framed.prose == "The answer."
    assert framed.closing == "**The answer is above; report.md isn't written yet.** Ask for the file again to get it."
    wire = outcome_wire(outcome)
    assert wire["action"] == "continue" and wire["delivered"]["answered"] is True  # type: ignore[index]
    # Without an answer, the same empty ledger still says nothing was gathered and offers a retry (WP70-DONE).
    bare = settle(OutcomeLedger(), file=None, owed="report.md")
    assert PRESENTER.frame(bare).prose == "" and "gathered nothing" in PRESENTER.frame(bare).closing
    assert outcome_wire(bare)["action"] == "retry" and "answered" not in outcome_wire(bare)["delivered"]  # type: ignore[operator]


NOTE = "**report.md isn't written yet.**"
KEPT_NOTE = "**The answer is above; report.md isn't written yet.**"
MIN_BYTES = kernel_mod._ENGINE_ANSWER_MIN_BYTES  # pyright: ignore[reportPrivateUsage]


def _sized(n: int, unit: str = "a") -> str:
    """A one-line reply of exactly ``n`` UTF-8 bytes (``unit`` is one character)."""
    width = len(unit.encode())
    assert n % width == 0
    return "M" + unit * (n // width - 1) if width == 1 else unit * (n // width)


@pytest.fixture
def captured(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Every ``_Settled`` that ``_settle_end`` returned (what a code_task parent is told)."""
    seen: list[Any] = []
    original = kernel_mod._EngineAttemptRun._settle_end  # pyright: ignore[reportPrivateUsage]

    async def spy(self: object, *args: object, **kwargs: object) -> object:
        out = await original(self, *args, **kwargs)  # type: ignore[arg-type]
        seen.append(out[2])
        return out

    monkeypatch.setattr(kernel_mod._EngineAttemptRun, "_settle_end", spy)  # pyright: ignore[reportPrivateUsage]
    return seen


async def _end_with(world: EngineWorld, reply: str, *, max_steps: int = 40) -> str:
    world.admit(
        RUN,
        _script().replace("say done", f"say {reply}"),
        spec=engine_run_spec(engine_profile(max_steps=max_steps)),
    )
    assert (await world.attempt(RUN)).status == "completed"
    return await world.plain_answer(RUN)


def _brief(settled: kernel_mod._Settled, output: str) -> str:
    wire = {**outcome_wire(settled.outcome), "answered": settled.answered}
    return BRIEFING.brief(
        ChildReport.read({"output": output, OUTCOME_KEY: wire})
    ).situation


class _NoAnswerWrapUp(ScriptedWrapUp):
    async def answer(
        self,
        request: str,
        gathered: Sequence[GatheredResult],
        reason: CutShort,
        *,
        earlier: str | None = None,
    ) -> str | None:
        _ = await super().answer(request, gathered, reason, earlier=earlier)
        return None


class TestKeepAnswerWhenTheFileIsOwed:
    """KEEP-ANSWER (ADR-RUN-03 D6): the engine's own last answer is kept when WP-70's owed file is not written."""

    async def test_a_reply_of_exactly_the_threshold_in_bytes_is_kept(self, captured: list[Any]) -> None:
        """A reply of exactly the threshold in bytes is delivered before the note and the child answered."""
        reply = _sized(MIN_BYTES)
        answer = await _end_with(_world(None), reply)
        assert answer.startswith(reply) and KEPT_NOTE in answer
        assert captured[-1].answered is True

    async def test_a_reply_one_byte_under_the_threshold_is_dropped(
        self,
        captured: list[Any],
    ) -> None:
        """One byte short of the threshold is a remark, not an answer: only the note, and not answered."""
        reply = _sized(MIN_BYTES - 1)
        answer = await _end_with(_world(None), reply)
        assert answer.startswith(NOTE) and reply not in answer
        assert captured[-1].answered is False

    async def test_the_threshold_counts_utf8_bytes_not_characters(self) -> None:
        """768 two-byte characters (1536 bytes) are kept; 767 (1534 bytes) are not."""
        kept = await _end_with(_world(None), _sized(MIN_BYTES, "é"))
        assert kept.startswith("é" * 10) and KEPT_NOTE in kept
        dropped = await _end_with(_world(None), "é" * (MIN_BYTES // 2 - 1))
        assert dropped.startswith(NOTE)

    async def test_padding_does_not_lift_a_short_remark_over_the_threshold(self) -> None:
        """ "done" padded with whitespace to past 1.5 KB is stripped first, so it stays no answer."""
        answer = await _end_with(_world(None), "done" + " " * 3000)
        assert answer.startswith(NOTE)

    async def test_the_answer_is_shown_once_not_twice(self) -> None:
        """The kept answer appears exactly once in what the person reads, and the note once after it."""
        reply = "UNIQUE-MARK " + "Onyx ships connectors for Slack, Jira and Drive. " * 40
        answer = await _end_with(_world(None), reply)
        assert answer.count("UNIQUE-MARK") == 1 and answer.count(KEPT_NOTE) == 1
        assert answer.index("UNIQUE-MARK") < answer.index(KEPT_NOTE)

    async def test_a_wrap_up_answer_still_wins_over_the_engines_text(
        self,
        captured: list[Any],
    ) -> None:
        """With a wrap-up that answers, the report is written final and the engine's long text is not shown."""
        world = _world(ScriptedWrapUp())
        answer = await _end_with(world, "ENGINE-TEXT " + "x" * 2000)
        assert (
            "ENGINE-TEXT" not in answer and "**report.md**" in answer and NOTE not in answer
        )
        assert (await _report(world))[0] == "final" and captured[-1].answered is True

    async def test_a_wrap_up_that_returns_nothing_falls_back_to_the_engines_text(
        self,
        captured: list[Any],
    ) -> None:
        """A wrap-up that is wired but answers None leaves the engine's long text as the answer; the file stays a draft."""
        world = _world(_NoAnswerWrapUp())
        reply = "ENGINE-TEXT " + "Onyx documents twelve connectors. " * 60
        answer = await _end_with(world, reply)
        assert answer.startswith("ENGINE-TEXT") and KEPT_NOTE in answer
        assert (await _report(world))[:2] == ("draft", 1)
        assert captured[-1].answered is True

    async def test_a_short_remark_with_no_wrap_up_is_unchanged(
        self,
        captured: list[Any],
    ) -> None:
        """WP70-DONE unchanged: "done" gives the note only, the draft stays, the child is not answered."""
        world = _world(None)
        answer = await _end_with(world, "done")
        assert answer.startswith(NOTE) and '"continue"' in answer
        assert (await _report(world))[:2] == ("draft", 1)
        assert captured[-1].answered is False
        assert _brief(captured[-1], answer) == "unanswered"

    async def test_the_parent_relays_a_long_answer_instead_of_taking_the_turn_back(
        self,
        captured: list[Any],
    ) -> None:
        """A long engine answer makes the child answered: the parent's briefing is "answered", not "unanswered"."""
        reply = "Onyx ships connectors for Slack, Jira and Drive. " * 40
        answer = await _end_with(_world(None), reply)
        settled = captured[-1]
        assert settled.answered is True and _brief(settled, answer) == "answered"
        # WP70-RELAY's text check agrees: an answer that leads with prose is no "not written" fallback.
        assert not is_cut_short_fallback(answer)
        assert is_cut_short_fallback(PRESENTER.answer(settled.outcome))

    async def test_long_progress_chatter_is_delivered_as_the_answer(
        self,
        captured: list[Any],
    ) -> None:
        """Size is the only test: a 1.5 KB+ "I'll continue / waiting" narration is delivered and counted as answered."""
        reply = (
            "I have gathered the sources and I'll continue writing report.md next; waiting for the last page. "
            * 20
        )
        answer = await _end_with(_world(None), reply)
        # Documents current behaviour (a known limit of the size heuristic), not an endorsement.
        assert answer.startswith("I have gathered") and KEPT_NOTE in answer
        assert captured[-1].answered is True

    async def test_a_turn_cap_cut_never_reads_as_a_normal_answered_end(self) -> None:
        """A run cut by its step limit with the file owed still ends truncated, its answer the cut note only."""
        world = _world(None)
        answer = await _end_with(world, "Long " * 500, max_steps=3)
        completed = [e.data for e in world.events(RUN) if e.type == "run.completed"]
        assert completed and completed[-1].get("truncatedBy") == "turns"
        assert answer.startswith(NOTE) and "Long Long" not in answer

    @pytest.mark.parametrize(
        "reason", ["budget", "turns", "time", "stall", "provider", "engine_error"]
    )
    def test_a_limit_with_nothing_to_show_still_frames_only_the_note(
        self,
        reason: str,
    ) -> None:
        """Presenter: a limit-cut outcome owing the file with no body is the note alone, as before KEEP-ANSWER."""
        outcome = Partial(reason, Delivered(), ("report.md",))  # type: ignore[arg-type]
        framed = PRESENTER.frame(outcome)
        assert framed.prose == "" and framed.closing.startswith(NOTE)

    def test_a_wrap_up_answer_whose_save_failed_is_shown_with_the_note(self) -> None:
        """Presenter: an unfinished outcome with no file and a kept answer keeps it as prose, the note after it."""
        outcome = settle(OutcomeLedger(), file=None, owed="report.md", answered=True)
        assert isinstance(outcome, Partial) and outcome.reason == UNFINISHED and outcome.action == "continue"
        framed = PRESENTER.frame(outcome, body="# Report\n\n## Findings\n\n- one")
        assert framed.prose.startswith("# Report") and framed.closing.startswith(KEPT_NOTE)
        assert "# Report" not in framed.closing

    async def test_an_expired_approval_with_no_wrap_up_still_says_the_file_is_not_written(self) -> None:
        """ADR-RUN-06 D7: expiry settles the end; a short "waiting" turn text gives the note only."""
        world = EngineWorld(
            adapter=ScriptedEngineAdapter(),
            handlers={"lookup": _fetch},
            approvals={"create": "ask"},
        )
        world.admit(
            RUN,
            _script().replace("say done", 'tool create {"name": "a"}\nsay waiting'),
            spec=engine_run_spec(engine_profile(max_steps=40)),
        )
        asked = await world.attempt(RUN)
        assert asked.status == "suspended" and asked.reason is not None
        world.journal.resolve_interaction(RUN, asked.reason, "expired")
        assert (await world.attempt(RUN)).status == "completed"
        assert (await world.plain_answer(RUN)).startswith(NOTE)
