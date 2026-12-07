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


def _mcp_hub_seed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, manifest_get: Any) -> tuple[ModuleType, list[tuple[str, str, Any]]]:  # noqa: ANN401
    """The seed with ``call`` stubbed: the hub is on, the manifest GET runs ``manifest_get``, and every call is kept."""
    seed = _load_seed(monkeypatch, tmp_path)
    calls: list[tuple[str, str, Any]] = []

    def fake_call(method: str, path: str, body: Any = None, token: str | None = None, **_: Any) -> tuple[Any, dict[str, str]]:  # noqa: ANN401
        calls.append((method, path, body))
        if path.startswith("/api/v1/mcp-servers/my-mcp-servers"):
            return {"mcpHub": True}, {}
        if method == "GET" and path.endswith("/manifest"):
            return manifest_get(), {}
        return None, {}

    monkeypatch.setattr(seed, "call", fake_call)
    return seed, calls


def _puts(calls: list[tuple[str, str, Any]]) -> list[tuple[str, str, Any]]:
    return [c for c in calls if c[0] == "PUT"]


def test_seed_approve_mcp_tools_still_returns_on_the_web_apps_html_from_an_older_server(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    def html() -> Any:  # noqa: ANN401
        return json.loads("<!doctype html><html></html>")

    seed, calls = _mcp_hub_seed(monkeypatch, tmp_path, html)
    seed.approve_mcp_tools("tok", "i1")
    assert _puts(calls) == []


def test_seed_approve_mcp_tools_approves_what_a_manifest_lists(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    manifest = {"tools": [{"name": "create_ticket", "digest": "d1", "description": "dropped"}]}
    seed, calls = _mcp_hub_seed(monkeypatch, tmp_path, lambda: manifest)
    seed.approve_mcp_tools("tok", "i1")
    assert _puts(calls) == [("PUT", "/api/v1/mcp-servers/instances/i1/manifest",
                             {"tools": [{"name": "create_ticket", "digest": "d1"}]})]


def _http_stub(monkeypatch: pytest.MonkeyPatch, seed: ModuleType, manifest_status: int, manifest_body: dict[str, Any]) -> list[str]:
    """Stubs the wire, not ``call``: the hub is on and the manifest GET answers ``manifest_status``."""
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
            return Answer(json.dumps({"mcpHub": True}).encode())
        if request.get_method() == "GET" and request.selector.endswith("/manifest"):
            raw = json.dumps(manifest_body).encode()
            if manifest_status >= 400:
                raise urllib.error.HTTPError(request.full_url, manifest_status, "x", {}, io.BytesIO(raw))  # type: ignore[arg-type]
            return Answer(raw)
        return Answer(b"")

    monkeypatch.setattr(seed.urllib.request, "urlopen", urlopen)
    return sent


def test_seed_over_the_wire_a_json_404_on_the_manifest_route_is_no_manifest(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    seed = _load_seed(monkeypatch, tmp_path)
    sent = _http_stub(monkeypatch, seed, 404, {"error": {"code": "NOT_FOUND", "message": "Cannot GET /x"}})
    seed.approve_mcp_tools("tok", "i1")
    assert not [s for s in sent if s.startswith("PUT")]


def test_seed_over_the_wire_a_500_on_the_manifest_route_still_fails_the_seed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    seed = _load_seed(monkeypatch, tmp_path)
    sent = _http_stub(monkeypatch, seed, 500, {"error": {"code": "INTERNAL", "message": "boom"}})
    with pytest.raises(seed.SeedError, match="500"):
        seed.approve_mcp_tools("tok", "i1")
    assert not [s for s in sent if s.startswith("PUT")]


def test_seed_over_the_wire_a_200_manifest_is_approved(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    seed = _load_seed(monkeypatch, tmp_path)
    sent = _http_stub(monkeypatch, seed, 200, {"tools": [{"name": "create_ticket", "digest": "d1"}]})
    seed.approve_mcp_tools("tok", "i1")
    assert [s for s in sent if s.startswith("PUT")] == ["PUT /api/v1/mcp-servers/instances/i1/manifest"]
