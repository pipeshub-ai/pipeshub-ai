"""The paid-call hop can be encrypted, and the client checks who answers.

The endpoint serves TLS when a certificate and key are mounted and refuses to start with only one of them. The client
verifies the endpoint's certificate against the authority it is given, through the real path (the Service name resolves
to pod addresses that are dialled, with SNI and ``Host`` set to the name): a certificate that names only the Service
verifies, and one with the wrong name, an expired one, an unknown authority, an address-only one or no TLS at all gets no
request. The container's own health wait skips the check on loopback only.
"""
from __future__ import annotations

import asyncio
import datetime
import ipaddress
import os
import pathlib
import re
import ssl
import subprocess
from typing import TYPE_CHECKING

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from app.paid_calls_main import TLS_CERT_ENV, TLS_KEY_ENV, tls_options
from app.services.paid_calls import paths, remote
from app.services.paid_calls.interface import PaidCallsUnavailable
from tests.support.loopback_client import loopback_client
from tests.unit.services.paid_calls.support import grant_context

if TYPE_CHECKING:
    from pathlib import Path

    from app.services.paid_calls.interface import RunRef

NAME = "paid-calls.qa.svc"


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _ca(tmp: Path, label: str) -> tuple[x509.Certificate, ec.EllipticCurvePrivateKey, Path]:
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"qa-ca-{label}")])
    cert = (
        x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(_now() - datetime.timedelta(days=1))
        .not_valid_after(_now() + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), True)
        .add_extension(x509.KeyUsage(True, False, False, False, False, True, True, False, False), True)
        .sign(key, hashes.SHA256())
    )
    pem = tmp / f"ca-{label}.pem"
    pem.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return cert, key, pem


def _leaf(
    tmp: Path, ca: tuple[x509.Certificate, ec.EllipticCurvePrivateKey, Path], *, names: tuple[str, ...] = (NAME,),
    ips: tuple[str, ...] = (), expired: bool = False, label: str = "leaf",
) -> tuple[Path, Path]:
    ca_cert, ca_key, _ = ca
    key = ec.generate_private_key(ec.SECP256R1())
    sans = [x509.DNSName(n) for n in names] + [x509.IPAddress(ipaddress.ip_address(i)) for i in ips]
    start, end = ((_now() - datetime.timedelta(days=3), _now() - datetime.timedelta(days=1)) if expired
                  else (_now() - datetime.timedelta(minutes=5), _now() + datetime.timedelta(hours=1)))
    cert = (
        x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, names[0] if names else "x")]))
        .issuer_name(ca_cert.subject).public_key(key.public_key()).serial_number(x509.random_serial_number())
        .not_valid_before(start).not_valid_after(end)
        .add_extension(x509.SubjectAlternativeName(sans), False)
        .sign(ca_key, hashes.SHA256())
    )
    crt, k = tmp / f"{label}.crt", tmp / f"{label}.key"
    crt.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    k.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return crt, k


class _Server:
    """Answers any request with a run reference; records the HTTP request lines it actually read."""

    def __init__(self) -> None:
        self.requests: list[bytes] = []
        self.server: asyncio.AbstractServer | None = None

    async def start(self, cert: Path | None, key: Path | None) -> int:
        context = None
        if cert is not None:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(cert, key)

        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                head = await reader.readuntil(b"\r\n\r\n")
                self.requests.append(head)
                length = int(re.search(rb"(?i)content-length: *(\d+)", head).group(1)) if b"ontent-length" in head.lower() else 0
                if length:
                    await reader.readexactly(length)
                body = b'{"success": true, "run_ref": "r"}'
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s" % (len(body), body))
                await writer.drain()
            except (ConnectionError, ssl.SSLError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, AttributeError):
                pass
            finally:
                writer.close()

        self.server = await asyncio.start_server(handle, "127.0.0.1", 0, ssl=context)
        return self.server.sockets[0].getsockname()[1]

    def close(self) -> None:
        if self.server is not None:
            self.server.close()


async def _open(monkeypatch: pytest.MonkeyPatch, url: str, ca: Path | None, deadline_s: float = 0.6) -> RunRef:
    """``open_run`` through ``new_remote_client`` with the Service name resolving to 127.0.0.1."""
    monkeypatch.setenv(paths.PAID_CALLS_URL_ENV, url)
    if ca is None:
        monkeypatch.delenv(paths.PAID_CALLS_CA_ENV, raising=False)
    else:
        monkeypatch.setenv(paths.PAID_CALLS_CA_ENV, str(ca))

    async def resolve(host: str, port: int) -> list[str]:
        assert host == NAME
        return ["127.0.0.1"]

    monkeypatch.setattr(paths, "dns_resolver", resolve)
    monkeypatch.setattr(remote, "OPEN_DEADLINE_S", deadline_s)
    paid = paths.new_remote_client()
    try:
        return await paid.open_run(grant_context(), orphan={})
    finally:
        await paid.aclose()


@pytest.mark.asyncio
async def test_a_name_only_certificate_verifies_when_the_pod_is_dialled_by_address(tmp_path, monkeypatch) -> None:
    ca = _ca(tmp_path, "a")
    crt, key = _leaf(tmp_path, ca)
    server = _Server()
    port = await server.start(crt, key)
    try:
        run = await _open(monkeypatch, f"https://{NAME}:{port}", ca[2])
    finally:
        server.close()
    assert run.token == "r"
    assert server.requests and server.requests[0].lower().count(f"host: {NAME}:{port}".encode()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["wrong_name", "expired", "wrong_ca", "no_ca_system_store", "ip_san_only"])
async def test_an_untrusted_endpoint_gets_nothing_and_the_record_waits(tmp_path, monkeypatch, case) -> None:
    ca = _ca(tmp_path, "a")
    other = _ca(tmp_path, "b")
    if case == "wrong_name":
        crt, key = _leaf(tmp_path, ca, names=("someone-else.qa.svc",))
    elif case == "expired":
        crt, key = _leaf(tmp_path, ca, expired=True)
    elif case == "ip_san_only":
        crt, key = _leaf(tmp_path, ca, names=("x.invalid",), ips=("127.0.0.1",))
    else:
        crt, key = _leaf(tmp_path, ca)
    trust = {"wrong_ca": other[2], "no_ca_system_store": None}.get(case, ca[2])
    server = _Server()
    port = await server.start(crt, key)
    try:
        with pytest.raises(PaidCallsUnavailable):
            await _open(monkeypatch, f"https://{NAME}:{port}", trust)
    finally:
        server.close()
    assert server.requests == [], "the grant must never reach an endpoint whose certificate failed"


@pytest.mark.asyncio
async def test_a_plaintext_endpoint_behind_an_https_url_is_never_spoken_to_in_plaintext(tmp_path, monkeypatch) -> None:
    ca = _ca(tmp_path, "a")
    server = _Server()
    port = await server.start(None, None)
    try:
        with pytest.raises(PaidCallsUnavailable):
            await _open(monkeypatch, f"https://{NAME}:{port}", ca[2])
    finally:
        server.close()
    assert not any(r.startswith(b"POST ") for r in server.requests), "no plaintext request may follow a failed handshake"


def test_verification_cannot_be_configured_off() -> None:
    src = (pathlib.Path(paths.__file__).read_text() + pathlib.Path(remote.__file__).read_text())
    assert not re.search(r"verify\s*=\s*False|CERT_NONE|check_hostname\s*=\s*False|_create_unverified_context", src)
    cafile = ssl.get_default_verify_paths().openssl_cafile or ""
    ctx = paths._verify_setting(cafile if os.path.isfile(cafile) else "")  # some Python builds name a CA file they do not ship
    if isinstance(ctx, ssl.SSLContext):
        assert ctx.verify_mode is ssl.CERT_REQUIRED and ctx.check_hostname
    assert paths._verify_setting("") is True


def test_a_missing_ca_file_fails_loudly_instead_of_trusting_anything(tmp_path) -> None:
    with pytest.raises((FileNotFoundError, ssl.SSLError, OSError)):
        paths._verify_setting(str(tmp_path / "absent.pem"))


def test_run_hands_the_certificate_to_uvicorn_and_one_file_stops_before_serving(monkeypatch) -> None:
    import app.paid_calls_main as main

    seen: list[dict] = []
    monkeypatch.setattr(main.uvicorn, "run", lambda *a, **kw: seen.append(kw))
    monkeypatch.setenv(main.TLS_CERT_ENV, "/c/tls.crt")
    monkeypatch.setenv(main.TLS_KEY_ENV, "/c/tls.key")
    main.run(port=1)
    assert seen[-1]["ssl_certfile"] == "/c/tls.crt" and seen[-1]["ssl_keyfile"] == "/c/tls.key"
    monkeypatch.delenv(main.TLS_KEY_ENV)
    with pytest.raises(RuntimeError):
        main.run(port=1)
    assert len(seen) == 1, "uvicorn must not start on a half-configured TLS"


@pytest.mark.asyncio
async def test_the_real_server_with_the_mounted_pair_serves_tls_only(tmp_path) -> None:
    import uvicorn
    from fastapi import FastAPI

    from app.paid_calls_main import TLS_CERT_ENV, TLS_KEY_ENV, tls_options

    ca = _ca(tmp_path, "a")
    crt, key = _leaf(tmp_path, ca, names=("localhost",))
    app = FastAPI()

    @app.get("/health")
    async def health() -> dict:
        return {"ok": True}

    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning",
                            **tls_options({TLS_CERT_ENV: str(crt), TLS_KEY_ENV: str(key)}))
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    try:
        for _ in range(100):
            if server.started:
                break
            await asyncio.sleep(0.05)
        async with loopback_client(verify=paths._verify_setting(str(ca[2]))) as client:
            assert (await client.get(f"https://localhost:{port}/health")).status_code == 200
        async with loopback_client() as plain:
            with pytest.raises(httpx.HTTPError):
                r = await plain.get(f"http://127.0.0.1:{port}/health")
                assert r.status_code != 200
                raise httpx.RemoteProtocolError("answered plaintext with an error page")
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 10)


def _wait_ready_args(tmp: Path, url: str) -> str:
    """Runs process_monitor.sh's ``wait_ready`` alone (bash 3.2 compatible) with a curl stub; returns curl's args."""
    root = pathlib.Path(__file__).resolve()
    while not (root / "deployment" / "process_monitor.sh").exists():
        root = root.parent
    script = (root / "deployment" / "process_monitor.sh").read_text()
    body = re.search(r"^wait_ready\(\) \{.*?^\}", script, re.S | re.M).group(0)
    bindir = tmp / "bin"
    bindir.mkdir(exist_ok=True)
    args = tmp / "args"
    (bindir / "curl").write_text(f'#!/bin/bash\necho "$*" >> {args}\nexit 0\n')
    (bindir / "curl").chmod(0o755)
    harness = tmp / "h.sh"
    harness.write_text(
        "log() { :; }\ncpu_ticks() { echo 1; }\nSTARTUP_MAX_SECONDS=5\nSTARTUP_STALL_SECONDS=5\n"
        f"{body}\nwait_ready ep $$ '{url}'\n"
    )
    subprocess.run(["bash", str(harness)], env={**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}"}, check=True, timeout=20)
    return args.read_text()


@pytest.mark.parametrize(("url", "insecure"), [
    ("https://localhost:8094/health", True),
    ("http://localhost:8094/health", False),
    ("https://localhost.attacker.example:8094/health", False),
    ("https://paid-calls.svc:8094/health", False),
])
def test_only_the_loopback_health_wait_skips_the_certificate_check(tmp_path, url, insecure) -> None:
    args = _wait_ready_args(tmp_path, url).split()
    assert ("-k" in args) is insecure
    assert url in args


def test_no_certificate_means_plain_http() -> None:
    assert tls_options({}) == {}
    assert tls_options({TLS_CERT_ENV: " ", TLS_KEY_ENV: ""}) == {}


def test_a_certificate_and_key_mean_tls() -> None:
    assert tls_options({TLS_CERT_ENV: "/c/tls.crt", TLS_KEY_ENV: "/c/tls.key"}) == {
        "ssl_certfile": "/c/tls.crt", "ssl_keyfile": "/c/tls.key",
    }


@pytest.mark.parametrize("env", [{TLS_CERT_ENV: "/c/tls.crt"}, {TLS_KEY_ENV: "/c/tls.key"}])
def test_one_of_the_two_stops_the_start_instead_of_serving_plain_http(env: dict[str, str]) -> None:
    with pytest.raises(RuntimeError, match="must be set together"):
        tls_options(env)


@pytest.mark.asyncio
@pytest.mark.parametrize(("case", "named"), [
    ("expired", "expired"), ("wrong_name", "Hostname mismatch"), ("wrong_ca", "unable to get local issuer"),
])
async def test_a_certificate_fault_is_named_in_the_error_the_operator_sees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, named: str,
) -> None:
    ca, other = _ca(tmp_path, "a"), _ca(tmp_path, "b")
    crt, key = _leaf(tmp_path, ca, names=("someone-else.qa.svc",) if case == "wrong_name" else (NAME,), expired=case == "expired")
    server = _Server()
    port = await server.start(crt, key)
    try:
        with pytest.raises(PaidCallsUnavailable, match="certificate verification failed") as caught:
            # Time for one whole handshake on a busy host: a client that never got an answer has no certificate to name.
            await _open(monkeypatch, f"https://{NAME}:{port}", other[2] if case == "wrong_ca" else ca[2], deadline_s=2.0)
    finally:
        server.close()
    assert named in str(caught.value)


@pytest.mark.asyncio
async def test_an_attempt_cut_short_by_the_deadline_does_not_hide_the_certificate_fault() -> None:
    """The retries run until the deadline, so the last one can have a few milliseconds left and time out. What the operator
    reads is still the certificate fault the earlier attempt found."""
    now = [0.0]
    attempts: list[str] = []

    class Endpoint(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if not attempts:
                attempts.append("certificate")
                fault = ssl.SSLCertVerificationError(1, "certificate verify failed")
                fault.verify_message = "unable to get local issuer certificate"
                raise httpx.ConnectError("handshake failed") from fault
            attempts.append("cut short")
            now[0] += remote.OPEN_DEADLINE_S
            raise httpx.ConnectTimeout("no time left")

    async def urls() -> list[str]:
        return ["https://10.0.0.1:8094"]

    async def sleep(seconds: float) -> None:
        now[0] += seconds

    paid = remote.RemotePaidCalls(
        base_urls=urls, client=httpx.AsyncClient(transport=Endpoint()), clock=lambda: now[0], sleep=sleep,
    )
    with pytest.raises(PaidCallsUnavailable, match="certificate verification failed: unable to get local issuer"):
        await paid.open_run(grant_context(), orphan={})
    await paid.aclose()
    assert attempts == ["certificate", "cut short"]
