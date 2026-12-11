"""Saving an artifact answers with a receipt (the artifact's id, the name the model gave it, its version), never the
content of anything the run read. The answer's label therefore holds what the run read and was shown, not an unknown
source for the save: a group-chat answer that wrote a file from public context is shown to the members, as the chat
loop shows it (its flow guard already counts the receipt as no content). Updating or promoting an artifact stays
unknown: its receipt names an artifact an earlier run may have written, whose reads this run's label does not hold.
Reading an artifact stays unknown too."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from app.agents.agent_loop.hooks.flow_guard import ARTIFACT_RECEIPTS
from app.harness.labels import LabelSource, own_work_label, tool_kind, unknown_label
from app.harness.tool_provenance import platform_rule
from harness_core.journal.types import JournalEvent
from harness_core.kernel.fold import invocation_id
from harness_core.provenance.rules import NO_CONTENT_RULE, OPAQUE_RULE
from harness_core.security.labels import label_of

if TYPE_CHECKING:
    from pydantic import JsonValue

RECEIPTS = ("artifacts__save_artifact", "artifacts_save_artifact")
# An update or a promote may name an artifact an earlier run wrote: its name and its reads are not this run's.
OTHER_RUNS = ("artifacts__update_artifact", "artifacts__promote_artifact")
READS = (
    *OTHER_RUNS,
    "artifacts__get_artifact_content",
    "artifacts__list_artifacts",
    "artifacts__get_artifact_download_url",
    "artifacts__get_record_download_url",
)


@pytest.mark.parametrize("name", RECEIPTS)
def test_an_artifact_receipt_carries_no_record_content(name: str) -> None:
    assert tool_kind(name) == "none"
    assert platform_rule(name, f"pipeshub@artifacts/{name.split('artifacts_', 1)[1].lstrip('_')}") == NO_CONTENT_RULE


@pytest.mark.parametrize("name", READS)
def test_an_artifact_read_stays_unknown(name: str) -> None:
    assert tool_kind(name) == "opaque"
    assert platform_rule(name, f"pipeshub@artifacts/{name.split('artifacts_', 1)[1].lstrip('_')}") == OPAQUE_RULE


def test_of_the_flow_guard_s_receipts_only_the_save_carries_no_content_for_the_label() -> None:
    assert {name for name in ARTIFACT_RECEIPTS if tool_kind(name) == "none"} == set(RECEIPTS)
    assert {name for name in ARTIFACT_RECEIPTS if "__" in name and tool_kind(name) == "opaque"} == set(OTHER_RUNS)


DIGEST = "sha256:" + "a" * 64


def _event(seq: int, event_type: str, data: dict[str, JsonValue]) -> JournalEvent:
    return JournalEvent(
        org_id="o", session_id="s", stream_id="s", seq=seq, run_id="run-1", type=event_type,
        critical=not event_type.startswith("x."), ts="2026-12-10T00:00:00Z", writer="worker", data=data,
    )


def _label(*names: str, cited: dict[str, JsonValue] | None = None) -> object:
    """The own-work label of a run whose one model turn called ``names`` (each ok), then journaled ``cited``."""
    events = [
        _event(1, "turn.started", {"turn": 1}),
        _event(2, "model.response", {
            "messageRef": {"ref": "cas/m", "hash": DIGEST, "size": 1},
            "toolCalls": [{"callId": f"c{i}", "modelName": n, "argsDigest": DIGEST} for i, n in enumerate(names)],
            "usage": {"inputTokens": 1, "outputTokens": 1}, "provider": "p", "transport": "t",
        }),
    ]
    for i in range(len(names)):
        events.append(_event(len(events) + 1, "tool.outcome", {
            "invocationId": invocation_id(1, i), "status": "ok", "labels": {"integrity": "internal"},
        }))
    if cited is not None:
        events.append(_event(len(events) + 1, "x.pipeshub.citations.recorded", cited))
    return own_work_label(events, "run-1")


@pytest.mark.parametrize("name", RECEIPTS)
def test_a_run_that_only_saved_a_file_has_a_complete_empty_label(name: str) -> None:
    assert _label(name) == label_of(())


@pytest.mark.parametrize("name", RECEIPTS)
def test_a_file_saved_from_a_search_is_labelled_with_the_records_it_read(name: str) -> None:
    label = _label("knowledgegraph__search", name, cited={"records": {"vr-1": {"id": "rec-1"}}})
    assert label == label_of({LabelSource("indexed", record_id="rec-1")})


@pytest.mark.parametrize("name", RECEIPTS)
def test_a_file_saved_after_an_unknown_read_stays_unknown(name: str) -> None:
    assert _label("jira__get_issue", name) == unknown_label()


@pytest.mark.parametrize("name", OTHER_RUNS)
def test_a_run_that_only_updated_or_promoted_a_file_stays_unknown(name: str) -> None:
    # The receipt names an artifact an earlier run may have written from content this run never read.
    assert _label(name) == unknown_label()
