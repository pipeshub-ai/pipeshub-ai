"""SEC-EG-13 and SEC-ISO-09 in PipesHub's egress proxy role: the upstream egress settings reach the proxy, and the names of
PipesHub's own services (gateways, Node, broker, KV stores) and both sandbox pools are refused whatever is listed."""

from __future__ import annotations

import ipaddress
import time
from typing import Any

import pytest

from app.egress_proxy_main import create_service, refresh_upstreams
from app.harness.sandbox.egress_config import (
    gateway_upstreams,
    internal_hosts,
    pipeshub_internal_networks,
)
from app.harness.sandbox.egress_resolver import PublicHostResolver
from harness_core.ids import RandomIds
from harness_core.sandbox.egress import StaticResolver
from harness_core.sandbox.egress.errors import HostUnresolvable
from harness_core.sandbox.egress.upstream_proxy import UpstreamEgressInvalid
from harness_core.testing.clock import ManualClock
from tests.unit.harness.store_outage import outage_configuration_service


class FakeConfig:
    def __init__(self, documents: dict[str, Any]) -> None:
        self.documents = documents

    async def get_config(self, key: str, *_: Any, **__: Any) -> Any:  # noqa: ANN401
        return self.documents.get(key)


def _config(model: str = "http://pipeshub-ai:8096/model") -> FakeConfig:
    return FakeConfig(
        {
            "/services/agentHarness/workerCredential": {
                "current": "cred-now",
                "previous": "cred-before",
                "previousValidUntil": time.time() * 1000 + 60_000,
            },
            "/services/endpoints": {
                "modelGateway": {"endpoint": model},
                "toolGateway": {"endpoint": "http://pipeshub-ai:8098/harness/tool-gateway"},
                "sandboxBroker": {"endpoint": "http://sandbox-broker:8095"},
                "egressProxy": {"controlEndpoint": "http://egress-proxy-control:8098"},
            },
        }
    )


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("EGRESS_UPSTREAM_PROXY", "EGRESS_UPSTREAM_PROXY_AUTH", "EGRESS_UPSTREAM_NO_PROXY", "EGRESS_PRIVATE_ALLOW"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AGENT_HARNESS_STATE_URL", "http://harness-state:3002")
    monkeypatch.setenv("REDIS_HOST", "redis")
    monkeypatch.setenv("ETCD_URL", "http://etcd:2379")


async def test_sec_iso_09_the_services_the_proxy_knows_by_name_are_internal() -> None:
    names = await internal_hosts(_config(), {"model-gateway": "http://pipeshub-ai:8096/model"})  # type: ignore[arg-type]
    assert names == (
        "http://pipeshub-ai:8096/model",
        "http://harness-state:3002",
        "http://sandbox-broker:8095",
        "http://egress-proxy-control:8098",
        "redis",
        "http://etcd:2379",
    )


async def test_sec_iso_09_their_addresses_and_both_sandbox_pools_are_refused_networks() -> None:
    resolver = StaticResolver(
        {"pipeshub-ai": ["10.20.0.7"], "harness-state": ["10.20.0.7"], "sandbox-broker": ["10.20.0.8"],
         "redis": ["10.21.0.2"], "etcd": ["10.21.0.3"]}
    )
    nets = await pipeshub_internal_networks(_config(), {"model-gateway": "http://pipeshub-ai:8096/model"}, resolver)  # type: ignore[arg-type]
    for expected in ("10.20.0.7/32", "10.20.0.8/32", "10.21.0.2/32", "10.21.0.3/32", "10.213.0.0/16", "10.212.0.0/16"):
        assert ipaddress.ip_network(expected) in nets, expected


async def test_sec_eg_13_the_role_reads_the_upstream_egress_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EGRESS_UPSTREAM_PROXY", "http://corp-proxy:3128")
    monkeypatch.setenv("EGRESS_UPSTREAM_PROXY_AUTH", "svc:secret-value-1")
    monkeypatch.setenv("EGRESS_PRIVATE_ALLOW", "git.corp:443")
    server = await create_service(_config(), clock=ManualClock(), ids=RandomIds())  # type: ignore[arg-type]
    upstream_egress = server.proxy.upstream_egress
    assert upstream_egress.upstream is not None and upstream_egress.upstream.url == "http://corp-proxy:3128"
    assert [str(e) for e in upstream_egress.private_allow] == ["git.corp:443"]
    assert "secret-value-1" not in repr(upstream_egress)


async def test_sec_eg_13_the_role_refuses_to_start_on_a_malformed_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EGRESS_UPSTREAM_PROXY", "http://svc:secret-value-1@corp-proxy:3128")
    with pytest.raises(UpstreamEgressInvalid) as caught:
        _ = await create_service(_config(), clock=ManualClock(), ids=RandomIds())  # type: ignore[arg-type]
    assert "secret-value-1" not in str(caught.value)


async def test_sec_iso_09_a_refresh_re_reads_the_internal_addresses(monkeypatch: pytest.MonkeyPatch) -> None:
    server = await create_service(_config(), clock=ManualClock(), ids=RandomIds())  # type: ignore[arg-type]
    moved = (ipaddress.ip_network("10.99.0.1/32"),)

    async def internals(*_: object) -> tuple[ipaddress.IPv4Network, ...]:
        return moved  # type: ignore[return-value]

    monkeypatch.setattr("app.egress_proxy_main.pipeshub_internal_networks", internals)
    _ = await refresh_upstreams(server, _config())  # type: ignore[arg-type]
    assert moved[0] in server.proxy.refused_networks


class TimesOutOnRead:
    """A store that answers every read but the ``nth``, which times out as a slow store's does."""

    def __init__(self, documents: dict[str, Any], nth: int) -> None:
        self.documents = documents
        self.nth = nth
        self.reads = 0

    async def get_key(self, key: str, **_: Any) -> Any:  # noqa: ANN401
        self.reads += 1
        if self.reads == self.nth:
            raise ConnectionError("the configuration store did not answer in time")
        return self.documents.get(key)


# A refresh reads the two gateways first, then the broker (3) and the proxy's control plane (4).
@pytest.mark.parametrize("nth", [3, 4], ids=["sandbox-broker", "egress-proxy-control"])
async def test_sec_iso_09_a_store_timeout_during_a_refresh_keeps_the_refused_addresses(
    monkeypatch: pytest.MonkeyPatch, nth: int
) -> None:
    resolver = StaticResolver({"sandbox-broker": ["10.20.0.8"], "egress-proxy-control": ["10.20.0.9"]})
    monkeypatch.setattr("app.egress_proxy_main.SystemResolver", lambda: resolver)
    configured = _config()
    server = await create_service(configured, clock=ManualClock(), ids=RandomIds())  # type: ignore[arg-type]
    before = server.proxy.refused_networks
    for expected in ("10.20.0.8/32", "10.20.0.9/32"):
        assert ipaddress.ip_network(expected) in before, expected

    # The real service: it answers a failed read as "not configured" unless the caller asks it to raise.
    slow = outage_configuration_service()
    store = TimesOutOnRead(configured.documents, nth)
    slow.store = store  # type: ignore[assignment]
    assert await refresh_upstreams(server, slow) is False
    assert store.reads >= nth
    assert server.proxy.refused_networks == before


async def test_sec_iso_09_a_moved_gateway_waits_until_its_address_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    resolver = StaticResolver({"old-gateway": ["10.20.0.7"], "new-gateway": ["10.20.0.10"]})
    monkeypatch.setattr("app.egress_proxy_main.SystemResolver", lambda: resolver)
    server = await create_service(_config("http://old-gateway:8096"), clock=ManualClock(), ids=RandomIds())  # type: ignore[arg-type]
    moved = ipaddress.ip_network("10.20.0.10/32")

    slow = outage_configuration_service()
    slow.store = TimesOutOnRead(_config("http://new-gateway:8096").documents, nth=3)  # type: ignore[assignment]
    assert await refresh_upstreams(server, slow) is False
    before = await gateway_upstreams(_config("http://old-gateway:8096"))  # type: ignore[arg-type]
    assert server.proxy.replace_upstreams(before) is False, "the gateway table changed"
    assert moved not in server.proxy.refused_networks

    # The next good refresh takes both.
    assert await refresh_upstreams(server, slow) is True
    after = await gateway_upstreams(_config("http://new-gateway:8096"))  # type: ignore[arg-type]
    assert server.proxy.replace_upstreams(after) is False, "the gateway table did not follow"
    assert moved in server.proxy.refused_networks


@pytest.mark.parametrize("nth", [1, 2], ids=["sandbox-broker", "egress-proxy-control"])
async def test_sec_iso_09_a_first_read_that_times_out_is_not_an_empty_answer(nth: int) -> None:
    slow = outage_configuration_service()
    slow.store = TimesOutOnRead(_config().documents, nth)  # type: ignore[assignment]
    with pytest.raises(ConnectionError):
        _ = await internal_hosts(slow, {})


async def test_sec_iso_09_a_service_that_is_not_configured_is_simply_absent() -> None:
    answering = outage_configuration_service()
    answering.store = TimesOutOnRead({"/services/endpoints": {}}, nth=0)  # type: ignore[assignment]
    assert await internal_hosts(answering, {}) == ("http://harness-state:3002", "redis", "http://etcd:2379")


async def test_sec_eg_13_the_private_resolver_answers_private_addresses_but_never_loopback_or_metadata() -> None:
    private = PublicHostResolver(allow_private=True)
    assert await private.resolve("10.1.2.3") == ("10.1.2.3",)
    assert await private.resolve("100.64.0.9") == ("100.64.0.9",)
    for refused in ("127.0.0.1", "169.254.169.254", "100.100.100.200", "localhost"):
        with pytest.raises(HostUnresolvable):  # AddressRefused is one
            _ = await private.resolve(refused)
    with pytest.raises(HostUnresolvable):
        _ = await PublicHostResolver().resolve("10.1.2.3")
