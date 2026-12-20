"""Pattern-match log lines carry counts and lengths, never the user's search words.

The LLM-built grep command, the query it came from, a rejected command and grep's
output all quote what the user searched for.
"""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.utils import pattern_match as pm
from tests.support.log_capture import assert_text_free

WORD = "zqxsearchword"


@pytest.fixture
def log(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    caplog.set_level(logging.DEBUG)
    return caplog


async def test_generated_and_rejected_commands_are_not_logged(log) -> None:
    answer = pm.GrepCommandResult(
        grep_commands=[f'grep -rli "{WORD}" .', f"perl -e {WORD}"],
        reasoning="r",
    )
    structured = MagicMock(ainvoke=AsyncMock(return_value={"raw": None, "parsed": answer, "parsing_error": None}))
    with patch("app.utils.streaming._apply_structured_output", return_value=structured), patch(
        "app.agent_loop_lib.transport.opik_tracing.build_langchain_opik_callbacks", return_value=[],
    ):
        commands = await pm.generate_grep_command_via_llm(WORD, MagicMock(), logging.getLogger("test.grep"))

    assert commands and WORD in commands[0]
    messages = [r.getMessage() for r in log.records]
    assert any("generated 1 command(s)" in m for m in messages), messages
    assert any("rejected a command" in m for m in messages), messages
    assert_text_free(log.records, WORD)


async def test_the_pipeline_logs_no_query_or_command(log) -> None:
    config_service = AsyncMock()
    config_service.get_config = AsyncMock(return_value={"storageType": "local"})
    with patch.object(pm, "resolve_connector_ids_for_search", AsyncMock(return_value=["c1"])), patch.object(
        pm, "run_pattern_match", AsyncMock(return_value=[])
    ):
        await pm.execute_pattern_match_pipeline(
            query=f"{WORD} budget",
            config_service=config_service,
            org_id="org-1",
            user_id="user-1",
            graph_provider=AsyncMock(),
            filters=None,
            logger_instance=logging.getLogger("test.pipeline"),
            grep_command=f"grep -rli {WORD} . ; rm -rf /",
        )

    messages = [r.getMessage() for r in log.records]
    assert any("grep of" in m for m in messages), messages
    assert_text_free(log.records, WORD)
