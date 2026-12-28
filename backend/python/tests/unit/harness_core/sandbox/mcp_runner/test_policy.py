"""The runner's pure decisions, table-driven (P5.10: MR-5, MR-9, MS-3, MW-7 helpers)."""

from __future__ import annotations

import pytest

from harness_core.sandbox.egress import (
    EgressBinding,
    EgressProxy,
    EgressRefusalReason,
    EgressRefused,
    InMemoryEgressBindings,
    ProxyRequest,
    StaticResolver,
)
from harness_core.sandbox.egress.sealed import CredentialSealer, SealedTokenSource
from harness_core.sandbox.mcp_runner import (
    MCPRunnerSpec,
    RunnerEgressHost,
    RunnerEgressInvalid,
    RunnerKey,
    RunnerSecrets,
    RunnerSpecInvalid,
    RunnerUnpinned,
    fetching_launcher,
    parse_egress_host,
    runner_egress_policy,
)
from harness_core.sandbox.mcp_runner.policy import (
    check_spec,
    secret_routes,
    secrets_fingerprint,
)
from harness_core.sandbox.types import EgressDefault, EgressPolicy
from harness_core.testing.clock import ManualClock
from harness_core.testing.ids import SeededIds

PLACEHOLDER = "pxh-ph-runner-0123456789abcdef"


def spec(**changes: object) -> MCPRunnerSpec:
    fields: dict[str, object] = {"server_id": "s", "image": "img", "command": "server", "env_names": frozenset({"TOKEN"})}
    return MCPRunnerSpec(**{**fields, **changes})  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("command", "args", "expected"),
    [
        ("npx", ["-y", "pkg@1.0.0"], "npx"),
        ("/usr/local/bin/npx", ["pkg"], "npx"),
        ("uvx", ["pkg"], "uvx"),
        ("bunx", ["pkg"], "bunx"),
        ("pnpx", ["pkg"], "pnpx"),
        ("npm", ["exec", "pkg"], "npm exec"),
        ("npm", ["x", "pkg"], "npm x"),
        ("pnpm", ["dlx", "pkg"], "pnpm dlx"),
        ("yarn", ["dlx", "pkg"], "yarn dlx"),
        ("pipx", ["run", "pkg"], "pipx run"),
        ("uv", ["tool", "run", "pkg"], "uv tool run"),
        ("bun", ["x", "pkg"], "bun x"),
        ("deno", ["run", "npm:pkg"], "deno remote"),
        ("deno", ["run", "https://example.com/x.ts"], "deno remote"),
        ("node", ["/app/server.js"], None),
        ("python3", ["-m", "server"], None),
        ("npm", ["start"], None),
        ("uv", ["run", "server.py"], None),
        ("deno", ["run", "/app/main.ts"], None),
        ("/opt/server/bin/mcp-server", [], None),
    ],
)
def test_fetching_launchers(command: str, args: list[str], expected: str | None) -> None:
    assert fetching_launcher(command, args) == expected


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({"command": "npx", "args": ("-y", "pkg")}, RunnerUnpinned),
        ({"command": ""}, RunnerSpecInvalid),
        ({"image": " "}, RunnerSpecInvalid),
        ({"args": ("a\x00b",)}, RunnerSpecInvalid),
        ({"env_names": frozenset({"BAD-NAME"})}, RunnerSpecInvalid),
        ({"env_names": frozenset({"LD_PRELOAD"})}, RunnerSpecInvalid),
        ({"env_names": frozenset({"HTTP_PROXY"})}, RunnerSpecInvalid),
        ({"env_names": frozenset({"PATH"})}, RunnerSpecInvalid),
    ],
)
def test_check_spec_refusals(changes: dict[str, object], error: type[Exception]) -> None:
    with pytest.raises(error):
        check_spec(spec(**changes))


def test_check_spec_accepts_a_pinned_server() -> None:
    check_spec(spec(command="node", args=("/app/server.js",)))


@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        ("api.example.com", RunnerEgressHost("api.example.com", (443,), https=True)),
        ("api.example.com:8080", RunnerEgressHost("api.example.com", (8080,), https=True)),
        (" api.example.com ", RunnerEgressHost("api.example.com", (443,), https=True)),
        ("https://api.example.com", RunnerEgressHost("api.example.com", (443,), https=True)),
        ("https://api.example.com:8443", RunnerEgressHost("api.example.com", (8443,), https=True)),
        ("http://api.example.com", RunnerEgressHost("api.example.com", (80,), https=False)),
        ("HTTP://api.example.com:8080", RunnerEgressHost("api.example.com", (8080,), https=False)),
    ],
)
def test_parse_egress_host(entry: str, expected: RunnerEgressHost) -> None:
    assert parse_egress_host(entry) == expected


@pytest.mark.parametrize("entry", ["api.example.com:0", "api.example.com:99999", "api.example.com:http"])
def test_parse_egress_host_refuses_a_bad_port(entry: str) -> None:
    with pytest.raises(RunnerEgressInvalid):
        _ = parse_egress_host(entry)


@pytest.mark.parametrize("entry", ["ftp://api.example.com", "https://api.example.com/v1", "api.example.com/v1"])
def test_parse_egress_host_refuses_another_scheme_and_a_path(entry: str) -> None:
    with pytest.raises(RunnerEgressInvalid):
        _ = parse_egress_host(entry)


def test_plain_http_on_443_is_refused_when_it_is_listed() -> None:
    with pytest.raises(RunnerEgressInvalid, match="443 is https only"):
        _ = parse_egress_host("http://api.example.com:443")


def test_a_host_listed_with_several_ports_gets_one_route_per_secret() -> None:
    listed = spec(egress=tuple(parse_egress_host(e) for e in ("api.example.test", "http://API.example.test", "b.example")))
    placeholders = iter((PLACEHOLDER, PLACEHOLDER + "2"))
    secrets = {"TOKEN": "secret-value-0123456789", "OTHER": "other-value-0123456789"}
    _, routes = secret_routes(listed, secrets, CredentialSealer(b"deployment-secret"), lambda: next(placeholders))
    assert [r.destination for r in routes] == ["api.example.test", "b.example"] * 2
    assert [d.ports for d in runner_egress_policy(listed, routes).destinations] == [(443,), (80,), (443,)]


async def _forwarded_url(entry: str, url: str) -> str:
    """Where the egress proxy sends a plain http request that carries the server's placeholder."""
    clock, sealer = ManualClock(), CredentialSealer(b"deployment-secret")
    listed = spec(egress=(parse_egress_host(entry),))
    _, routes = secret_routes(listed, {"TOKEN": "secret-value-0123456789"}, sealer, lambda: PLACEHOLDER)
    proxy = EgressProxy(
        bindings=InMemoryEgressBindings(),
        tokens=SealedTokenSource(sealer, clock),
        resolver=StaticResolver({"api.example.test": ["93.184.216.34"]}),
        upstreams={},
        clock=clock,
        ids=SeededIds(),
    )
    await proxy.bindings.register(EgressBinding("sbx", "127.0.0.2", "127.0.0.1", runner_egress_policy(listed, routes)))
    request = ProxyRequest("GET", url, (("X-Key", PLACEHOLDER),))
    return (await proxy.authorize(request, local="127.0.0.2", peer="127.0.0.1")).url


@pytest.mark.parametrize(
    ("entry", "url", "reason"),
    [
        ("api.example.test:8443", "http://api.example.test:8443/v1", EgressRefusalReason.SCHEME_NOT_ALLOWED),
        ("api.example.test:80", "http://api.example.test/v1", EgressRefusalReason.SCHEME_NOT_ALLOWED),
        ("api.example.test", "http://api.example.test:443/v1", EgressRefusalReason.SCHEME_NOT_ALLOWED),
        ("api.example.test", "http://api.example.test/v1", EgressRefusalReason.DESTINATION_NOT_ALLOWED),
    ],
)
async def test_a_secret_never_leaves_in_the_clear_for_an_https_host(entry: str, url: str, reason: EgressRefusalReason) -> None:
    with pytest.raises(EgressRefused) as refused:
        _ = await _forwarded_url(entry, url)
    assert refused.value.reason is reason


async def test_a_host_listed_as_http_is_reached_over_plain_http() -> None:
    url = await _forwarded_url("http://api.example.test:8080", "http://api.example.test:8080/v1")
    assert url == "http://93.184.216.34:8080/v1"


def test_only_a_port_other_than_443_carries_the_https_mark() -> None:
    entries = ("a.example", "b.example:8443", "http://c.example")
    policy = runner_egress_policy(spec(egress=tuple(parse_egress_host(entry) for entry in entries)))
    assert [(d.ports, d.https) for d in policy.destinations] == [((443,), False), ((8443,), True), ((80,), False)]


def test_no_hosts_is_deny_and_hosts_are_exactly_the_allowlist() -> None:
    assert runner_egress_policy(spec()) == EgressPolicy()
    policy = runner_egress_policy(spec(egress=(RunnerEgressHost("a.example", (80, 8080)),)))
    assert policy.default is EgressDefault.DENY and policy.token_routes == ()
    assert [(d.host, d.ports, d.upstream) for d in policy.destinations] == [("a.example", (80, 8080), None)]


@pytest.mark.parametrize("host", ["bad host", "a/b", "user@a.example", ""])
def test_a_malformed_host_is_egress_invalid(host: str) -> None:
    with pytest.raises(RunnerEgressInvalid):
        _ = runner_egress_policy(spec(egress=(RunnerEgressHost(host),)))


def test_secrets_never_show_and_fingerprints_tell_rotation_apart() -> None:
    secrets = RunnerSecrets({"TOKEN": "s3cret-value"})
    assert "s3cret-value" not in repr(secrets) and "s3cret-value" not in str(secrets)
    key = b"k" * 32
    same = secrets_fingerprint(RunnerSecrets({"TOKEN": "s3cret-value"}), key)
    assert secrets_fingerprint(secrets, key) == same
    assert secrets_fingerprint(RunnerSecrets({"TOKEN": "rotated"}), key) != same
    assert "s3cret-value" not in same


def test_the_key_digest_names_the_owner() -> None:
    assert RunnerKey("o", "s", "alice").digest() != RunnerKey("o", "s", "bob").digest()
    assert RunnerKey("o", "s", "alice").digest() == RunnerKey("o", "s", "alice").digest()


def test_the_spec_digest_changes_with_what_runs() -> None:
    base = spec()
    assert base.digest() == spec().digest()
    for changed in (spec(args=("x",)), spec(image="other"), spec(egress=(RunnerEgressHost("a.example"),))):
        assert changed.digest() != base.digest()
    https, plain = (spec(egress=(parse_egress_host(entry),)) for entry in ("a.example:8080", "http://a.example:8080"))
    assert https.digest() != plain.digest()
