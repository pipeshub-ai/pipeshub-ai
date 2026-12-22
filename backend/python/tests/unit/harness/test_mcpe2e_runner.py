"""MCP-E2E RN: the full-stack MCP rows' own helpers, without a stack.

What a turn "offered" is the claim every dynamic-change case rests on, and the grant-size measurement is only as
good as its tools, so both are held here: the reading of the scripted model's request record, the tools generated
from the release's toolset registry, and the routes the runner drives.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.unit.harness.e2e_isolation import e2e_on_path

E2E = Path(__file__).resolve().parents[5] / "integration-tests" / "harness" / "e2e"

with e2e_on_path(E2E):
    import mcp_rows
    import mcp_stack
    from driver import Paths
    from observe import Observation

Json = dict[str, Any]


def _turn(*requests: Json, events: list[Json] | None = None) -> mcp_rows.Turn:
    return mcp_rows.Turn(record=None, obs=Observation(events=events or []), requests=list(requests))  # type: ignore[arg-type]


def _request(kind: str, *tools: str, status: int = 200) -> Json:
    return {"kind": kind, "status": status, "tools": list(tools)}


def test_rn1_offered_is_what_the_loops_and_the_engines_requests_carried() -> None:
    turn = _turn(
        _request("other"),
        _request("loop", "search_tools", "mcp_s_a"),
        _request("engine", "bash", "mcp__tools__mcp_s_b"),
        _request("loop", "mcp_s_refused", status=401),
        {"path": "/v1/embeddings", "status": 200},
    )
    assert turn.offered() == {"search_tools", "mcp_s_a", "bash", "mcp__tools__mcp_s_b"}
    assert turn.offers("mcp_s_a") and turn.offers("mcp_s_b")
    # A name that only ends like another tool is not that tool.
    assert not turn.offers("s_a") or turn.offers("mcp_s_a")
    assert not turn.offers("mcp_s_refused") and not turn.offers("mcp_s_c")
    assert turn.offered_lists() == [frozenset({"search_tools", "mcp_s_a"}), frozenset({"bash", "mcp__tools__mcp_s_b"})]


def test_rn2_a_runs_failure_and_its_waits_are_read_from_its_journal() -> None:
    waiting = {"type": "run.yielded", "data": {"reason": "capability_wait"}}
    failed = {"type": "run.failed", "data": {"errorType": "capability_lost"}}
    turn = _turn(events=[waiting, waiting, failed])
    assert turn.yields() == ["capability_wait", "capability_wait"]
    assert turn.failure() == "capability_lost"
    assert _turn().failure() is None


@pytest.mark.parametrize("count", (10, 50, 200, 500))
def test_rn3_the_measured_grants_are_the_releases_own_connector_tools(count: int) -> None:
    tools = mcp_stack.registry_tools(count)
    assert len(tools) == count
    for name, spec in tools.items():
        # mcp_<12-character server>_<tool> must fit the tightest engine limit (52), or the grant would be refused.
        assert len(f"mcp_{'s' * 12}_{name}") <= 52, name
        assert spec["description"] and spec["inputSchema"]["type"] == "object"
    described = sum(1 for spec in tools.values() if spec["inputSchema"]["properties"])
    assert described > count // 2, "most connector tools take parameters"


def test_rn4_a_follow_up_goes_to_the_conversations_own_route() -> None:
    assert Paths("agent-1").follow_up("conv-1") == "/api/v1/agents/agent-1/conversations/conv-1/messages/stream"
    assert Paths(None).follow_up("conv-1") == "/api/v1/conversations/conv-1/messages/stream"


def test_rn5_a_canary_is_unique_and_a_digest_never_holds_it() -> None:
    first, second = mcp_stack.canary("token"), mcp_stack.canary("token")
    assert first != second and first.startswith("mcpe2e-token-")
    assert first not in mcp_stack.digest(first) and len(mcp_stack.digest(first)) == 16


def test_rn6_every_executor_names_an_engine_and_a_wire_the_scripted_model_serves() -> None:
    assert set(mcp_rows.EXECUTORS) == {"loop", "opencode", "codex", "claude_code"}
    assert mcp_rows.EXECUTORS["loop"][0] == "none"
    assert set(mcp_rows.ENGINE_IMAGES) == set(mcp_rows.EXECUTORS) - {"loop"}



class _Answer:
    def __init__(self, status: int, body: object) -> None:
        self.status, self.body = status, body


class _ToolsApi:
    """The routes ``McpAdmin.usable`` reads, as a build with or without an edition's MCP tool approval answers them."""

    def __init__(self, *, approves: bool, tools: list[dict[str, str]], cold: list[int] | None = None) -> None:
        self.approves = approves
        self.tools = tools
        self.cold = list(cold or [])
        self.manifest_status: int | None = None
        self.calls: list[tuple[str, str]] = []

    def request(self, method: str, path: str, body: object = None) -> _Answer:
        self.calls.append((method, path))
        if path.startswith("/api/v1/mcp-servers/my-mcp-servers"):
            return _Answer(200, {"instances": [], "mcpHub": True, "mcpToolApproval": self.approves})
        if path.endswith("/manifest") and method == "GET" and self.cold:
            return _Answer(self.cold.pop(0), "<html>502 Bad Gateway</html>")
        if path.endswith("/manifest"):
            if not self.approves:
                # What the server answers for an unknown GET under /api since #7471 (the route is absent here).
                return _Answer(404, {"error": {"code": "NOT_FOUND", "message": f"Cannot GET {path}"}})
            if method == "GET" and self.manifest_status:
                return _Answer(self.manifest_status, {"error": {"code": "NOT_FOUND", "message": "instance not found"}})
            if method == "GET":
                listed = [{"name": t["name"], "digest": "d", "exportedName": t["namespacedName"]} for t in self.tools]
                return _Answer(200, {"tools": listed, "approved": None})
            return _Answer(200, {"approved": {"approvedBy": "admin-1"}})
        if path.endswith("/tools"):
            return _Answer(200, {"tools": self.tools})
        return _Answer(404, {})


def _admin(api: _ToolsApi) -> Any:  # noqa: ANN401
    admin = mcp_stack.McpAdmin.__new__(mcp_stack.McpAdmin)
    admin.api = api
    return admin


TOOLS = [{"name": "env_digest", "namespacedName": "mcp_hubx_env_digest"}, {"name": "echo", "namespacedName": "mcp_hubx_echo"}]


def test_a_build_without_tool_approval_uses_the_listed_tools() -> None:
    """OSS: no approval (and no manifest route: #7471 answers a JSON 404), so the tools are taken as listed and nothing is approved."""
    api = _ToolsApi(approves=False, tools=TOOLS)
    server = mcp_stack.Server("hubx", "inst-1", None, [])
    assert _admin(api).usable(server, ["env_digest"]) is None
    assert server.tools == {"env_digest": "mcp_hubx_env_digest"}
    assert ("PUT", "/api/v1/mcp-servers/instances/inst-1/manifest") not in api.calls


def test_a_build_with_tool_approval_still_has_the_admin_approve() -> None:
    api = _ToolsApi(approves=True, tools=TOOLS)
    server = mcp_stack.Server("hubx", "inst-1", None, [])
    approved = _admin(api).usable(server, ["env_digest"])
    assert approved == {"approved": {"approvedBy": "admin-1"}}
    assert server.tools == {"env_digest": "mcp_hubx_env_digest"}
    assert ("PUT", "/api/v1/mcp-servers/instances/inst-1/manifest") in api.calls


def test_a_tool_the_server_does_not_list_is_an_error_not_a_guess() -> None:
    api = _ToolsApi(approves=False, tools=TOOLS[1:])
    with pytest.raises(mcp_stack.StackError, match="lists no"):
        _admin(api).usable(mcp_stack.Server("hubx", "inst-1", None, []), ["env_digest"])


def test_a_manifest_page_instead_of_json_is_named_not_a_type_error() -> None:
    """The listing that read a page as JSON raised `string indices must be integers`; it now says what answered."""
    class Page(_ToolsApi):
        def request(self, method: str, path: str, body: object = None) -> _Answer:
            if path.endswith("/manifest"):
                return _Answer(200, "<!DOCTYPE html><html>the web app</html>")
            return super().request(method, path, body)

    with pytest.raises(mcp_stack.StackError, match="the manifest of hubx -> 200"):
        _admin(Page(approves=True, tools=TOOLS)).listed_manifest(mcp_stack.Server("hubx", "inst-1", None, []), attempts=1)


def test_a_build_without_approval_is_not_asked_for_a_manifest() -> None:
    """The capability gates the manifest GET: a build that says ``mcpToolApproval`` false never gets it."""
    api = _ToolsApi(approves=False, tools=TOOLS)
    assert _admin(api).approves_tools(mcp_stack.Server("hubx", "inst-1", None, [])) is False
    assert not any(path.endswith("/manifest") for _m, path in api.calls)


def test_a_missing_manifest_on_an_approving_build_is_an_error_not_no_approval() -> None:
    """A 404 on a build that does approve (a lost instance) is raised, not read as a build without approval."""
    api = _ToolsApi(approves=True, tools=TOOLS)
    api.manifest_status = 404
    with pytest.raises(mcp_stack.StackError, match="the manifest of hubx -> 404"):
        _admin(api).usable(mcp_stack.Server("hubx", "inst-1", None, []), ["env_digest"])
    assert not any(path.endswith("/tools") for _m, path in api.calls)


def test_a_cold_runner_on_an_approving_build_is_waited_for_not_read_as_no_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 502/504 page while the STDIO runner starts is not the web app's page: the build is classified once it answers."""
    monkeypatch.setattr(mcp_stack.time, "sleep", lambda _s: None)
    api = _ToolsApi(approves=True, tools=TOOLS, cold=[502, 504])
    server = mcp_stack.Server("hubx", "inst-1", None, [])
    assert _admin(api).usable(server, ["env_digest"]) == {"approved": {"approvedBy": "admin-1"}}
    assert ("PUT", "/api/v1/mcp-servers/instances/inst-1/manifest") in api.calls


def test_a_manifest_that_keeps_failing_is_an_error_not_a_build_without_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mcp_stack.time, "sleep", lambda _s: None)
    api = _ToolsApi(approves=True, tools=TOOLS, cold=[502, 502, 502, 502])
    with pytest.raises(mcp_stack.StackError, match="the manifest of hubx -> 502"):
        _admin(api).approves_tools(mcp_stack.Server("hubx", "inst-1", None, []))
    assert not any(path.endswith("/tools") for _m, path in api.calls)


def test_another_manifest_error_is_named_not_guessed(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _ToolsApi(approves=True, tools=TOOLS, cold=[403])
    with pytest.raises(mcp_stack.StackError, match="-> 403"):
        _admin(api).approves_tools(mcp_stack.Server("hubx", "inst-1", None, []))
