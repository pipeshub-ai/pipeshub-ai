"""Endpoint guard errors reach logs and API responses, so they must not carry the endpoint's credentials."""

from __future__ import annotations

import ipaddress
import socket
import traceback
from unittest.mock import patch

import pytest

from app.utils.aimodels import require_allowed_endpoint, require_public_endpoint
from app.utils.url_fetcher import PRIVATE_ADDRESS_SWITCH_ENV


@pytest.fixture(autouse=True)
def _no_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)


SECRETS = ("tok3n", "hunter2", "sk-secret-token", "user:pw")


def _carriers(host: str) -> list[str]:
    return [
        f"https://user:hunter2@{host}/v1",
        f"https://{host}/v1?api_key=sk-secret-token",
        f"https://user:hunter2@{host}/v1?api_key=sk-secret-token#sk-secret-token",
        f"user:hunter2@{host}",
        f"{host}/v1?api_key=sk-secret-token",
    ]


def _assert_clean(exc: BaseException) -> None:
    chain = []
    e: BaseException | None = exc
    while e is not None:
        chain.append(repr(e) + str(e))
        e = e.__cause__ or e.__context__
    text = "\n".join(chain)
    assert not exc.__traceback__ or "hunter2" not in "".join(traceback.format_exception(exc))
    for secret in SECRETS:
        assert secret not in text, f"{secret!r} in {text!r}"


@pytest.mark.parametrize("endpoint", _carriers("169.254.169.254"))
def test_metadata_address_error_is_clean(endpoint: str) -> None:
    with pytest.raises(ValueError, match="never allowed") as ei:
        require_allowed_endpoint(endpoint)
    _assert_clean(ei.value)


@pytest.mark.parametrize("endpoint", [*_carriers("10.0.0.5")[:3], "https://user:hunter2#x@10.0.0.5/v1", "https://user:hunter2?x@10.0.0.5/v1", "https://tok3n?@[fd00::5]/", "https://tok3n#@10.0.0.5/"])
def test_private_address_error_is_clean(endpoint: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(PRIVATE_ADDRESS_SWITCH_ENV, "1")
    with pytest.raises(ValueError, match="private or internal") as ei:
        require_allowed_endpoint(endpoint)
    _assert_clean(ei.value)


@pytest.mark.parametrize("endpoint", ["ftp://user:hunter2@host/x?api_key=sk-secret-token", "http://[::1:bad@host/?api_key=sk-secret-token",
     "ftp://tok3n?@[fd00::5]/v1",
     "ftp://tok3n:hunter2:8080/v1?api_key=sk-secret-token",
     "ftp://tok3n:hunter2:443@host.example/v1",
     "ftp://tok3n#@host.example/v1",
     "ftp://tok3n/@host.example/v1",
     "ftp://tok3n:x?@host.example:80/v1",
     "ftp://user:hunter2/secret@169.254.169.254/v1?api_key=sk-secret-token",
     "ftp://user:hunter2#x@host.example/v1",
     "ftp://user:hunter2?x@host.example/v1",
     "ftp://user:hunter2@x@host.example/v1",
     "ftp://user:hunter2%40x@host.example/v1",
     "ftp://user:hunter2%2Fx@host.example/v1",
     "https://user:hunter2@exa\uff0fmple.com/v1?api_key=sk-secret-token"])
def test_non_http_error_is_clean(endpoint: str) -> None:
    with pytest.raises(ValueError, match="http\\(s\\)") as ei:
        require_allowed_endpoint(endpoint)
    _assert_clean(ei.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", _carriers("nope.example.invalid")[:3])
@pytest.mark.parametrize("errno", [socket.EAI_NONAME, socket.EAI_AGAIN])
async def test_unresolved_error_is_clean(endpoint: str, errno: int) -> None:
    err = socket.gaierror(errno, "lookup failed")
    with patch("app.utils.aimodels._resolved_addresses", side_effect=err), pytest.raises(ValueError) as ei:
        await require_public_endpoint(endpoint)
    _assert_clean(ei.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", _carriers("rebind.example.com")[:3])
async def test_resolves_to_error_is_clean(endpoint: str) -> None:
    answer = [ipaddress.ip_address("169.254.169.254")]
    with patch("app.utils.aimodels._resolved_addresses", return_value=answer), pytest.raises(ValueError, match="resolves to") as ei:
        await require_public_endpoint(endpoint)
    _assert_clean(ei.value)
