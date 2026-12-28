"""What the person is left with after a run's ending, through the product's assembly: the answer, the card, and the
request each provider transport sends over the closing steps."""

from __future__ import annotations

import copy
import json
from typing import TYPE_CHECKING, Any

import httpx
import pytest

from harness_core.engines.outcome.deliverable import Deliverable
from harness_core.engines.outcome.ledger import OutcomeLedger
from harness_core.engines.outcome.loop import loop_settled
from harness_core.kernel.durable.ports import RunEnding
from harness_core.models.transports import bedrock_converse, gemini, ollama
from harness_core.models.transports.anthropic import AnthropicTransport
from harness_core.models.transports.openai import OpenAITransport
from harness_core.testing import Reply

from .test_durable_run_code import (
    _BROKEN,
    _MARKDOWN,
    _SAVE_ARTIFACT,
    CODE,
    _code,
    _deployment,  # noqa: F401  autouse: the local sandbox and registry the runs use
    _drive_to_limit,
    _presented,
    _tool,
    artifacts,  # noqa: F401
    executions,  # noqa: F401
)

if TYPE_CHECKING:
    from tests.harness_replay.artifacts import ParityArtifactRegistry

_DOCUMENT = "\n".join(f"Finding {i}: the certificate of host {i} expired at 11:{i:02d} UTC." for i in range(40))
_INCOMPLETE = "holds what the task had written when it stopped"


def _events(journal: Any, kind: str) -> list[dict[str, Any]]:  # noqa: ANN401
    return [dict(e.data) for e in journal.events("ses-1") if e.type == kind]


@pytest.mark.parametrize(
    "last",
    [
        "I still could not save review.docx.",
        f"{_DOCUMENT}\n\nI still could not save review.docx.",  # said again
        _DOCUMENT,  # said again and nothing else
        "",  # nothing said: the answer it had
    ],
)
async def test_a_pasted_document_survives_a_step_that_saves_nothing_and_is_shown_once(
    artifacts: ParityArtifactRegistry,  # noqa: F811
    executions: list[str],  # noqa: F811
    last: str,
) -> None:
    done, journal, port = await _drive_to_limit(
        "write the review and save it as review.docx",
        _code(_BROKEN.format(n=1)),
        Reply(text=_DOCUMENT),
        Reply(text=last),
        max_turns=15,
    )
    assert done.status == "completed" and len(port.calls) == 3
    (finalized,) = _events(journal, "x.pipeshub.answer.finalized")
    for shown in (finalized["answer"], "".join(finalized["partTexts"])):
        assert shown.count("Finding 0:") == 1 and shown.count("Finding 39:") == 1
        if "could not" in last:
            assert shown.index("Finding 39:") < shown.index("I still could not save")
    final = [e for e in journal.events("ses-1") if e.type == "message.completed" and e.data.get("isFinal")]
    assert len(final) == 1


async def test_a_failed_save_through_call_tool_gets_the_step(
    artifacts: ParityArtifactRegistry,  # noqa: F811
    executions: list[str],  # noqa: F811
) -> None:
    done, journal, port = await _drive_to_limit(
        "write it up as report.docx",
        _tool("call_tool", name=_SAVE_ARTIFACT, arguments={**_MARKDOWN, "name": "report.docx"}),
        Reply(text="pasted: x"),
        _code(CODE),
        Reply(text="Saved."),
        max_turns=15,
    )
    assert done.status == "completed" and len(port.calls) == 4
    assert _presented(journal) == ["report.csv"]


@pytest.mark.parametrize(
    ("replies", "incomplete"),
    [
        ([_code("print(1)"), _code("print(2)"), _code("print(3)"), _code(CODE), Reply(text="Saved.")], True),
        # Saved before the run was told it was ending: nothing says the file is incomplete.
        ([_code(CODE), _code("print(2)"), _code("print(3)"), _code("print(4)"), _code("print(5)"), _code("print(6)"),
          _code("print(7)"), _code("print(8)"), _code("print(9)"), _code("print(10)"), Reply(text="Done.")], False),
    ],
)
async def test_the_card_of_a_cut_run_says_a_file_saved_as_it_ran_out_may_be_incomplete(
    artifacts: ParityArtifactRegistry,  # noqa: F811
    executions: list[str],  # noqa: F811
    replies: list[Reply],
    incomplete: bool,
) -> None:
    done, journal, _ = await _drive_to_limit(
        "make the report", *replies, max_turns=3 if incomplete else 9
    )
    assert done.status == "completed" and _presented(journal)
    (settled,) = _events(journal, "x.pipeshub.outcome.settled")
    assert (_INCOMPLETE in settled["presented"]["closing"]) is incomplete
    assert ("file" in settled["outcome"]["delivered"]) is incomplete


# --- the request's prefix, as each provider is sent it -------------------------------------------------


class _Sent(Exception):
    """The request was built; nothing is sent."""


_TRANSPORTS = {
    "openai-chat": lambda: OpenAITransport("key", "gpt-4o"),
    "openai-responses": lambda: OpenAITransport("key", "gpt-5.4"),
    "anthropic": lambda: AnthropicTransport("key", "claude-sonnet-4-5"),
    "bedrock": lambda: bedrock_converse.BedrockConverseTransport(
        region="us-east-1", credentials=bedrock_converse.AwsCredentials("a", "b"), model="anthropic.claude"
    ),
    "gemini": lambda: gemini.GeminiTransport("key", "gemini-2.5-pro"),
    "ollama": lambda: ollama.OllamaTransport(model="llama3"),
}
_ENDINGS = {
    "cut": (
        "save it as report.csv",
        [_code("print(1)"), _code("print(2)"), _code("print(3)"), _tool("knowledgegraph__search", query="x"),
         _code(CODE), Reply(text="done")],
        3,
    ),
    "failed-save": (
        "save it as report.csv",
        [_code(_BROKEN.format(n=1)), Reply(text="pasted: ..."), _code(CODE), Reply(text="done")],
        15,
    ),
}


def _unmarked(value: Any) -> Any:  # noqa: ANN401
    """``value`` without the cache marks, which move to the newest message by design."""
    if isinstance(value, dict):
        return {k: _unmarked(v) for k, v in value.items() if k != "cache_control"}
    return [_unmarked(v) for v in value] if isinstance(value, list) else value


@pytest.mark.parametrize("compiled", [False, True])
@pytest.mark.parametrize("ending", _ENDINGS)
@pytest.mark.parametrize("provider", _TRANSPORTS)
async def test_every_closing_request_only_appends_to_the_one_before(
    artifacts: ParityArtifactRegistry,  # noqa: F811
    executions: list[str],  # noqa: F811
    provider: str,
    ending: str,
    compiled: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HARNESS_CONTEXT_COMPILER", "true" if compiled else "false")
    text, replies, max_turns = _ENDINGS[ending]
    done, _, port = await _drive_to_limit(text, *replies, max_turns=max_turns)
    assert done.status == "completed"
    bodies: list[dict[str, Any]] = []

    async def send(_: Any, request: httpx.Request, **__: Any) -> None:  # noqa: ANN401
        bodies.append(json.loads(request.content))
        raise _Sent

    async def request(*args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        bodies.append(json.loads(json.dumps(kwargs.get("request_dict") or args[2], default=str)))
        raise _Sent

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    transport = _TRANSPORTS[provider]()
    if provider == "gemini":
        client = transport._client._api_client  # type: ignore[attr-defined]
        monkeypatch.setattr(client, "async_request", request)
        monkeypatch.setattr(client, "async_request_streamed", request)
    sent: list[dict[str, Any]] = []
    for call in port.calls:
        before = len(bodies)
        with pytest.raises(Exception):  # noqa: B017  each client wraps what ``send`` raises in its own error
            await transport.complete(
                call.messages, call.tools, call.system, system_blocks=call.system_blocks, tool_choice=call.tool_choice
            )
        assert len(bodies) > before
        sent.append(_unmarked(copy.deepcopy(bodies[before])))

    for previous, newer in zip(sent, sent[1:], strict=False):
        history = next(k for k in ("messages", "input", "contents") if k in previous)
        assert newer[history][: len(previous[history])] == previous[history]
        assert newer.get("tools") == previous.get("tools") and newer.get("system") == previous.get("system")


@pytest.mark.parametrize(
    ("saved", "requested", "named"),
    [
        (("report.md", "data.csv"), ("report.md",), "report.md"),  # the file that was asked for
        (("report.md", "data.csv"), (), "data.csv"),  # else the last one saved
        (("report.md",), ("report.md", "data.csv"), None),  # one is still missing: the card says that instead
        (("report.md", "figures.json"), ("Report.md",), "report.md"),  # the same file, as missing_files matches it
    ],
)
def test_the_card_names_the_file_that_may_be_incomplete(
    saved: tuple[str, ...], requested: tuple[str, ...], named: str | None
) -> None:
    ending = RunEnding("answered", answer="What I have.", truncated_by="turns", saved_while_ending=saved)
    empty = OutcomeLedger()
    settled = loop_settled(ending, "run-1", empty, Deliverable("answer"), saved=saved, requested=requested)
    assert settled is not None
    delivered = settled.event.data["outcome"]["delivered"]  # type: ignore[index]
    assert (delivered.get("file") or {}).get("path") == named  # type: ignore[union-attr]
    assert (f"**{named}** holds what" in settled.framed.closing) is (named is not None)


def test_the_card_names_only_a_file_written_as_the_run_ran_out() -> None:
    ending = RunEnding("answered", answer="What I have.", truncated_by="turns", saved_while_ending=("late.md",))
    settled = loop_settled(
        ending, "run-1", OutcomeLedger(), Deliverable("answer"), saved=("late.md", "early.md"), requested=()
    )
    assert settled is not None
    assert settled.event.data["outcome"]["delivered"]["file"]["path"] == "late.md"  # type: ignore[index]


# --- what counts as saved, through the real tools -------------------------------------------------------


@pytest.mark.parametrize("refused", [{"report.csv"}, {"report.csv", "notes.txt"}], ids=["part", "all"])
async def test_a_script_that_ran_but_whose_file_the_store_refused_is_a_failed_save(
    artifacts: ParityArtifactRegistry,  # noqa: F811
    executions: list[str],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    refused: set[str],
) -> None:
    register = artifacts.register_output
    once = set(refused)

    async def refusing(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        if kwargs["name"] in once:
            once.discard(kwargs["name"])
            raise OSError("the store is down")
        return await register(*args, **kwargs)

    monkeypatch.setattr(artifacts, "register_output", refusing)
    two = CODE + "(out / 'notes.txt').write_text('n')\n"
    done, journal, port = await _drive_to_limit(
        "save it as report.csv", _code(two), Reply(text=_DOCUMENT), _code(two), Reply(text="Saved."), max_turns=15
    )

    assert done.status == "completed" and len(port.calls) == 4 and not once
    assert "report.csv" in _presented(journal)


async def test_a_step_whose_script_wrote_no_file_keeps_the_pasted_document(
    artifacts: ParityArtifactRegistry,  # noqa: F811
    executions: list[str],  # noqa: F811
) -> None:
    done, journal, _ = await _drive_to_limit(
        "write the review and save it as review.docx",
        _code(_BROKEN.format(n=1)),
        Reply(text=_DOCUMENT),
        _code("import os; print(os.environ['OUTPUT_DIR'])"),
        Reply(text="I could not save it."),
        max_turns=15,
    )
    assert done.status == "completed"
    (finalized,) = _events(journal, "x.pipeshub.answer.finalized")
    assert finalized["answer"].count("Finding 39:") == 1 and finalized["answer"].endswith("I could not save it.")


async def test_the_product_final_answer_after_a_failed_save_gets_the_step(
    artifacts: ParityArtifactRegistry,  # noqa: F811
    executions: list[str],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PIPESHUB_ENABLE_FINAL_ANSWER", "true")
    done, journal, port = await _drive_to_limit(
        "save it as report.csv",
        _code(_BROKEN.format(n=1)),
        _tool("final_answer", answer_markdown=_DOCUMENT, sources_used=[]),
        _code(CODE),
        _tool("final_answer", answer_markdown="Saved.", sources_used=[]),
        max_turns=15,
    )
    assert done.status == "completed" and len(port.calls) == 4
    assert _presented(journal) == ["report.csv"]
    (finalized,) = _events(journal, "x.pipeshub.answer.finalized")
    assert finalized["answer"].startswith("Saved.") and "Finding 0:" not in finalized["answer"]
