"""R47-POLISH: what the e2e lane's seed and scripts give every stack.

- R46LANE-FU-2: Projects is a Labs flag that is off by default, and the projects API answers 403 while it is off,
  so the matrix rows that make a project failed on every stack. ``seed.py seed`` (run on every stack) turns on the
  flag the product reads, under the name the product reads it by.
- R46LANE-FU-4: every Playwright worker signs in once as the same admin, so the account's sign-in limit (10 a minute)
  made them wait out 429s. The lane's env file gives the setting Node's sign-in limiter reads an allowance, as it
  does ``MAX_REQUESTS_PER_MINUTE``; Compose hands it to the app with the product default for every other stack.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from typing import TYPE_CHECKING, Any

import pytest

from tests.cohesion.compose_files import BASE as BASE_COMPOSE
from tests.cohesion.compose_files import compose_services
from tests.cohesion.support import REPO_ROOT

if TYPE_CHECKING:
    from pathlib import Path
    from types import ModuleType

E2E = REPO_ROOT / "deployment" / "e2e"
NODE_SRC = REPO_ROOT / "backend" / "nodejs" / "apps" / "src"
PROJECTS_FEATURE = NODE_SRC / "modules" / "projects" / "utils" / "projects-feature.ts"
APP_CONFIG = NODE_SRC / "modules" / "tokens_manager" / "config" / "config.ts"
RUN_SH = E2E / "run.sh"
FLAG_DEFS = NODE_SRC / "modules" / "configuration_manager" / "constants" / "constants.ts"
SETTINGS = "/api/v1/configurationManager/platform/settings"
EFFECTIVE = "/api/v1/configurationManager/platform/feature-flags/effective"


def _projects_flag() -> str:
    """The flag ``requireProjectsEnabled`` gates the projects API on, read from its source."""
    found = re.findall(r"featureFlags\.([A-Z_]+) === true", PROJECTS_FEATURE.read_text(encoding="utf-8"))
    assert len(found) == 1, f"expected one flag read in {PROJECTS_FEATURE.name}, found {found}"
    return found[0]


def _load_seed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> ModuleType:
    for name, value in {"E2E_API": "http://seed.invalid", "E2E_ADMIN_EMAIL": "admin@e2e.invalid",
                        "E2E_ADMIN_PASSWORD": "unused", "E2E_LLM_KEY": "unused",
                        "E2E_STATE": str(tmp_path / "state.json")}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.syspath_prepend(str(E2E))
    spec = importlib.util.spec_from_file_location("pxh_e2e_seed_r47", E2E / "seed.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "pxh_e2e_seed_r47", module)
    spec.loader.exec_module(module)
    return module


def test_no_test_folder_is_imported_under_the_name_of_a_lane_module() -> None:
    """pytest names a test folder's package from its highest ancestor with an ``__init__.py``. Without one in
    ``tests/unit/harness``, its ``engines`` folder was imported as ``engines``, and the seed's ``import engines`` got it."""
    tests = REPO_ROOT / "backend" / "python" / "tests"
    top_level = {p.parent.name for p in tests.rglob("__init__.py") if not (p.parent.parent / "__init__.py").exists()}
    assert "unit" in top_level
    assert sorted(top_level & {p.stem for p in E2E.glob("*.py")}) == []


def test_r46lane_fu2_the_projects_flag_is_off_by_default_so_the_lane_must_turn_it_on() -> None:
    flag = _projects_flag()
    text = FLAG_DEFS.read_text(encoding="utf-8")
    block = text[text.index(f"key: '{flag}'") :]
    block = block[: block.index("}")]
    assert "defaultEnabled: false" in block, f"{flag} is no longer off by default; the seed's step may go"


def test_r46lane_fu2_seed_turns_on_the_flag_the_projects_api_reads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    flag = _projects_flag()
    seed = _load_seed(monkeypatch, tmp_path)
    # A stack seeded before: the org, models and agent exist, so only the per-seed steps call the API.
    (tmp_path / "state.json").write_text(json.dumps(
        {"orgId": "o1", "llmKey": "llm-1", "embeddingKey": "emb-1", "agentKey": "a1"}), encoding="utf-8")
    stored: dict[str, Any] = {"featureFlags": {"ENABLE_MCP": True}, "fileUploadMaxSizeBytes": 1024}
    posted: list[dict[str, Any]] = []

    def call(method: str, path: str, body: Any = None, token: str | None = None,  # noqa: ANN401
             headers: dict[str, str] | None = None, timeout: float = 120) -> tuple[Any, dict[str, str]]:
        if path == "/api/v1/userAccount/initAuth":
            return None, {"x-session-token": "s"}
        if path == "/api/v1/userAccount/authenticate":
            return {"accessToken": "t"}, {}
        if path == "/api/v1/configurationManager/ai-models":
            return {"models": {"llm": [{"modelKey": "llm-1", "isDefault": True}]}}, {}
        if path == SETTINGS and method == "POST":
            posted.append(body)
            stored.update(json.loads(json.dumps(body)))
            return None, {}
        if path == SETTINGS:
            return json.loads(json.dumps(stored)), {}
        if path == EFFECTIVE:
            return {"featureFlags": dict(stored["featureFlags"])}, {}
        return None, {}

    monkeypatch.setattr(seed, "call", call)
    seed.seed()

    assert stored["featureFlags"].get(flag) is True, f"seed.py seed left {flag} {stored['featureFlags'].get(flag)!r}"
    assert stored["featureFlags"].get("ENABLE_MCP") is True, "turning Projects on must keep the other Labs flags"
    assert all(b.get("fileUploadMaxSizeBytes") == 1024 for b in posted), "the stored upload limit must be kept"


def _sign_in_limit_setting() -> tuple[str, int]:
    """The environment name and default behind ``maxAuthRequestsPerMinute``, read from Node's app config."""
    found = re.findall(r"maxAuthRequestsPerMinute: perMinuteLimit\(\s*'([A-Z_]+)',\s*(\d+),?\s*\)",
                       APP_CONFIG.read_text(encoding="utf-8"))
    assert len(found) == 1, f"expected one sign-in limit read in {APP_CONFIG.name}, found {found}"
    return found[0][0], int(found[0][1])


def test_r46lane_fu4_the_lane_env_gives_the_sign_in_limiter_an_allowance() -> None:
    name, default = _sign_in_limit_setting()
    assert default == 10, "the product's sign-in limit changed; the lane's allowance was sized against 10"
    values = re.findall(rf"^{name}=(\S*)$", RUN_SH.read_text(encoding="utf-8"), flags=re.MULTILINE)
    assert len(values) == 1, f"run.sh's stack env must set {name} once, found {values}"
    # Sixteen workers' sign-ins and the specs' own UI sign-ins land in the same minute.
    assert values[0].isdigit() and int(values[0]) >= 100, f"{name}={values[0]} is no allowance"


def test_r46lane_fu4_compose_hands_the_setting_to_the_app_with_the_product_default() -> None:
    name, default = _sign_in_limit_setting()
    environment = compose_services(BASE_COMPOSE)["pipeshub-ai"].get("environment") or []
    assert f"{name}=${{{name}:-{default}}}" in environment, f"the app is not given {name} from the env file"
    for overlay in (E2E / "docker-compose.e2e.yml", E2E / "docker-compose.matrix.yml"):
        for service in compose_services(overlay).values():
            entries = service.get("environment") or []
            listed = entries.items() if isinstance(entries, dict) else (e.partition("=")[::2] for e in entries)
            assert all(key != name for key, _ in listed), f"{overlay.name} pins {name} over the lane's env file"


def _http_stub(monkeypatch: pytest.MonkeyPatch, seed: ModuleType, mine: dict[str, Any],
               manifest_status: int = 200, manifest_body: Any = None) -> list[str]:  # noqa: ANN401
    """Stubs the wire, not ``call``: /my-mcp-servers answers ``mine`` and the manifest GET ``manifest_status``."""
    import io
    import urllib.error

    sent: list[str] = []

    class Answer(io.BytesIO):
        headers: dict[str, str] = {}

        def __enter__(self) -> Answer:
            return self

    def urlopen(request: Any, timeout: float = 0) -> Answer:  # noqa: ANN401
        sent.append(f"{request.get_method()} {request.selector}")
        if request.selector.startswith("/api/v1/mcp-servers/my-mcp-servers"):
            return Answer(json.dumps(mine).encode())
        if request.get_method() == "GET" and request.selector.endswith("/manifest"):
            raw = json.dumps(manifest_body or {}).encode()
            if manifest_status >= 400:
                raise urllib.error.HTTPError(request.full_url, manifest_status, "x", {}, io.BytesIO(raw))  # type: ignore[arg-type]
            return Answer(raw)
        return Answer(b"")

    monkeypatch.setattr(seed.urllib.request, "urlopen", urlopen)
    return sent


NOT_FOUND = {"error": {"code": "NOT_FOUND", "message": "Cannot GET /x"}}


def _gets_manifest(sent: list[str]) -> bool:
    return any(s.startswith("GET") and s.endswith("/manifest") for s in sent)


def _puts(sent: list[str]) -> list[str]:
    return [s for s in sent if s.startswith("PUT")]


@pytest.mark.parametrize("mine", [{"mcpHub": True, "mcpToolApproval": False}, {"mcpHub": True}, {}])
def test_seed_asks_for_no_manifest_on_a_build_without_tool_approval(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mine: dict[str, Any],
) -> None:
    """The capability gates the GET: since #7471 the route a build without approval lacks answers a JSON 404, and a
    server from before ``mcpToolApproval`` says nothing; neither is sent a manifest request."""
    seed = _load_seed(monkeypatch, tmp_path)
    sent = _http_stub(monkeypatch, seed, mine, 404, NOT_FOUND)
    seed.approve_mcp_tools("tok", "i1")
    assert not _gets_manifest(sent)
    assert _puts(sent) == []


@pytest.mark.parametrize("status", [404, 401, 403, 500])
def test_seed_raises_on_any_manifest_failure_of_a_build_that_approves(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, status: int,
) -> None:
    """A 404 there is a lost instance or a misrouted proxy, so it fails the seed like a 403 or a 500 does."""
    seed = _load_seed(monkeypatch, tmp_path)
    sent = _http_stub(monkeypatch, seed, {"mcpHub": True, "mcpToolApproval": True}, status, NOT_FOUND)
    with pytest.raises(seed.SeedError, match=str(status)) as raised:
        seed.approve_mcp_tools("tok", "i1")
    assert raised.value.status == status
    assert _puts(sent) == []


def test_seed_approves_what_the_manifest_lists_on_a_build_that_approves(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    seed = _load_seed(monkeypatch, tmp_path)
    sent = _http_stub(monkeypatch, seed, {"mcpHub": True, "mcpToolApproval": True}, 200,
                      {"tools": [{"name": "create_ticket", "digest": "d1", "status": "unapproved"}]})
    seed.approve_mcp_tools("tok", "i1")
    assert _puts(sent) == ["PUT /api/v1/mcp-servers/instances/i1/manifest"]


def test_seed_approve_mcp_tools_says_whether_it_approved(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    seed = _load_seed(monkeypatch, tmp_path)
    _http_stub(monkeypatch, seed, {"mcpHub": True, "mcpToolApproval": False})
    assert seed.approve_mcp_tools("tok", "i1") is False
    _http_stub(monkeypatch, seed, {"mcpHub": True, "mcpToolApproval": True}, 200, {"tools": []})
    assert seed.approve_mcp_tools("tok", "i1") is True


class _Durable:
    """``seed_durable`` with the API calls stubbed, recording the approvals, the grants and the servers made."""

    def __init__(self, seed: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self.seed, self.state_file = seed, tmp_path / "state.json"
        self.approvals: list[str] = []
        self.grants: list[tuple[str, str]] = []
        self.created: list[str] = []
        self.approves: list[bool | Exception] = []  # what each approval does, in turn; True when it runs out
        self.grant_error: Exception | None = None
        monkeypatch.setattr(seed, "sign_in", lambda: "tok")
        monkeypatch.setattr(seed, "set_flags", lambda *_a, **_k: None)
        monkeypatch.setattr(seed, "harness_reason", lambda _t: "enabled")
        monkeypatch.setattr(seed, "call", lambda *_a, **_k: (None, {}))
        monkeypatch.setattr(seed, "create_mcp_instance", self._create)
        monkeypatch.setattr(seed, "approve_mcp_tools", self._approve)
        monkeypatch.setattr(seed, "grant_mcp", self._grant)
        monkeypatch.setattr(seed, "create_tool_agent", lambda *_a, **_k: "agent-1")
        monkeypatch.setattr(seed.engines, "prepare_org", lambda *_a, **_k: None)

    def _create(self, _token: str) -> str:
        self.created.append(f"i{len(self.created) + 1}")
        return self.created[-1]

    def _approve(self, _token: str, instance_id: str) -> bool:
        self.approvals.append(instance_id)
        outcome = self.approves.pop(0) if self.approves else True
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def _grant(self, _token: str, key: str, instance_id: str) -> None:
        if self.grant_error:
            raise self.grant_error
        self.grants.append((key, instance_id))

    def state(self) -> dict[str, Any]:
        return json.loads(self.state_file.read_text(encoding="utf-8"))

    def write(self, state: dict[str, Any]) -> None:
        self.state_file.write_text(json.dumps(state), encoding="utf-8")


def test_seed_durable_retries_a_failed_approval_on_the_next_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """The instance id is saved when the server is made, but the approval is marked done only once it went through,
    so a run that failed in it does not leave the next one skipping it."""
    seed = _load_seed(monkeypatch, tmp_path)
    run = _Durable(seed, monkeypatch, tmp_path)
    run.approves = [seed.SeedError("GET /x/manifest -> 500: boom", 500)]
    with pytest.raises(seed.SeedError):
        seed.seed_durable()
    seed.seed_durable()
    assert run.approvals == ["i1", "i1"]
    assert run.created == ["i1"], "the server is made once; only the approval is retried"
    assert run.state()["mcpApproved"] is True
    seed.seed_durable()
    assert run.approvals == ["i1", "i1"], "an approved server is not approved again"


def test_seed_durable_approves_a_later_run_once_the_build_has_the_capability(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """A run that met a build without approval did not approve, so it must not record that it did."""
    seed = _load_seed(monkeypatch, tmp_path)
    run = _Durable(seed, monkeypatch, tmp_path)
    run.approves = [False]
    seed.seed_durable()
    assert "mcpApproved" not in run.state()
    seed.seed_durable()
    assert run.approvals == ["i1", "i1"]
    assert run.state()["mcpApproved"] is True


def test_seed_durable_leaves_the_grants_of_an_existing_state_alone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """``grant_mcp`` replaces an agent's MCP attachments. A state from before the approval marker has its server and
    agents already: only the approval is retried, the attachments an operator added are not overwritten."""
    seed = _load_seed(monkeypatch, tmp_path)
    run = _Durable(seed, monkeypatch, tmp_path)
    run.write({"mcpInstanceId": "i0", "engineAgentKey": "e1", "toolAgentKey": "t1"})
    seed.seed_durable()
    assert run.approvals == ["i0"]
    assert run.grants == []


def test_seed_durable_retries_the_grants_of_a_remade_server_until_they_all_succeed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    seed = _load_seed(monkeypatch, tmp_path)
    run = _Durable(seed, monkeypatch, tmp_path)
    run.write({"engineAgentKey": "e1", "toolAgentKey": "t1"})  # the agents outlived the server (E2E_SEED_HEAL)
    run.grant_error = seed.SeedError("PUT /agents -> 500: boom", 500)
    with pytest.raises(seed.SeedError):
        seed.seed_durable()
    assert run.state()["mcpGrantsPending"] is True
    run.grant_error = None
    seed.seed_durable()
    assert run.grants == [("e1", "i1"), ("t1", "i1")]
    assert "mcpGrantsPending" not in run.state()
    assert run.approvals == ["i1"], "approved once it went through, not again for the retried grants"
    seed.seed_durable()
    assert len(run.grants) == 2, "granted servers are not granted again"


def test_seed_heal_approves_the_remade_server_again(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The config store lost the server (E2E_SEED_HEAL=1): the seed makes a new one, whose tools nobody approved, so
    the marker of the old server's approval must not stand, and its agents take the new server."""
    seed = _load_seed(monkeypatch, tmp_path)
    run = _Durable(seed, monkeypatch, tmp_path)
    run.write({"mcpInstanceId": "gone", "mcpApproved": True, "engineAgentKey": "e1", "toolAgentKey": "t1"})

    def call(_method: str, path: str, *_a: Any, **_k: Any) -> tuple[Any, dict[str, str]]:  # noqa: ANN401
        if path == "/api/v1/mcp-servers/instances/gone":
            raise seed.SeedError(f"GET {path} -> 404: gone", 404)
        return None, {}

    monkeypatch.setattr(seed, "call", call)
    monkeypatch.setenv("E2E_SEED_HEAL", "1")
    seed.seed_durable()
    assert run.created == ["i1"]
    assert run.approvals == ["i1"], "the new server is approved afresh, on a build that has the capability"
    assert run.grants == [("e1", "i1"), ("t1", "i1")]
    assert run.state()["mcpInstanceId"] == "i1"
