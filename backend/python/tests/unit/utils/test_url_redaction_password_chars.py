"""``redact_url`` drops a password whatever characters it holds: ``urlparse`` ends the authority at the
first ``/``, ``?`` or ``#`` and reads the last ``@`` as the end of the user info, so each is a way to leave
part of it in the kept netloc or path."""

from __future__ import annotations

import pytest

from app.utils.url_redaction import redact_url

PASSWORDS = ["hunter2", "hunter2:x", "hunter2@x", "hunter2/x", "hunter2#x", "hunter2?x",
             "hunter2%40x", "hunter2%2Fx", "hunter2%23x", "hunter2%3Fx", "hunter2%253Ax", "hunter2 x"]
TAILS = ["host.example/v1", "host.example/v1?api_key=sk-secret-token", "169.254.169.254:8080/v1#frag"]


@pytest.mark.parametrize("scheme", ["https", "http", "ftp"])
@pytest.mark.parametrize("tail", TAILS)
@pytest.mark.parametrize("password", PASSWORDS)
def test_no_part_of_the_password_is_kept(scheme: str, tail: str, password: str) -> None:
    shown = redact_url(f"{scheme}://user:{password}@{tail}")
    assert "hunter2" not in shown
    assert "sk-secret-token" not in shown
    assert "frag" not in shown


def test_an_ordinary_url_keeps_its_host_and_path() -> None:
    assert redact_url("https://user:pw@host.example:8443/v1?api_key=k") == "https://host.example:8443/v1"
