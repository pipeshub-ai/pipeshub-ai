"""Generated Private-mode turns for the extent seam's differentials: within this tree (``test_extent_seam_differential.py``,
in CI) and against a base commit (``test_extent_seam_vs_base.py``, an opt-in gate run).

Run as a script against any checkout's ``app/`` tree:
``python -I extent_worlds.py --app-root DIR --seeds A:B --out PREFIX [--modes M,...]``. It imports the application only
from ``DIR``, so the same worlds can run on a base commit's code and on this tree's, and writes one canonical JSON line
per world to ``PREFIX.<mode>.jsonl``: everything the turn leaves behind (tool state, goal text and constraints, mapper
refs, images, answer-label ledger calls, history reseeds, log lines). Nothing here imports ``tests``.

A world is one prefetch result (2-4 records with ``block_containers``, passages drawn from their blocks), a request,
whether the router judged it to need whole documents, the mode and its budgets, the history, a notice the search may
carry, what an earlier turn already showed, and what the whole-record fetch does (reads, reads with images, reads
nothing, fails, raises). The generator is biased so that every branch of the whole-read path is reached often in few
worlds: one world in four has small records every block of which is shown (a target that needs no read), and one in four a
small prompt budget (a read that does not fit); one in eight has a long history that gives way for the read (the
history is reseeded), and one in four is a cpu turn the router did not mark whole (a judges' candidate).

Modes: ``none`` (no judge); ``ordinary`` (no judge, each world as a turn the router did not mark whole); a judge
mix (``JUDGE_MIXES``: judges enabled that keep, abstain, answer what is not a verdict or a verdict for the other kind
of turn, or answer in shadow only); or ``control:<name>`` (a turn broken on purpose, so a comparison is shown to catch
a change of that kind; ``control:leaky_decision`` runs with the ``keep`` mix).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import copy
import dataclasses
import json
import logging
import os
import random
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterator

LOG_NAME = "extent_worlds.turn"
TITLES = {"a": "Q3 2024 Board Pack", "b": "Travel Policy", "c": "Hiring Plan 2025", "d": "Security Standard"}
EARLIER = {"id": "e", "virtual_record_id": "e", "record_name": "Old Memo",
           "block_containers": {"blocks": [{"index": 0}, {"index": 1}]}}
REQUESTS = [
    "Summarize the board pack", "Summarize the Q3 2024 Board Pack", "Give me the travel policy",
    "List everything in the hiring plan", "Summarize the security standard", "What is in these?",
    "Summarize the hiring plan and the travel policy", "What does the travel policy say about taxis?",
    "List all controls in the security standard", "Summarize the documents",
]
FETCH_OUTCOMES = ["read", "read", "read_images", "unread", "failed", "raises"]
NOTICES = (None, None, None, None, "filter_notice", "failure_notice", "incomplete_notice")
JUDGE_MIXES = ("keep", "timeout", "error", "busy", "cancelled", "wrong_type", "inapplicable", "shadow_applicable",
               "mixed")
CONTROLS = ("drop_no_target_log", "shrink_history", "leaky_decision")
DEADLINE_S = 0.005
_STANDARD_ATTRS = frozenset(vars(logging.LogRecord("n", 0, "p", 0, "m", (), None))) | {"message", "asctime"}


def world(seed: int) -> dict[str, Any]:
    rng = random.Random(seed)
    records = list(TITLES)[: rng.choice([2, 3, 4])]
    small = seed % 4 == 3
    # A small prompt budget beside long passages: a read that does not fit.
    tight = seed % 4 == 2
    totals = {r: rng.randint(1, 3) if small else rng.randint(1, 14) for r in records}
    if small:
        picks = [(r, b) for r in records for b in range(totals[r])]
    else:
        picks = [(r, b) for r in records for b in rng.sample(range(totals[r]), rng.randint(1, totals[r]))]
    rng.shuffle(picks)
    history_turns = rng.choice([0, 0, 1, 3])
    # A long history beside a read that fits once the history gives way: the read reseeds the history.
    reseed = seed % 8 == 1
    # A request the router did not mark whole: the judges' candidate when the read would happen.
    candidate = seed % 8 in (4, 5)
    spec = {
        "seed": seed,
        "request": rng.choice(REQUESTS),
        "needs_whole": rng.random() < 0.7,
        "mode": rng.choices(["cpu", "gpu_small", "gpu_large"], [7, 2, 1])[0],
        "evidence_tokens": 1200 if small else rng.choice([300, 600, 1200]),
        "fetch_tokens": 600 if tight else rng.choice([150, 300, 600]),
        "full_fetch_tokens": rng.choice([600, 1800]),
        "message_budget": (
            rng.choice([None, 4000]) if small else rng.choice([900, 1200]) if tight
            else rng.choice([None, 1200, 2500, 4000, 4000])
        ),
        "history": [
            {"role": role, "content": "w " * rng.randint(20, 160)}
            for _ in range(history_turns) for role in ("user_query", "bot_response")
        ],
        # A later turn of the conversation: an earlier turn's passage is already shown and cited.
        "earlier_turn": history_turns > 0 and rng.random() < 0.5,
        "notice": rng.choice(NOTICES),
        "with_agent": rng.random() < 0.5,
        "fetch": rng.choice(FETCH_OUTCOMES),
        "images": rng.random() < 0.15,
        "units": [
            {"virtual_record_id": r, "block_index": b, "content": "w " * rng.randint(5 if small else 15, 40 if small else 140),
             "metadata": {"recordId": r, "recordName": TITLES[r]},
             "block_web_url": f"https://app.example/record/{r}/preview#blockIndex={b}"}
            for r, b in picks
        ],
        "records": {
            r: {"id": r, "virtual_record_id": r, "record_name": TITLES[r],
                "block_containers": {"blocks": [{"index": j} for j in range(totals[r])]}}
            for r in records
        },
    }
    if reseed:
        spec.update(
            needs_whole=True, mode="cpu", message_budget=3000, full_fetch_tokens=1800, with_agent=True, earlier_turn=False,
            history=[{"role": role, "content": "w " * rng.randint(300, 500)}
                     for _ in range(4) for role in ("user_query", "bot_response")],
        )
    if candidate:
        spec.update(needs_whole=False, mode="cpu")
    return spec


def canon(value: Any) -> Any:  # noqa: ANN401 - anything a turn leaves in its state
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, dict):
        return {str(k): canon(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (list, tuple)):
        return [canon(v) for v in value]
    if isinstance(value, (set, frozenset)):
        return sorted((canon(v) for v in value), key=lambda v: json.dumps(v, sort_keys=True))
    if hasattr(value, "ref_to_url") and hasattr(value, "peek_ref"):
        return {"mapper": canon(value.ref_to_url)}
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {"dataclass": type(value).__name__,
                **{f.name: canon(getattr(value, f.name)) for f in dataclasses.fields(value)}}
    return f"<{type(value).__name__}>"


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.lines: list[dict[str, Any]] = []

    def emit(self, record: logging.LogRecord) -> None:
        if record.name != LOG_NAME and not record.name.startswith("app."):
            return
        extra = {k: v for k, v in vars(record).items() if k not in _STANDARD_ATTRS}
        self.lines.append({"logger": record.name, "level": record.levelname, "message": record.getMessage(),
                           "fields": canon(extra)})


class _Agent:
    def __init__(self) -> None:
        self.seeded = 0

    def seed_context(self, _manager: Any) -> None:  # noqa: ANN401
        self.seeded += 1


def _budget(spec: dict[str, Any], extent_deadline_s: float | None) -> Any:  # noqa: ANN401
    from app.ai_mode.budget import STARTING_BUDGETS

    fields = {
        "evidence_tokens": spec["evidence_tokens"], "fetch_tokens": spec["fetch_tokens"],
        "full_fetch_tokens": spec["full_fetch_tokens"],
    }
    if extent_deadline_s is not None:
        fields["extent_deadline_s"] = extent_deadline_s
    if spec["mode"] == "gpu_large":
        fields = {k: v for k, v in fields.items() if k == "extent_deadline_s"}
    return dataclasses.replace(STARTING_BUDGETS[spec["mode"]], **fields)


def _context(spec: dict[str, Any], budget: Any) -> SimpleNamespace:  # noqa: ANN401
    from app.agents.agent_loop.private_turn import (
        HISTORY_TOKENS_STATE_KEY,
        MESSAGE_BUDGET_STATE_KEY,
        PROFILE_STATE_KEY,
    )
    from app.agents.chat_modes.private_mode import ChatProfile
    from app.ai_mode.contract import load_contract
    from app.ai_mode.resolver import ResolvedMode
    from app.utils.chat_helpers import CitationRefMapper

    contract = load_contract()
    resolved = ResolvedMode(spec["mode"], contract.policy(spec["mode"]), "stored", False, None, contract.version, {})
    history = sum(len(row["content"]) // 4 for row in spec["history"] if row["role"] == "user_query")
    mapper = CitationRefMapper()
    state: dict[str, Any] = {
        PROFILE_STATE_KEY: ChatProfile(resolved, budget), "citation_ref_mapper": mapper,
        "known_record_ids": set(), "known_record_names": {}, "final_results": [],
        "virtual_record_id_to_result": {}, "tool_records": [], "needs_whole_document": spec["needs_whole"],
        HISTORY_TOKENS_STATE_KEY: history,
    }
    if spec.get("earlier_turn"):
        url = "https://app.example/record/e/preview#blockIndex=0"
        mapper.get_or_create_ref(url)
        state["final_results"] = [{"virtual_record_id": "e", "block_index": 0, "content": "an earlier passage",
                                   "metadata": {"recordId": "e", "recordName": "Old Memo"}, "block_web_url": url}]
        state["virtual_record_id_to_result"] = {"e": copy.deepcopy(EARLIER)}
        state["known_record_ids"], state["known_record_names"] = {"e"}, {"e": "Old Memo"}
    if spec["message_budget"] is not None:
        state[MESSAGE_BUDGET_STATE_KEY] = spec["message_budget"]
    return SimpleNamespace(
        tool_state=state, needs_whole_document=spec["needs_whole"], attachment_image_blocks=[],
        previous_conversations=copy.deepcopy(spec["history"]), run_id="11111111-2222-4333-8444-555555555555",
        conversation_id="conv-1", org_id="org-1", user_info={}, config_service=None,
    )


def _prefetch(spec: dict[str, Any]) -> Any:  # noqa: ANN401
    from app.agents.chat_modes.prefetch import PrefetchResult
    from app.utils.chat_helpers import CitationRefMapper

    units = copy.deepcopy(spec["units"])
    images = [{"image_url": {"url": "data:image/png;base64,AAAA"}}] if spec["images"] else []
    notice = {spec["notice"]: f"the {spec['notice'].split('_')[0]} notice."} if spec.get("notice") else {}
    return PrefetchResult(
        formatted_context="", final_results=units, virtual_record_id_to_result=copy.deepcopy(spec["records"]),
        tool_records=list(copy.deepcopy(spec["records"]).values()), citation_ref_mapper=CitationRefMapper(),
        is_empty=False, collected_images=images, ranked_results=units, **notice,
    )


def _fake_fetch(spec: dict[str, Any], calls: list[str]) -> Any:  # noqa: ANN401
    from app.agents.actions.knowledge_graph.ops import fetch

    async def execute_fetch_record(*, record_ids: list[str], **_: Any) -> Any:  # noqa: ANN401
        calls.extend(record_ids)
        kind = spec["fetch"]
        if kind == "raises":
            raise RuntimeError("store unreachable")
        if kind == "failed":
            return SimpleNamespace(success=False, data=None), None
        if kind == "unread":
            return SimpleNamespace(success=True, data=fetch.NO_ROOM_NOTE), None
        text = f"The whole of {record_ids[0]}. " + "x " * 200
        if kind == "read_images":
            from app.agent_loop_lib.core.messages import (
                ImagePart,
                ImageSource,
                TextPart,
            )

            image = ImagePart(source=ImageSource(type="base64", media_type="image/png", data="iVBORw0KGgo="))
            return SimpleNamespace(success=True, data=[TextPart(text=text), image]), None
        return SimpleNamespace(success=True, data=text), None

    return execute_fetch_record


class _Judge:
    """A fake judge answering by ``how``: keep, abstain (timeout, error, busy, a CancelledError of its own), a value
    that is not a verdict, a verdict for the other kind of turn, or (``applicable``, shadow only) the verdict that
    would change the turn."""

    def __init__(self, how: str) -> None:
        self.how = how

    async def __call__(self, request: Any) -> Any:  # noqa: ANN401
        from app.agents.chat_modes import extent

        how = self.how
        if how == "mixed":
            how = random.Random(f"{request.kind}/{request.target}").choice(
                ["keep", "timeout", "error", "busy", "cancelled", "wrong_type", "inapplicable"])
        if how == "keep":
            return extent.KEEP
        if how == "timeout":
            await asyncio.sleep(10)
        if how == "busy":
            raise extent.JudgeBusy
        if how == "cancelled":
            raise asyncio.CancelledError
        if how == "wrong_type":
            return "read"
        if how == "inapplicable":
            return extent.NO_READ_PART if request.kind == "candidate" else extent.READ
        if how == "applicable":
            return extent.READ if request.kind == "candidate" else extent.NO_READ_PART
        raise RuntimeError("judge failed")


@contextlib.contextmanager
def _patched(obj: Any, name: str, value: Any) -> Iterator[None]:  # noqa: ANN401
    old = getattr(obj, name)
    setattr(obj, name, value)
    try:
        yield
    finally:
        setattr(obj, name, old)


@contextlib.contextmanager
def judges(mix: str) -> Iterator[None]:
    """The extent seam's judges for one mix: one applied judge and two shadow judges, all answering by the mix; with
    ``shadow_applicable`` the applied judge keeps and the shadow judges answer the verdict that applies."""
    from app.agents.chat_modes import extent

    applied = "keep" if mix == "shadow_applicable" else mix
    shadow = "applicable" if mix == "shadow_applicable" else mix
    registry = {"first": _Judge(applied), "second": _Judge(shadow), "third": _Judge("applicable")}
    env = {extent.APPLIED_ENV: "first", extent.SHADOW_ENV: "second,third"}
    with _patched(extent, "JUDGES", registry):
        os.environ.update(env)
        try:
            yield
        finally:
            for name in env:
                os.environ.pop(name, None)


@contextlib.contextmanager
def control(name: str) -> Iterator[None]:
    from app.agents.chat_modes import setup

    if name == "drop_no_target_log":
        real = setup.log_event

        def log_event(logger: logging.Logger, event: str, /, **fields: Any) -> None:  # noqa: ANN401
            if event == "private.whole_read_target" and fields.get("target_record_id") is None:
                return
            real(logger, event, **fields)

        with _patched(setup, "log_event", log_event):
            yield
    elif name == "leaky_decision":
        # Decides by running today's placement on a shallow copy of the state: its writers reach the live ledger
        # and the live sets of known records.
        real_decide = setup._decide_extent

        def leaky(context: Any, goal: Any, prefetch_result: Any) -> Any:  # noqa: ANN401
            shadow = SimpleNamespace(**{**vars(context), "tool_state": dict(context.tool_state),
                                        "needs_whole_document": True, "attachment_image_blocks": []})
            shadow.tool_state["citation_ref_mapper"] = context.tool_state["citation_ref_mapper"].copy()
            setup._apply_private_prefetch(shadow, copy.deepcopy(goal), prefetch_result, log=logging.getLogger("x"))
            return real_decide(context, goal, prefetch_result)

        with _patched(setup, "_decide_extent", leaky), judges("keep"):
            yield
    else:
        yield


async def run_world(spec: dict[str, Any], *, deadline: float | None = None, control: str = "none") -> dict[str, Any]:
    """One world's turn, through the chat paths' entry point (or, on code without it, the two calls it replaced).
    ``deadline``: the extent seam's, for a run with judges. It sets module attributes it reads (the ledger hook and the
    fetch): a test calling it in process patches them first, so they are put back."""
    from app.agent_loop_lib.core.types import Goal
    from app.agents.actions.knowledge_graph.ops import fetch
    from app.agents.chat_modes import setup
    from app.modules.agents.qna import chat_state

    ledger: list[Any] = []
    chat_state.note_shown = lambda **kw: ledger.append(canon(kw))
    fetched: list[str] = []
    fetch.execute_fetch_record = _fake_fetch(spec, fetched)
    budget = _budget(spec, deadline)
    context = _context(spec, budget)
    goal = Goal(description=spec["request"], user_message=spec["request"])
    agent = _Agent() if spec["with_agent"] else None
    if control == "shrink_history":
        context.tool_state["private_history_tokens"] = 0
    log = logging.getLogger(LOG_NAME)
    capture = _Capture()
    root = logging.getLogger()
    level = root.level
    root.addHandler(capture)
    root.setLevel(logging.DEBUG)
    try:
        prefetched = _prefetch(spec)
        entry = getattr(setup, "apply_and_read_prefetch", None)
        if entry is not None:
            await entry(context, goal, prefetched, registry=None, log=log, agent=agent)
        else:
            setup.apply_prefetch(context, goal, prefetched, registry=None, log=log)
            await setup.read_whole_target(context, goal, log=log, agent=agent)
    finally:
        root.removeHandler(capture)
        root.setLevel(level)
    state = {k: v for k, v in context.tool_state.items() if k != "chat_profile"}
    lines = [line for line in capture.lines if line["fields"].get("event_name") != "private.extent"]
    target_line = next((line["fields"] for line in lines if line["message"] == "private.whole_read_target"), None)
    if target_line is None or target_line.get("target_record_id") is None:
        branch = "no_target"
    elif not target_line.get("read"):
        branch = "not_fit"
    elif not fetched:
        branch = "not_in_part"
    else:
        branch = "read" if spec["fetch"] in ("read", "read_images") else "read_fails"
    extent_lines = [line["fields"] for line in capture.lines if line["fields"].get("event_name") == "private.extent"]
    return {
        "seed": spec["seed"], "branch": branch, "kind": "decided" if spec["needs_whole"] else "ordinary",
        "judged": [line.get("kind") for line in extent_lines], "extent": extent_lines,
        "turn": canon({
            "state": state, "needs_whole_document": context.needs_whole_document,
            "attachment_text": goal.attachment_text, "constraints": goal.constraints,
            "images": context.attachment_image_blocks, "ledger": ledger, "fetched": fetched,
            "reseeded": agent.seeded if agent is not None else None, "logs": lines,
        }),
    }


async def run_mode(mode: str, seeds: range, out: Any) -> None:  # noqa: ANN401
    name = mode.removeprefix("control:")
    if mode.startswith("control:"):
        scope = control(name)
    elif mode in ("none", "ordinary"):
        scope = contextlib.nullcontext()
    else:
        scope = judges(mode)
    unjudged = ("none", "ordinary", "control:drop_no_target_log", "control:shrink_history")
    deadline = None if mode in unjudged else DEADLINE_S
    with scope:
        for seed in seeds:
            spec = world(seed)
            if mode == "ordinary":
                spec["needs_whole"] = False
            result = await run_world(spec, deadline=deadline, control=name)
            out.write(json.dumps(result, sort_keys=True) + "\n")


SEEDS = range(0, 320)


def start(app_root: Path, out: Path, modes: tuple[str, ...], seeds: range = SEEDS) -> subprocess.Popen[str]:
    """This script on ``app_root``'s code, in a process of its own, writing ``out.<mode>.jsonl`` per mode."""
    # No extent flags, and no coverage of the runner (pytest-cov follows subprocesses through COV_CORE_*).
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PIPESHUB_PRIVATE_EXTENT", "COV_CORE_"))}
    return subprocess.Popen(
        [sys.executable, "-I", __file__, "--app-root", str(app_root), "--seeds", f"{seeds.start}:{seeds.stop}",
         "--modes", ",".join(modes), "--out", str(out)],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, env=env,
    )


def finish(process: subprocess.Popen[str]) -> None:
    _, err = process.communicate(timeout=280)
    if process.returncode != 0:
        raise AssertionError(err[-4000:])


def read(out: Path, mode: str) -> list[dict[str, Any]]:
    path = Path(f"{out}.{mode.replace(':', '_')}.jsonl")
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def run_modes(app_root: Path, out: Path, modes: tuple[str, ...]) -> dict[str, list[dict[str, Any]]]:
    """Every mode on ``app_root``, split over two processes run side by side."""
    halves = (modes[::2], modes[1::2])
    processes = [start(app_root, Path(f"{out}{i}"), half) for i, half in enumerate(halves) if half]
    try:
        for process in processes:
            finish(process)
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
    return {mode: read(Path(f"{out}{i}"), mode) for i, half in enumerate(halves) for mode in half}


def reseeded_read(turn: dict[str, Any]) -> bool:
    """A read (or a read that failed) for which the history gave way, so the agent's history was reseeded."""
    return turn["branch"] in ("read", "read_fails") and (turn["turn"]["reseeded"] or 0) >= 1


def differences(expected: list[dict[str, Any]], actual: list[dict[str, Any]]) -> list[int]:
    """The seeds whose turns differ, over the worlds ``actual`` ran."""
    expected = expected[: len(actual)]
    if [t["seed"] for t in expected] != [t["seed"] for t in actual]:
        raise AssertionError("the runs cover different worlds")
    return [e["seed"] for e, a in zip(expected, actual, strict=True) if e["turn"] != a["turn"]]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--app-root", required=True)
    parser.add_argument("--seeds", required=True, help="first:stop, or mode=first:stop,... per mode")
    parser.add_argument("--modes", default="none")
    parser.add_argument("--out", required=True, help="the prefix of each mode's file (the application logs to stdout)")
    args = parser.parse_args()
    sys.path.insert(0, args.app_root)
    import app

    # An editable install of another checkout must not stand in for the tree asked for.
    if not os.path.realpath(app.__file__).startswith(os.path.realpath(args.app_root) + os.sep):
        raise SystemExit(f"app imported from {app.__file__}, not {args.app_root}")
    for name in [n for n in os.environ if n.startswith("PIPESHUB_PRIVATE_EXTENT")]:
        del os.environ[name]
    first, stop = (int(part) for part in args.seeds.split(":"))

    async def run_all() -> None:
        for mode in args.modes.split(","):
            # Judge mixes other than keep, and the controls, run on the first half: enough to see a difference.
            seeds = range(first, stop) if mode in ("none", "ordinary", "keep", "shadow_applicable") else range(first, (first + stop) // 2)
            with open(f"{args.out}.{mode.replace(':', '_')}.jsonl", "w", encoding="utf-8") as out:
                await run_mode(mode, seeds, out)

    asyncio.run(run_all())
    return 0


if __name__ == "__main__":
    sys.exit(main())
