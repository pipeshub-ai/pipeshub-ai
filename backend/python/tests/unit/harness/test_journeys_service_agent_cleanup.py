"""The journeys' service agent cleans up the service account it made, even when deleting the agent fails
(deployment/e2e/journeys.py ``service_agent``): a run must not leave its account in the test organization."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

E2E = Path(__file__).resolve().parents[5] / "deployment" / "e2e"
sys.path.insert(0, str(E2E))
import journeys  # noqa: E402

Json = dict[str, Any]


class _Api:
    def __init__(self, fail_agent_delete: bool, delete_status: int = 200) -> None:
        self.fail_agent_delete = fail_agent_delete
        self.delete_status = delete_status
        self.deletes: list[str] = []

    def ok(self, method: str, path: str, body: Json | None = None) -> Json:
        if method == "GET":
            return {"agent": {}}
        if path == journeys.SERVICE_ACCOUNTS:
            return {"id": "acct-1"}
        if path == "/api/v1/agents/create":
            return {"agent": {"_key": "agent-1"}}
        return {}

    def request(self, method: str, path: str, body: Json | None = None) -> SimpleNamespace:
        if method == "DELETE":
            self.deletes.append(path)
            if self.fail_agent_delete and path.startswith("/api/v1/agents/"):
                raise TimeoutError("agent delete timed out")
            return SimpleNamespace(status=self.delete_status)
        return SimpleNamespace(status=200)


def _stack(api: _Api) -> SimpleNamespace:
    return SimpleNamespace(api=api, seed={"agentLoop": "loop", "kbTeam": "kb-1"}, env={})


@pytest.fixture(autouse=True)
def _no_share(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(journeys, "share_collection", lambda *_a, **_k: None)


def test_the_service_account_is_deleted_after_the_agent() -> None:
    api = _Api(fail_agent_delete=False)
    with journeys.service_agent(_stack(api), [{"shape": "service"}]):
        pass
    assert api.deletes == ["/api/v1/agents/agent-1", f"{journeys.SERVICE_ACCOUNTS}/acct-1"]


def test_the_service_account_is_deleted_even_when_the_agent_delete_fails(capsys: pytest.CaptureFixture[str]) -> None:
    """A transport failure on the agent delete is reported, not raised: the run still writes its report, and the
    account delete is still made."""
    api = _Api(fail_agent_delete=True)
    with journeys.service_agent(_stack(api), [{"shape": "service"}]):
        pass
    assert api.deletes == ["/api/v1/agents/agent-1", f"{journeys.SERVICE_ACCOUNTS}/acct-1"]
    assert journeys.SERVICE_AGENT == {}
    assert "cleanup left the service agent behind: DELETE /api/v1/agents/agent-1 -> TimeoutError" in capsys.readouterr().err


def test_a_refused_connection_on_cleanup_is_reported(monkeypatch: pytest.MonkeyPatch,
                                                     capsys: pytest.CaptureFixture[str]) -> None:
    import urllib.error

    api = _Api(fail_agent_delete=False)

    def refused(method: str, path: str, body: Json | None = None) -> SimpleNamespace:
        api.deletes.append(path)
        raise urllib.error.URLError("connection refused")

    with journeys.service_agent(_stack(api), [{"shape": "service"}]):
        monkeypatch.setattr(api, "request", refused)
    assert api.deletes == ["/api/v1/agents/agent-1", f"{journeys.SERVICE_ACCOUNTS}/acct-1"]
    assert "-> URLError" in capsys.readouterr().err


@pytest.mark.parametrize("status", [500, 403])
def test_a_refused_delete_is_reported_and_the_account_is_still_tried(
    status: int, capsys: pytest.CaptureFixture[str]
) -> None:
    api = _Api(fail_agent_delete=False, delete_status=status)
    with journeys.service_agent(_stack(api), [{"shape": "service"}]):
        pass
    assert api.deletes == ["/api/v1/agents/agent-1", f"{journeys.SERVICE_ACCOUNTS}/acct-1"]
    err = capsys.readouterr().err
    assert f"cleanup left the service agent behind: DELETE /api/v1/agents/agent-1 -> {status}" in err
    assert f"cleanup left the service account behind: DELETE {journeys.SERVICE_ACCOUNTS}/acct-1 -> {status}" in err


def test_an_already_deleted_account_is_cleaned(capsys: pytest.CaptureFixture[str]) -> None:
    api = _Api(fail_agent_delete=False, delete_status=404)
    with journeys.service_agent(_stack(api), [{"shape": "service"}]):
        pass
    assert capsys.readouterr().err == ""
