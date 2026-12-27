"""``call_tool`` wrapped in another ``call_tool``: the model means the inner tool.

Live (lazy tool disclosure, quick mode), a model sent ``call_tool(name="call_tool", arguments={"name": "jira__get_issue",
"arguments": {...}})``. The call was refused with a message that did not say what to send instead, the model sent the
same call again and gave up, and the activity showed "Call tool" instead of the Jira read. One nested layer is now
unwrapped into the inner tool's own call; any other malformed call gets a refusal that names exactly what to resend.
"""

from __future__ import annotations

import pytest

from harness_core.kernel.core.messages import ToolCall
from harness_core.tools.call_tool import (
    CALL_TOOL,
    FETCH_TOOLS,
    SEARCH_TOOLS,
    unwrap_call,
    unwrapped,
)

JIRA = "jira__get_issue"
ARGS = {"issue_key": "PST-1"}


def test_a_call_tool_wrapped_in_a_call_tool_runs_the_inner_tool() -> None:
    assert unwrap_call({"name": CALL_TOOL, "arguments": {"name": JIRA, "arguments": ARGS}}) == (JIRA, ARGS)


def test_the_inner_tool_with_no_arguments_gets_an_empty_object() -> None:
    assert unwrap_call({"name": CALL_TOOL, "arguments": {"name": JIRA}}) == (JIRA, {})


def test_the_unwrapped_call_keeps_its_id_and_names_the_inner_tool() -> None:
    made = ToolCall(id="c1", name=CALL_TOOL, arguments={"name": CALL_TOOL, "arguments": {"name": JIRA, "arguments": ARGS}})
    call = unwrapped(made)
    assert (call.id, call.name, call.arguments) == ("c1", JIRA, ARGS)


def test_a_single_call_tool_is_unchanged() -> None:
    assert unwrap_call({"name": JIRA, "arguments": ARGS}) == (JIRA, ARGS)


def test_only_one_nested_layer_is_unwrapped() -> None:
    triple = {"name": CALL_TOOL, "arguments": {"name": CALL_TOOL, "arguments": {"name": JIRA, "arguments": ARGS}}}
    refusal = unwrap_call(triple)
    assert isinstance(refusal, str)
    assert unwrapped(ToolCall(id="c1", name=CALL_TOOL, arguments=triple)).name == CALL_TOOL, "its own refusal answers it"


@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"name": ""},
        {"name": 7},
        {"name": CALL_TOOL},
        {"name": CALL_TOOL, "arguments": {"arguments": ARGS}},
        {"name": CALL_TOOL, "arguments": {"name": CALL_TOOL}},
    ],
)
def test_a_call_with_no_tool_named_says_exactly_what_to_resend(arguments: dict[str, object]) -> None:
    refusal = unwrap_call(arguments)
    assert isinstance(refusal, str)
    assert 'call_tool(name="<the tool\'s name>", arguments={...})' in refusal
    assert "not wrapped in another call_tool" in refusal


@pytest.mark.parametrize("meta", [SEARCH_TOOLS, FETCH_TOOLS])
def test_a_search_or_fetch_through_call_tool_is_told_to_call_it_directly(meta: str) -> None:
    for arguments in ({"name": meta, "arguments": {"query": "jira"}}, {"name": CALL_TOOL, "arguments": {"name": meta}}):
        assert unwrap_call(arguments) == f"{meta} is not called through call_tool: call {meta} directly."


def test_arguments_that_are_not_an_object_name_the_tool_in_the_resend() -> None:
    for arguments in (
        {"name": JIRA, "arguments": '{"issue_key": "PST-1"}'},
        {"name": CALL_TOOL, "arguments": {"name": JIRA, "arguments": ["PST-1"]}},
    ):
        refusal = unwrap_call(arguments)
        assert isinstance(refusal, str)
        assert f'call_tool(name="{JIRA}", arguments={{...}})' in refusal


def test_a_very_long_name_is_cut_in_the_refusal() -> None:
    refusal = unwrap_call({"name": "x" * 5000, "arguments": "no"})
    assert isinstance(refusal, str) and len(refusal) < 400
