"""A parsing-only pod has no Node app of its own: PIPESHUB_NODE_ENDPOINT points its endpoints at the app Service.

The endpoints document in the key-value store is written by the Node app with the address it listens on from its own
pod ("http://localhost:3001"). A pod that runs no Node reads that same document and would call itself.
"""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.configuration_service import ConfigurationService
from app.config.constants.service import config_node_constants
from tests.support.log_capture import assert_not_logged

ENDPOINTS = config_node_constants.ENDPOINTS.value
APP = "http://rel-pipeshub-ai:3001"
STORED = {
    "iam": {"endpoint": "http://localhost:3001"},
    "cm": {"endpoint": "http://localhost:3001"},
    "storage": {"endpoint": "http://localhost:3001", "type": "s3"},
    "connectors": {"endpoint": "http://localhost:8088"},
    "queryBackend": {"endpoint": "http://localhost:8000"},
    "frontend": {"publicEndpoint": "https://app.example.com"},
}


def _service(stored=STORED) -> tuple[ConfigurationService, AsyncMock]:
    service = ConfigurationService.__new__(ConfigurationService)
    service.logger = MagicMock()
    service._sealed_endpoints_in = None
    read = AsyncMock(return_value={k: dict(v) for k, v in stored.items()})
    service._get_config_stored = read  # the store read, with its cache and env fallback
    return service, read


async def test_node_served_endpoints_point_at_the_app_service(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PIPESHUB_NODE_ENDPOINT", APP)
    service, _ = _service()
    got = await service.get_config(ENDPOINTS)
    for name in ("iam", "cm", "storage", "nodejs"):
        assert got[name]["endpoint"] == APP, name
    assert got["storage"]["type"] == "s3"
    # Nothing else is Node's: other services and the public address stay as stored.
    assert got["connectors"]["endpoint"] == "http://localhost:8088"
    assert got["queryBackend"]["endpoint"] == "http://localhost:8000"
    assert got["frontend"]["publicEndpoint"] == "https://app.example.com"


async def test_the_stored_document_is_not_mutated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PIPESHUB_NODE_ENDPOINT", APP)
    service, read = _service()
    stored = read.return_value
    await service.get_config(ENDPOINTS)
    assert stored["iam"]["endpoint"] == "http://localhost:3001"
    assert "nodejs" not in stored


@pytest.mark.parametrize("value", [
    "", "   ", "rel-pipeshub-ai:3001", "ftp://x:1", "http://",
    "http://user:pw@evil.example:3001", "http://10.0.0.1:99999", "http://host:3001/?x=1", "https://app.example.com/#f",
    "http://host:3001/path", "http://169.254.169.254", "http://169.254.169.254:80", "http://[fd00:ec2::254]:80",
    "http://[fe80::1]:3001", "http://[::ffff:169.254.169.254]", "http://0.0.0.0:3001", "http://host:-1",
    # The resolver reads these as IPv4 addresses; the parser would take them for names.
    "http://2852039166:3001", "http://0x7f.0.0.1:3001", "http://0xa9fea9fe", "http://0251.0376.0251.0376:3001",
    "http://169.254.169.254.:3001", "http://127.1:3001", "http://a b:3001", "http://host:", "http://-bad.example:3001",
    "http://under_score:3001", "http://a..b:3001",
    # An IPv6 zone: a scoped address compares unequal to the unscoped one, so the metadata check would miss it.
    "http://[fd00:ec2::254%25eth0]:80", "http://[fd00:ec2::254%eth0]:80", "http://[fd00::5%eth0]:3001",
    # urlsplit drops tabs and newlines inside the value, so the parsed origin is not the string that would be used.
    "http://app\n.internal:3001", "http://app.internal\t:3001", "http://app.internal:30\r01", "http://app\x7f.internal:3001",
])
async def test_unset_or_malformed_changes_nothing(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("PIPESHUB_NODE_ENDPOINT", value)
    service, _ = _service()
    got = await service.get_config(ENDPOINTS)
    assert got["iam"]["endpoint"] == "http://localhost:3001"
    assert "nodejs" not in got


@pytest.mark.parametrize("value", ["http://rel-pipeshub-ai:3001", "https://node.internal:8443", "http://10.96.28.158:3001/", "http://[fd00::5]:3001"])
async def test_ordinary_origins_are_accepted(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("PIPESHUB_NODE_ENDPOINT", value)
    service, _ = _service()
    assert (await service.get_config(ENDPOINTS))["cm"]["endpoint"] == value.rstrip("/")


async def test_no_env_changes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PIPESHUB_NODE_ENDPOINT", raising=False)
    service, _ = _service()
    assert await service.get_config(ENDPOINTS) == STORED


async def test_other_keys_are_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PIPESHUB_NODE_ENDPOINT", APP)
    service, read = _service()
    read.return_value = {"iam": {"endpoint": "x"}}
    assert await service.get_config("/services/kafka") == {"iam": {"endpoint": "x"}}


async def test_a_missing_document_stays_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PIPESHUB_NODE_ENDPOINT", APP)
    service, read = _service()
    read.return_value = None
    got = await service.get_config(ENDPOINTS)
    assert got == {k: {"endpoint": APP} for k in ("nodejs", "iam", "cm", "storage", "es", "tokenBackend")}


async def test_a_refused_value_is_warned_about_once_with_its_reason_and_never_quoted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PIPESHUB_NODE_ENDPOINT", "http://user:s3cret@evil.example:3001")
    service, _ = _service()
    service.logger = logging.getLogger("node-endpoint-refused")
    records: list[logging.LogRecord] = []
    handler = logging.Handler()
    handler.emit = records.append  # type: ignore[method-assign]
    service.logger.addHandler(handler)
    try:
        for _ in range(50):
            assert (await service.get_config(ENDPOINTS))["iam"]["endpoint"] == "http://localhost:3001"
    finally:
        service.logger.removeHandler(handler)
    refused = [r for r in records if r.getMessage() == "node_endpoint.override_refused"]
    assert len(refused) == 1, [r.getMessage() for r in records]
    assert refused[0].levelno == logging.WARNING
    assert refused[0].variable == "PIPESHUB_NODE_ENDPOINT"
    assert "user information" in refused[0].reason
    # The whole record (message, arguments, extra fields, any traceback), not only its message.
    assert_not_logged(records, "s3cret", "evil.example")


async def test_an_accepted_value_is_named_once_by_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PIPESHUB_NODE_ENDPOINT", APP)
    service, _ = _service()
    service.logger = logging.getLogger("node-endpoint-used")
    service.logger.setLevel(logging.INFO)
    records: list[logging.LogRecord] = []
    handler = logging.Handler()
    handler.emit = records.append  # type: ignore[method-assign]
    service.logger.addHandler(handler)
    try:
        for _ in range(5):
            await service.get_config(ENDPOINTS)
    finally:
        service.logger.removeHandler(handler)
    used = [r for r in records if r.getMessage() == "node_endpoint.override_used"]
    assert len(used) == 1, [r.getMessage() for r in records]
    assert used[0].variable == "PIPESHUB_NODE_ENDPOINT"
    assert used[0].endpoint_host == "rel-pipeshub-ai:3001"


async def test_a_component_with_sealed_endpoints_ignores_the_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PIPESHUB_NODE_ENDPOINT", APP)
    service, _ = _service()
    service._sealed_endpoints_in = "/component/sandbox"
    got = await service.get_config(ENDPOINTS)
    assert got["iam"]["endpoint"] == "http://localhost:3001"
    assert "nodejs" not in got
    assert await service.rewrite_node_served_url("http://localhost:3001/api/v1/x") == "http://localhost:3001/api/v1/x"


SIGNED = "http://localhost:3001/api/v1/document/internal/paid-results/rec-1/files/ocr_page/a.json?bump=1&ifMatch=%22e%22"


async def test_the_stored_origin_read_is_bounded_in_age(monkeypatch: pytest.MonkeyPatch) -> None:
    """A missed invalidation must not keep an old storage origin forever: the cached read carries a finite age bound."""
    monkeypatch.setenv("PIPESHUB_NODE_ENDPOINT", APP)
    service, read = _service()
    await service.rewrite_node_served_url(SIGNED)
    assert read.await_args.kwargs.get("use_cache") is True
    age = read.await_args.kwargs.get("max_age_seconds")
    assert age is not None and 0 < age <= 300


async def test_a_file_url_signed_with_the_stored_node_address_follows_the_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PIPESHUB_NODE_ENDPOINT", APP)
    service, _ = _service()
    assert await service.rewrite_node_served_url(SIGNED) == f"{APP}{SIGNED[len('http://localhost:3001'):]}"
    # Only the origin changes: the signed path and query are byte for byte as signed.
    assert (await service.rewrite_node_served_url(SIGNED)).endswith("/files/ocr_page/a.json?bump=1&ifMatch=%22e%22")


@pytest.mark.parametrize("url", [
    "https://bucket.s3.amazonaws.com/x?X-Amz-Signature=abc",       # a vendor URL
    "http://localhost:3001.evil.example/api/v1/x",                  # a lookalike host
    "http://localhost:3002/api/v1/x",                               # another port
    "https://localhost:3001/api/v1/x",                              # another scheme
    "http://localhost:3001@evil.example/api/v1/x",                  # user information
    "http://evil.example:3001/api/v1/x",
    "http://169.254.169.254/latest/meta-data",
    "not a url",
    "",
])
async def test_any_other_url_is_never_rewritten(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    monkeypatch.setenv("PIPESHUB_NODE_ENDPOINT", APP)
    service, _ = _service()
    assert await service.rewrite_node_served_url(url) == url


async def test_without_the_override_no_url_is_rewritten(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PIPESHUB_NODE_ENDPOINT", raising=False)
    service, _ = _service()
    assert await service.rewrite_node_served_url(SIGNED) == SIGNED


async def test_a_refused_override_rewrites_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PIPESHUB_NODE_ENDPOINT", "http://169.254.169.254")
    service, _ = _service()
    assert await service.rewrite_node_served_url(SIGNED) == SIGNED


@pytest.mark.parametrize(("override", "url", "expected"), [
    # The reviewer's cases: control characters and spaces must never shift what is appended to the override.
    ("http://ci-pipeshub-ai:3001", " http://localhost:3001/api/v1/x?a=1", " http://localhost:3001/api/v1/x?a=1"),
    ("http://ci-pipeshub-ai:3001", "http://local\thost:3001/api/v1/x", "http://local\thost:3001/api/v1/x"),
    ("https://node.internal", "http://\t\t\t\t\tlocalhost:3001/api/v1/x", "http://\t\t\t\t\tlocalhost:3001/api/v1/x"),
    ("http://ci-pipeshub-ai:3001", "http://localhost:3001/api/v1/x\n", "http://localhost:3001/api/v1/x\n"),
    # Ports: 3001 is not 30011, and an override without a port keeps exactly its own authority.
    ("http://ci-pipeshub-ai:3001", "http://localhost:30011/api/v1/x", "http://localhost:30011/api/v1/x"),
    ("https://node.internal", "http://localhost:3001/api/v1/x?b=2", "https://node.internal/api/v1/x?b=2"),
    ("http://ci-pipeshub-ai:3001", "http://LOCALHOST:3001/api/v1/x", "http://ci-pipeshub-ai:3001/api/v1/x"),
])
async def test_the_rewrite_is_rebuilt_from_parts_and_refuses_what_urlsplit_would_clean(
    monkeypatch: pytest.MonkeyPatch, override: str, url: str, expected: str,
) -> None:
    monkeypatch.setenv("PIPESHUB_NODE_ENDPOINT", override)
    service, _ = _service()
    assert await service.rewrite_node_served_url(url) == expected
