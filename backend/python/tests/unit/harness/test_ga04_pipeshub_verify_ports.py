"""GA-04 (G-05) on PipesHub's ports: a verify command runs through the run's own ``run_code`` (as a person's ``/run``
does) and reads its exit status; a run without ``run_code`` has no command port, so a command check fails closed."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from app.harness.assembly.command_run import RUN_CODE
from app.harness.run_gates import RunCodeCommands, pipeshub_verify_ports
from harness_core.effects.types import ToolContext, ToolExecution

if TYPE_CHECKING:
    from harness_core.effects.types import ToolEffect
    from harness_core.kernel.core.messages import ToolCall
    from harness_core.kernel.core.tool_schema import ToolSchema

CTX = ToolContext("run-1", "org-1", "verify", "att-1", "org-1:run-1:verify")


class _RunCode:
    def __init__(self, execution: ToolExecution) -> None:
        self.execution = execution
        self.calls: list[ToolCall] = []

    def describe_call(self, call: ToolCall) -> ToolEffect | None:
        return None

    def schemas(self) -> list[ToolSchema] | None:
        return None

    async def execute(self, call: ToolCall, ctx: ToolContext) -> ToolExecution:
        self.calls.append(call)
        return self.execution


async def test_ga04_a_command_runs_through_run_code_and_reads_its_exit_status() -> None:
    tool = _RunCode(ToolExecution(status="error", content=json.dumps({"exit_code": 1, "stdout": "1 failed, 3 passed"})))
    outcome = await RunCodeCommands(tool, CTX).run(["pytest", "-q"], timeout_s=60)
    assert (outcome.exit_code, outcome.timed_out) == (1, False)
    assert "1 failed" in outcome.tail
    (call,) = tool.calls
    assert call.name == RUN_CODE and "pytest -q" in str(call.arguments["code"]) and call.arguments["timeout"] == 60.0


async def test_ga04_a_command_that_passes_and_one_that_times_out() -> None:
    ok = await RunCodeCommands(_RunCode(ToolExecution(status="ok", content={"exit_code": 0})), CTX).run(["make"], timeout_s=5)
    assert ok.exit_code == 0
    late = await RunCodeCommands(_RunCode(ToolExecution(status="timeout", content="")), CTX).run(["make"], timeout_s=5)
    assert late.timed_out


def test_ga04_without_run_code_there_is_no_command_port() -> None:
    ports = pipeshub_verify_ports(context=object(), workspace=None, tools=_RunCode(ToolExecution("ok", "")), has_run_code=False, ctx=CTX)
    assert ports.commands is None and ports.files is None and ports.citations is not None


async def test_a_chat_citation_is_a_source_the_run_read_by_its_record_and_block() -> None:
    """MEM-V2-CIT-1b QA r2-3: a chat citation's content is emptied before it leaves the answer path; the gate finds its
    words in the block the run read, so a quotation from that chat still checks."""
    from app.harness.run_gates import RunCitationSources
    from harness_core.gates.verify import check_citations
    from tests.unit.agents.adapter.conftest import make_context

    said = "We agreed to ship the plan in May."

    def chat(record_id: str, blocks: list[tuple[str, str]]) -> dict[str, object]:
        return {
            "id": record_id, "org_id": "org-1", "virtual_record_id": f"vr-{record_id}", "record_name": "A",
            "record_type": "CHAT", "origin": "CONNECTOR", "connector_name": "", "mime_type": "text/plain", "weburl": "",
            "block_containers": {"blocks": [
                {"id": block_id, "index": i, "type": "text", "data": text} for i, (block_id, text) in enumerate(blocks)
            ], "block_groups": []},
        }

    context = make_context()
    # Another chat holding a block of the same id, read first: the block is found by its own record.
    context.tool_state["tool_records"] = [
        chat("chat:sess-b", [("pv-2", "Something else entirely.")]),
        chat("chat:sess-a", [("pv-1", "An earlier message."), ("pv-2", said)]),
    ]
    target = "https://app.example/record/chat:sess-a/preview#blockIndex=1"
    sources = RunCitationSources(context)
    assert await sources.source_text(target) == said
    result = await check_citations(f'You wrote "ship the plan in May" [1]({target}).', sources)
    assert result.passed, result
    assert await sources.source_text("https://app.example/record/chat:other/preview#blockIndex=0") is None


async def test_a_citation_with_content_is_read_by_its_content() -> None:
    """QA r3-2: the block fallback is only for a citation left without words; a search hit the run read (no record
    loaded) is its own passage."""
    from app.harness.run_gates import RunCitationSources
    from tests.unit.agents.adapter.conftest import make_context

    url = "https://app.example/record/rec-9/preview#blockIndex=3"
    context = make_context()
    context.tool_state["final_results"] = [{
        "block_type": "text", "block_web_url": url, "content": "Revenue grew 12% in Q3.", "virtual_record_id": "vr-9",
        "metadata": {"recordId": "rec-9", "blockId": "b9", "blockType": "text", "blockText": "Revenue grew 12% in Q3."},
    }]
    assert await RunCitationSources(context).source_text(url) == "Revenue grew 12% in Q3."


async def test_a_chat_citation_of_a_code_block_is_read_from_the_code_it_holds() -> None:
    """A code block keeps its source in ``data["text"]``, which is what its quote was made from."""
    from app.harness.run_gates import RunCitationSources
    from tests.unit.agents.adapter.conftest import make_context

    code = "def ship():\n    return 'May'"
    context = make_context()
    context.tool_state["tool_records"] = [{
        "id": "chat:sess-c", "org_id": "org-1", "virtual_record_id": "vr-c", "record_name": "C", "record_type": "CHAT",
        "origin": "CONNECTOR", "connector_name": "", "mime_type": "text/plain", "weburl": "",
        "block_containers": {"blocks": [{"id": "pv-1", "index": 0, "type": "code", "data": {"text": code}}], "block_groups": []},
    }]
    target = "https://app.example/record/chat:sess-c/preview#blockIndex=0"
    assert await RunCitationSources(context).source_text(target) == code
