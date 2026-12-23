"""Restoring a removed PipesHub user, with the API stubbed.

A removed user comes back only through the invite route, which refuses until mail
settings are saved. A stack starts without them, so the helper has to tell that
refusal from every other one, save the settings and invite again.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from helper.clients.users_client import UsersClient
from helper.pipeshub_users import (
    _restore_soft_deleted_pipeshub_user,
    ensure_pipeshub_user_exists,
)

pytestmark = pytest.mark.unit

EMAIL = "second.user@example.com"
NOT_SET_UP = (400, {"error": {"code": "HTTP_BAD_REQUEST", "message": "Email is not set up.", "reasonCode": "smtp_not_configured"}})
OLDER_SERVER = (404, {"error": {"code": "HTTP_NOT_FOUND", "message": "Smtp not configured"}})
TURNED_OFF = (400, {"error": {"code": "HTTP_BAD_REQUEST", "message": "Email is turned off.", "reasonCode": "email_turned_off"}})
BAD_ADDRESS = (400, {"error": {"code": "HTTP_BAD_REQUEST", "message": "Invalid emails."}})


class _Response:
    def __init__(self, status_code: int, body: object) -> None:
        self.status_code, self._body = status_code, body
        self.text = json.dumps(body)

    def json(self) -> object:
        return self._body


class _Server:
    """The users and mail-settings routes for one removed user, on a stack with no mail settings."""

    def __init__(self, refusal: tuple[int, Any]) -> None:
        self.refusal = refusal
        self.calls: list[tuple[str, str]] = []
        self.smtp: dict[str, Any] | None = None
        self.users: list[dict[str, Any]] = []

    def request(self, method: str, path: str, *, auth: bool = True, **kwargs: dict[str, Any]) -> _Response:
        self.calls.append((method, path))
        if path == "/api/v1/configurationManager/smtpConfig":
            self.smtp = kwargs["json"]
            return _Response(200, {"message": "saved"})
        if path == "/api/v1/users/bulk/invite":
            if self.smtp is None:
                return _Response(*self.refusal)
            self.users = [{"_id": "u1", "email": address, "hasLoggedIn": False} for address in kwargs["json"]["emails"]]
            return _Response(200, {"message": "invited"})
        if (method, path) == ("POST", "/api/v1/users/"):
            return _Response(409, {"error": {"message": "already exists"}})
        if (method, path) == ("PUT", "/api/v1/users/u1"):
            self.users[0].update(kwargs["json"])
            return _Response(200, self.users[0])
        assert (method, path) == ("GET", "/api/v1/users/"), f"unexpected call {method} {path}"
        return _Response(200, {"users": self.users})

    @property
    def invites(self) -> int:
        return self.calls.count(("POST", "/api/v1/users/bulk/invite"))


@pytest.fixture(autouse=True)
def _mail_server(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SMTP_HOST", "mailpit")
    monkeypatch.setenv("SMTP_PORT", "1025")
    for name in ("SMTP_USERNAME", "SMTP_PASSWORD", "SMTP_FROM_EMAIL"):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize("refusal", [NOT_SET_UP, OLDER_SERVER], ids=["400-reason-code", "404"])
def test_mail_settings_are_saved_and_the_user_invited_again(refusal: tuple[int, Any]) -> None:
    server = _Server(refusal)

    _restore_soft_deleted_pipeshub_user(UsersClient(server), EMAIL)

    assert [u["email"] for u in server.users] == [EMAIL]
    assert server.smtp is not None and (server.smtp["host"], server.smtp["port"]) == ("mailpit", 1025)
    assert server.invites == 2


@pytest.mark.parametrize("refusal", [TURNED_OFF, BAD_ADDRESS], ids=["turned-off", "bad-address"])
def test_another_refusal_is_reported_and_leaves_the_mail_settings_alone(refusal: tuple[int, Any]) -> None:
    server = _Server(refusal)

    with pytest.raises(RuntimeError, match=r"Failed to restore .*HTTP 400: .*" + refusal[1]["error"]["message"]):
        _restore_soft_deleted_pipeshub_user(UsersClient(server), EMAIL)

    assert server.smtp is None
    assert server.invites == 1


def test_without_a_mail_server_to_save_the_refusal_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SMTP_HOST")
    server = _Server(NOT_SET_UP)

    with pytest.raises(RuntimeError, match="smtp_not_configured"):
        _restore_soft_deleted_pipeshub_user(UsersClient(server), EMAIL)

    assert server.smtp is None


def test_a_removed_user_a_suite_needs_comes_back_logged_in() -> None:
    server = _Server(NOT_SET_UP)

    assert ensure_pipeshub_user_exists(UsersClient(server), EMAIL) == ("u1", False)

    assert server.users == [{"_id": "u1", "email": EMAIL, "hasLoggedIn": True}]
