"""The paid-call hop can be encrypted and the client checks who answers.

The endpoint serves TLS when a certificate and key are mounted, and refuses to start with only one of them. The remote
client verifies the endpoint's certificate against the authority it is given (or the system's store), and never
accepts a certificate that does not chain to it.
"""
from __future__ import annotations

import asyncio
import datetime
import ipaddress
import ssl
from typing import TYPE_CHECKING

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from app.paid_calls_main import TLS_CERT_ENV, TLS_KEY_ENV, tls_options
from app.services.paid_calls.paths import (
    PAID_CALLS_CA_ENV,
    PAID_CALLS_URL_ENV,
    new_remote_client,
)

if TYPE_CHECKING:
    from pathlib import Path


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


def _authority(tmp_path: Path, name: str) -> tuple[Path, Path, Path]:
    """A self-signed certificate for ``localhost`` / 127.0.0.1: (ca.pem, tls.crt, tls.key)."""
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(minutes=1))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
        .sign(key, hashes.SHA256())
    )
    pem = tmp_path / f"{name}.pem"
    pem.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    keyfile = tmp_path / f"{name}.key"
    keyfile.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()),
    )
    return pem, pem, keyfile


async def _serve(cert: Path, key: Path) -> tuple[asyncio.AbstractServer, int]:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
            await writer.drain()
        except (ConnectionError, ssl.SSLError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0, ssl=context)
    return server, server.sockets[0].getsockname()[1]


async def _get(monkeypatch: pytest.MonkeyPatch, port: int, ca: Path | None) -> httpx.Response:
    monkeypatch.setenv(PAID_CALLS_URL_ENV, f"https://127.0.0.1:{port}")
    if ca is None:
        monkeypatch.delenv(PAID_CALLS_CA_ENV, raising=False)
    else:
        monkeypatch.setenv(PAID_CALLS_CA_ENV, str(ca))
    client = new_remote_client()._client
    try:
        return await client.get(f"https://127.0.0.1:{port}/health")
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_the_client_trusts_an_endpoint_whose_certificate_chains_to_its_authority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ca, cert, key = _authority(tmp_path, "paid-calls")
    server, port = await _serve(cert, key)
    try:
        response = await _get(monkeypatch, port, ca)
    finally:
        server.close()
    assert response.status_code == 200


@pytest.mark.asyncio
async def test_the_client_refuses_a_certificate_that_does_not_chain_to_its_authority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ca, cert, key = _authority(tmp_path, "paid-calls")
    other_ca, _c, _k = _authority(tmp_path, "someone-else")
    server, port = await _serve(cert, key)
    try:
        with pytest.raises(httpx.ConnectError, match="CERTIFICATE_VERIFY_FAILED"):
            await _get(monkeypatch, port, other_ca)
        with pytest.raises(httpx.ConnectError, match="CERTIFICATE_VERIFY_FAILED"):
            await _get(monkeypatch, port, None)  # no authority named: the system's store does not know it either
    finally:
        server.close()
