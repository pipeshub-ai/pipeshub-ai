"""E2E3-F3: a durable engine run's answer carries resolved citations, and a ref the run never read is dropped.

Found by the tool matrix (KN-6): ``PipesHubEngineRunPresenter.finished`` wrote ``citations: []`` and kept the engine's
text as it was, so a durable engine's cited answer showed no sources and kept an invented ``refN``.
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any

from app.harness.engines.answer import EngineAnswer
from app.harness.engines.presenter import ANSWER, PipesHubEngineRunPresenter
from harness_core.engines.durable.ports import ProgressStamp
from tests.unit.agents.adapter.conftest import make_context
from tests.unit.harness.engines.knowledge_fixtures import Q3, KnowledgeGraphSearch

if TYPE_CHECKING:
    import pytest


def _ref(context: Any) -> str:  # noqa: ANN401
    """The ref the run's mapper printed for its one block."""
    (ref,) = context.tool_state["citation_ref_mapper"].ref_to_url
    return ref


async def _searched() -> tuple[Any, list[str]]:
    """A run whose one knowledge call returned Q3's first block, labelled by the run's mapper."""
    context = make_context()
    search = KnowledgeGraphSearch(context.tool_state, {"q3": Q3})
    output = await search.execute(q="q3")
    return context, [str(output.data)]


async def test_f3_a_ref_the_run_read_becomes_a_citation_and_an_invented_one_is_dropped() -> None:
    context, read = await _searched()
    ref = _ref(context)
    text, citations = EngineAnswer(context, lambda: read)(f"Revenue grew 11% [q]({ref}), margins [m](ref42).")
    assert "ref42" not in text and ref not in text
    assert [c["metadata"]["recordId"] for c in citations] == ["rec-q3"]


async def test_an_invented_ref_the_engine_drops_is_counted_once(caplog: pytest.LogCaptureFixture) -> None:
    from tests.support.log_capture import logged_line

    context, read = await _searched()
    with caplog.at_level(logging.WARNING, logger="app.utils.citations"):
        EngineAnswer(context, lambda: read)(f"Revenue grew 11% [q]({_ref(context)}), margins [m](ref42).")
    line = logged_line(caplog.records, logging.WARNING, "citations.unresolved_refs")
    assert (line.cited, line.unresolved, line.dropped_before) == (2, 1, 1)


async def test_a_footnote_matching_no_record_is_not_counted_as_an_unresolved_ref(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Dropped from the saved citations, but not a citation id: `dropped_before` counts ids only, as the agent path does.
    context, read = await _searched()
    with caplog.at_level(logging.WARNING, logger="app.utils.citations"):
        EngineAnswer(context, lambda: read)("Revenue grew 11% [1].\n\nSources:\n[1] A title no run read")
    assert "citations.unresolved_refs" not in caplog.text


async def test_an_explicit_ref_in_a_footnote_the_engine_cannot_map_is_counted(caplog: pytest.LogCaptureFixture) -> None:
    from tests.support.log_capture import logged_line

    context, read = await _searched()
    with caplog.at_level(logging.WARNING, logger="app.utils.citations"):
        EngineAnswer(context, lambda: read)("Revenue grew 11% [1].\n\nSources:\n[1] [margins](ref42)")
    assert logged_line(caplog.records, logging.WARNING, "citations.unresolved_refs").dropped_before == 1


async def test_f3_a_footnote_naming_a_record_the_run_read_is_cited() -> None:
    context, read = await _searched()
    text, citations = EngineAnswer(context, lambda: read)("Revenue grew 11% [1].\n\nSources:\n[1] Q3 report")
    assert [c["metadata"]["recordId"] for c in citations] == ["rec-q3"], text


async def test_f3_a_ref_journaled_by_an_earlier_attempt_is_kept() -> None:
    """A resumed attempt restores the run's mapper but did not see the earlier attempt's texts."""
    context, _ = await _searched()
    _, citations = EngineAnswer(context, list)(f"Revenue grew 11% [q]({_ref(context)}).")
    assert [c["metadata"]["recordId"] for c in citations] == ["rec-q3"]


async def test_f3_the_finished_answer_event_carries_the_citations() -> None:
    context, read = await _searched()
    stamp = ProgressStamp("run-1", "trn_1", iter(range(100)).__next__)
    presenter = PipesHubEngineRunPresenter(answer=EngineAnswer(context, lambda: read))
    events = presenter.finished(stamp, success=True, reason=None, output=f"Revenue grew 11% [q]({_ref(context)}) [x](ref9).")
    (answer,) = [e.data for e in events if e.type == ANSWER]
    assert "ref9" not in str(answer["answer"])
    assert "rec-q3" in json.dumps(answer["citations"])
    plain = PipesHubEngineRunPresenter().finished(stamp, success=True, reason=None, output=f"text [q]({_ref(context)})")
    (unresolved,) = [e.data for e in plain if e.type == ANSWER]
    assert unresolved["citations"] == []


DIFF = "```diff\n--- a/f.py\n+++ b/f.py\n@@ -1,3 +1 @@\n-a\n+b\n"


async def test_an_engine_diff_is_recounted_and_the_trailer_inside_its_fence_dropped() -> None:
    context, read = await _searched()
    text, _ = EngineAnswer(context, lambda: read)(f"The fix:\n\n{DIFF}---\n**Confidence:** High\n```")
    assert text.endswith("@@ -1,1 +1,1 @@\n-a\n+b\n```"), text


async def test_an_engine_confidence_trailer_is_not_part_of_the_answer_text() -> None:
    context, read = await _searched()
    text, _ = EngineAnswer(context, lambda: read)(f"The fix:\n\n{DIFF}```\n\n---\nConfidence: high")
    assert "Confidence" not in text and text.endswith("```"), text


async def test_a_context_confidence_line_in_an_unclosed_diff_fence_is_kept() -> None:
    context, read = await _searched()
    diff = "```diff\n--- a/c.yml\n+++ b/c.yml\n@@ -1,2 +1,2 @@\n-name: x\n+name: y\n Confidence: high"
    text, _ = EngineAnswer(context, lambda: read)(diff)
    assert text.endswith("+name: y\n Confidence: high"), text


async def test_a_confidence_line_with_more_text_after_it_is_prose_and_kept() -> None:
    context, read = await _searched()
    text, _ = EngineAnswer(context, lambda: read)("It cannot be done here. Confidence: high. Note: none.")
    assert text.endswith("Confidence: high. Note: none."), text


async def test_the_finished_answer_event_drops_the_trailer_and_carries_no_engine_confidence() -> None:
    """ADR-RUN-03 D3: confidence comes from grounding, never the engine's self-report, so the event has none."""
    context, read = await _searched()
    stamp = ProgressStamp("run-1", "trn_1", iter(range(100)).__next__)
    events = PipesHubEngineRunPresenter(answer=EngineAnswer(context, lambda: read)).finished(
        stamp, success=True, reason=None, output="Done.\n\n---\nConfidence: Very High"
    )
    (answer,) = [e.data for e in events if e.type == ANSWER]
    assert answer["answer"] == "Done." and "confidence" not in answer


def test_chat_tl_r2_a_file_the_run_published_is_linked_to_its_artifact_not_its_sandbox_path() -> None:
    from harness_core.artifacts.types import ArtifactCard

    stamp = ProgressStamp("run-1", "trn_1", iter(range(100)).__next__)
    presenter = PipesHubEngineRunPresenter()

    def card(name: str, artifact_id: str, lifecycle: str) -> ArtifactCard:
        return ArtifactCard(artifact_id, 1, name, "text/markdown", 10, "DOCUMENT", lifecycle)  # type: ignore[arg-type]

    presenter.artifact(stamp, card("travel_policy.md", "rec-2", "draft"))
    presenter.artifact(stamp, card("travel_policy.md", "rec-2", "final"))
    presenter.artifact(stamp, card("old.md", "rec-3", "discarded"))
    output = "I wrote **`out/travel_policy.md`** and [out/old.md](out/old.md)."
    # MR-18: the kernel links the final text once (``LinksFiles``) and ends the run with it.
    events = presenter.finished(stamp, success=True, reason=None, output=presenter.linked(output))
    (answer,) = [e.data for e in events if e.type == ANSWER]
    assert answer["answer"] == "I wrote **[travel_policy.md](/record/rec-2)** and old.md."
    assert answer["partTexts"] == [answer["answer"]]


def test_finishing_an_engine_answer_never_imports_the_legacy_streaming_module() -> None:
    """Batch 74: ``finished`` imported ``app.utils.streaming`` (langchain and every provider SDK, ~4s) on the worker's
    event loop at the end of an engine run; under load that starved the lease renewal and the run was lost
    (``lease expired (self-fence)``). The link sanitizer and the confidence-trailer parser live in modules that import only ``re``."""
    import subprocess
    import sys

    code = (
        "import sys\n"
        "from app.harness.engines.presenter import PipesHubEngineRunPresenter\n"
        "from harness_core.engines.durable.ports import ProgressStamp\n"
        "stamp = ProgressStamp('run-1', 'trn_1', iter(range(10)).__next__)\n"
        "PipesHubEngineRunPresenter().finished(stamp, success=True, reason=None, output='see out/a.md')\n"
        "from types import SimpleNamespace\n"
        "from app.harness.engines.answer import EngineAnswer\n"
        "answer = EngineAnswer(SimpleNamespace(tool_state={}), list)\n"
        "diff = '```diff\\n--- a/f\\n+++ b/f\\n@@ -1,3 +1 @@\\n-a\\n+b\\n---\\nConfidence: high\\n```\\n\\nConfidence: high'\n"
        "PipesHubEngineRunPresenter(answer=answer).finished(stamp, success=True, reason=None, output=diff)\n"
        "assert 'app.utils.streaming' not in sys.modules, 'the legacy streaming module was imported'\n"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120, check=False)
    assert done.returncode == 0, done.stderr[-2000:]
