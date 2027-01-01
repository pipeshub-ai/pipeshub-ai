"""Every guard that refuses an address announces it once, by kind, and never says which address."""

import ipaddress
import socket
from unittest.mock import patch

import pytest

from app.agents.mcp.url_guard import MCPUrlBlockedError, assert_mcp_url_allowed
from app.connectors.sources.web import address_guard
from app.sources.client.smb.smb import NetworkShareAuthError, dial_address
from app.utils import url_fetcher
from app.utils.aimodels import require_allowed_endpoint, require_public_endpoint
from app.utils.model_egress import address_refusal
from app.utils.oauth_config import _refuse_unreachable_destination
from tests.support.platform_event_capture import captured_events, facts

EVENT = "outbound_address.refused"
REFUSALS = (ValueError, MCPUrlBlockedError, NetworkShareAuthError, address_guard.UnsafeAddressError)


def _resolves_to(address: str) -> object:
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    return patch("socket.getaddrinfo", return_value=[(family, socket.SOCK_STREAM, 6, "", (address, 0))])


@pytest.mark.parametrize(
    ("target", "kind"),
    [
        ("169.254.169.254", "metadata"),
        ("2852039166", "metadata"),
        ("[::ffff:169.254.169.254]", "metadata"),
        ("[64:ff9b::a9fe:a9fe]", "metadata"),
        ("[2002:a9fe:a9fe::1]", "metadata"),
        ("[2001:0:a9fe:a9fe::1]", "metadata"),
        ("[2002:7f00:1::1]", "loopback"),
        ("[fd00:ec2::254]", "metadata"),
        ("100.100.100.200", "metadata"),
        ("metadata.google.internal", "metadata"),
        ("127.0.0.1", "loopback"),
        ("0.0.0.0", "loopback"),
        ("[::1]", "loopback"),
        ("localhost", "loopback"),
        ("10.0.0.8", "private"),
        ("printer.local", "private"),
        ("[fd12:3456::1%25eth0]", "private"),
        ("[fd00:ec2::254%25eth0]", "metadata"),
        ("[fe80::1%25eth0]", "metadata"),
        ("[::1%25lo]", "loopback"),
    ],
)
def test_the_kind_of_a_refused_url(target: str, kind: str) -> None:
    with captured_events(EVENT) as events, pytest.raises(url_fetcher.FetchError):
        url_fetcher.check_http_url_without_resolving(f"http://{target}/latest")
    assert events == [(EVENT, {"kind": kind})]


def test_a_name_that_resolves_to_metadata() -> None:
    with _resolves_to("169.254.169.254"), captured_events(EVENT) as events, pytest.raises(url_fetcher.FetchError):
        url_fetcher.resolve_public_http_target("http://rebind.example.com/")
    assert facts(events, EVENT) == [{"kind": "metadata"}]


def test_an_allowed_or_unknown_host_announces_nothing() -> None:
    with captured_events(EVENT) as events:
        with _resolves_to("93.184.216.34"):
            url_fetcher.resolve_public_http_target("http://example.com/")
        with patch("socket.getaddrinfo", side_effect=socket.gaierror), pytest.raises(url_fetcher.FetchError):
            url_fetcher.resolve_public_http_target("http://nowhere.example.com/")
        assert url_fetcher.is_never_allowed_address(ipaddress.ip_address("169.254.169.254"))
        assert address_refusal([ipaddress.ip_address("10.0.0.8")], allow_private=True) is None
    assert events == []


async def _database(host: str) -> None:
    await url_fetcher.vetted_addresses(host)


async def _model_saved(host: str) -> None:
    await require_public_endpoint(f"http://{host}/v1")


async def _model_used(host: str) -> None:
    require_allowed_endpoint(f"http://{host}/v1")


async def _mcp(host: str) -> None:
    await assert_mcp_url_allowed(f"http://{host}/mcp", allow_private=True)


async def _smb(host: str) -> None:
    dial_address(host)


async def _oauth(host: str) -> None:
    _refuse_unreachable_destination("tokenAccessUrl", host)


async def _web_page(host: str) -> None:
    await address_guard.resolve_target(f"http://{host}/")


async def _web_session(host: str) -> None:
    address_guard._check("rebind.example.com", host)


@pytest.mark.parametrize("asks", [_database, _model_saved, _model_used, _mcp, _smb, _oauth, _web_page, _web_session])
async def test_every_way_in_announces_a_metadata_address_once(asks) -> None:
    with captured_events(EVENT) as events, pytest.raises(REFUSALS):
        await asks("169.254.169.254")
    assert events == [(EVENT, {"kind": "metadata"})]


async def test_a_loopback_file_server_is_announced() -> None:
    with captured_events(EVENT) as events, pytest.raises(NetworkShareAuthError):
        dial_address("127.0.0.1")
    assert events == [(EVENT, {"kind": "loopback"})]
