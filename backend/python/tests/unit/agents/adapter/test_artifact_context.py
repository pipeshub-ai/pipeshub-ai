"""Tests for `app.agents.agent_loop.hooks.artifact_context.artifact_context_reminder`
— the PRE_TURN hook that reminds the model about artifacts already
registered earlier in this conversation."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.agents.agent_loop.context import AgentContext
from app.agents.agent_loop.hooks.artifact_context import artifact_context_reminder
from app.harness.assembly.loop import GOAL_SLOT
from app.harness.citations import EVENT, CitationJournal
from app.harness.presentation import PipesHubPresenter
from app.models.entities import ArtifactType, LifecycleStatus
from app.modules.agents.context.told_files import ToldFiles
from app.modules.agents.privacy.sources_read import sources_read_of_state
from app.services.artifact_registry import ArtifactMetadata
from harness_core.journal import JournalEvent
from harness_core.tools.registry import ToolRegistry


async def _noop_next() -> None:
    return None


def _make_context(**overrides) -> AgentContext:
    defaults = {
        "org_id": "org-1", "user_id": "user-1", "user_email": "u@example.com",
        "conversation_id": "conv-1", "previous_conversations": [{"turn": 1}],
    }
    defaults.update(overrides)
    return AgentContext(**defaults)


def _make_turn_ctx(*, turn_index: int = 0, with_scope: bool = True):
    goal = SimpleNamespace(constraints=[])
    turn_scope = SimpleNamespace(run=SimpleNamespace(goal=goal)) if with_scope else None
    ctx = SimpleNamespace(turn_index=turn_index, scope=turn_scope)
    return ctx, goal


def _make_metadata(**overrides) -> ArtifactMetadata:
    defaults = {
        "artifact_id": "art-1", "org_id": "org-1", "conversation_id": "conv-1",
        "name": "chart.png", "logical_name": "chart.png", "artifact_type": ArtifactType.IMAGE,
        "mime_type": "image/png", "lifecycle_status": LifecycleStatus.PUBLISHED,
        "version": 1, "size_bytes": 9,
    }
    defaults.update(overrides)
    return ArtifactMetadata(**defaults)


class TestArtifactContextReminder:
    async def test_appends_reminder_when_artifacts_exist(self, monkeypatch) -> None:
        context = _make_context(graph_provider=MagicMock(), blob_store=MagicMock())
        registry = MagicMock()
        registry.list_for_conversation = AsyncMock(return_value=[_make_metadata()])
        monkeypatch.setattr(AgentContext, "artifact_registry", property(lambda self: registry))
        ctx, goal = _make_turn_ctx()

        await artifact_context_reminder(context)(ctx, _noop_next)

        assert len(goal.constraints) == 1
        assert "chart.png" in goal.constraints[0]
        assert "art-1" in goal.constraints[0]

    async def test_listing_actor_carries_the_chat_acl_version(self, monkeypatch) -> None:
        """The listing actor carries the aclVersion Node sent for this run."""
        context = _make_context(
            graph_provider=MagicMock(), blob_store=MagicMock(), acl_version=9, run_id="run-1",
        )
        registry = MagicMock()
        registry.list_for_conversation = AsyncMock(return_value=[])
        monkeypatch.setattr(AgentContext, "artifact_registry", property(lambda self: registry))
        ctx, _ = _make_turn_ctx()

        await artifact_context_reminder(context)(ctx, _noop_next)

        actor = registry.list_for_conversation.await_args.kwargs["actor"]
        assert (actor.acl_version, actor.run_id) == (9, "run-1")

    async def test_the_listing_is_told_which_files_the_run_may_be_told_about(self, monkeypatch) -> None:
        """In a run others read, the reminder names only the files every member may open and the ones the request
        picked (`told_files`): a file it names is a parent of the answer."""
        context = _make_context(graph_provider=MagicMock(), blob_store=MagicMock())
        told = ToldFiles(every_member_only=True, picked=frozenset({"art-1"}))
        monkeypatch.setattr(AgentContext, "told_files", property(lambda self: told))
        registry = MagicMock()
        registry.list_for_conversation = AsyncMock(return_value=[])
        monkeypatch.setattr(AgentContext, "artifact_registry", property(lambda self: registry))
        ctx, _ = _make_turn_ctx()
        await artifact_context_reminder(context)(ctx, _noop_next)
        assert registry.list_for_conversation.await_args.kwargs["told"] is told

    async def test_what_the_files_named_were_made_from_counts_as_read(self, monkeypatch) -> None:
        context = _make_context(graph_provider=MagicMock(), blob_store=MagicMock())
        made_from = frozenset({"rec-1"})
        listed = _make_metadata(source_record_ids=made_from, owner_record_ids=made_from)
        registry = MagicMock()
        registry.list_for_conversation = AsyncMock(return_value=[listed])
        monkeypatch.setattr(AgentContext, "artifact_registry", property(lambda self: registry))
        ctx, goal = _make_turn_ctx()

        await artifact_context_reminder(context)(ctx, _noop_next)

        assert sources_read_of_state(context.tool_state) == {"recordIds": ["rec-1"], "complete": True}
        # The model is told of the file, not of the records, and no copy of the metadata carries them.
        assert "rec-1" not in goal.constraints[0]
        assert "rec-1" not in listed.model_dump_json()

    @pytest.mark.parametrize("made_from", [frozenset({"rec-1"}), None], ids=["known", "unknown"])
    async def test_a_run_that_calls_no_tool_and_one_that_resumes_say_the_same(self, monkeypatch, made_from) -> None:
        """The reminder's files are journaled with the goal, before any tool call; the next attempt reads them back."""
        listed = _make_metadata(source_record_ids=made_from, owner_record_ids=made_from or frozenset())
        registry = MagicMock()
        registry.list_for_conversation = AsyncMock(return_value=[listed])
        monkeypatch.setattr(AgentContext, "artifact_registry", property(lambda self: registry))
        context = _make_context(graph_provider=MagicMock(), blob_store=MagicMock())
        ctx, _ = _make_turn_ctx()
        await artifact_context_reminder(context)(ctx, _noop_next)

        presenter = PipesHubPresenter(context, ToolRegistry(), citations=CitationJournal(context))
        [event] = [e for e in presenter.pre_run({GOAL_SLOT: {"description": "d"}}) if e.type == EVENT]
        expected = {"recordIds": sorted(made_from or ()), "complete": made_from is not None}
        assert sources_read_of_state(context.tool_state) == expected

        resumed = _make_context()
        await CitationJournal(resumed).restore([JournalEvent(
            org_id="org-1", session_id="conv-1", stream_id="conv-1", seq=1, run_id="run-1", attempt_id="att-1", fence=1,
            type=EVENT, schema_version=1, critical=False, ts="2026-10-01T12:00:00Z", writer="worker", visibility="owner",
            data=event.data,
        )])
        assert sources_read_of_state(resumed.tool_state) == expected

    async def test_includes_args_and_summary_from_conversation(self, monkeypatch) -> None:
        previous_conversations = [
            {
                "role": "bot_response",
                "content": "Found issues.",
                "tool_results": [
                    {
                        "tool_id": "c1",
                        "tool_name": "jira__search_issues",
                        "args": {"jql": "assignee = currentUser()", "maxResults": 50},
                        "result": "Found 47 issues",
                        "result_summary": "Found 47 issues",
                        "status": "success",
                        "artifact_id": "art-1",
                    },
                ],
            },
        ]
        context = _make_context(
            graph_provider=MagicMock(), blob_store=MagicMock(),
            previous_conversations=previous_conversations,
        )
        metadata = _make_metadata(
            artifact_id="art-1", name="tool_result_jira__search_issues.json",
            artifact_type=ArtifactType.OTHER, source_tool="jira__search_issues",
        )
        registry = MagicMock()
        registry.list_for_conversation = AsyncMock(return_value=[metadata])
        monkeypatch.setattr(AgentContext, "artifact_registry", property(lambda self: registry))
        ctx, goal = _make_turn_ctx()

        await artifact_context_reminder(context)(ctx, _noop_next)

        reminder = goal.constraints[0]
        assert "assignee = currentUser()" in reminder
        assert "maxResults" in reminder
        assert "Found 47 issues" in reminder

    async def test_includes_lineage_when_present(self, monkeypatch) -> None:
        context = _make_context(graph_provider=MagicMock(), blob_store=MagicMock())
        metadata = _make_metadata(derived_from_code_artifact_id="code-1")
        registry = MagicMock()
        registry.list_for_conversation = AsyncMock(return_value=[metadata])
        monkeypatch.setattr(AgentContext, "artifact_registry", property(lambda self: registry))
        ctx, goal = _make_turn_ctx()

        await artifact_context_reminder(context)(ctx, _noop_next)

        assert "derived_from_code_artifact_id=code-1" in goal.constraints[0]

    async def test_skips_when_not_first_turn(self, monkeypatch) -> None:
        context = _make_context(graph_provider=MagicMock(), blob_store=MagicMock())
        registry = MagicMock()
        registry.list_for_conversation = AsyncMock(return_value=[_make_metadata()])
        monkeypatch.setattr(AgentContext, "artifact_registry", property(lambda self: registry))
        ctx, goal = _make_turn_ctx(turn_index=1)

        await artifact_context_reminder(context)(ctx, _noop_next)

        assert goal.constraints == []
        registry.list_for_conversation.assert_not_awaited()

    async def test_skips_when_no_previous_conversations(self, monkeypatch) -> None:
        context = _make_context(
            graph_provider=MagicMock(), blob_store=MagicMock(), previous_conversations=[],
        )
        registry = MagicMock()
        registry.list_for_conversation = AsyncMock(return_value=[_make_metadata()])
        monkeypatch.setattr(AgentContext, "artifact_registry", property(lambda self: registry))
        ctx, goal = _make_turn_ctx()

        await artifact_context_reminder(context)(ctx, _noop_next)

        assert goal.constraints == []

    async def test_skips_when_registry_unavailable(self) -> None:
        context = _make_context()  # no graph_provider/blob_store -> artifact_registry is None
        ctx, goal = _make_turn_ctx()

        await artifact_context_reminder(context)(ctx, _noop_next)

        assert goal.constraints == []

    async def test_no_artifacts_leaves_constraints_untouched(self, monkeypatch) -> None:
        context = _make_context(graph_provider=MagicMock(), blob_store=MagicMock())
        registry = MagicMock()
        registry.list_for_conversation = AsyncMock(return_value=[])
        monkeypatch.setattr(AgentContext, "artifact_registry", property(lambda self: registry))
        ctx, goal = _make_turn_ctx()

        await artifact_context_reminder(context)(ctx, _noop_next)

        assert goal.constraints == []

    async def test_registry_failure_does_not_raise(self, monkeypatch) -> None:
        context = _make_context(graph_provider=MagicMock(), blob_store=MagicMock())
        registry = MagicMock()
        registry.list_for_conversation = AsyncMock(side_effect=RuntimeError("db down"))
        monkeypatch.setattr(AgentContext, "artifact_registry", property(lambda self: registry))
        ctx, goal = _make_turn_ctx()

        # Must not raise — a listing failure should never break the turn.
        await artifact_context_reminder(context)(ctx, _noop_next)
        assert goal.constraints == []


class TestReminderPointsAtAMechanismThatExists:
    """The reminder used to instruct the model to "pass THAT code artifact's
    name into run_code's input_artifacts, edit it, and re-run" — but
    input_artifacts only stages the file INSIDE the sandbox, where the model
    writing the program cannot see it, and no tool returned artifact text.
    So the instruction could not be followed and the model rewrote from
    scratch, losing the original styling.
    """

    async def test_reminder_names_the_content_reader(self, monkeypatch) -> None:
        context = _make_context(graph_provider=MagicMock(), blob_store=MagicMock())
        registry = MagicMock()
        registry.list_for_conversation = AsyncMock(
            return_value=[_make_metadata(derived_from_code_artifact_id="code-1")]
        )
        monkeypatch.setattr(AgentContext, "artifact_registry", property(lambda self: registry))
        ctx, goal = _make_turn_ctx()

        await artifact_context_reminder(context)(ctx, _noop_next)
        reminder = goal.constraints[0]

        assert "artifacts__get_artifact_content" in reminder
        # The id the model is told to feed it must be in the same message.
        assert "derived_from_code_artifact_id" in reminder

    async def test_reminder_covers_the_phrasings_users_actually_use(
        self, monkeypatch,
    ) -> None:
        context = _make_context(graph_provider=MagicMock(), blob_store=MagicMock())
        registry = MagicMock()
        registry.list_for_conversation = AsyncMock(return_value=[_make_metadata()])
        monkeypatch.setattr(AgentContext, "artifact_registry", property(lambda self: registry))
        ctx, goal = _make_turn_ctx()

        await artifact_context_reminder(context)(ctx, _noop_next)
        reminder = goal.constraints[0].lower()

        for phrase in ("update", "extend", "same style"):
            assert phrase in reminder, phrase
        # And it must still permit starting fresh — not every follow-up is
        # a variation on the last deliverable.
        assert "from scratch" in reminder
