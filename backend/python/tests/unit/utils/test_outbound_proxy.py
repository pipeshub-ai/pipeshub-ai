"""Forward proxy and private CA: a recording proxy on 127.0.0.1 shows what each client sends through it.

Clients run in a fresh interpreter, because the settings apply when the ``app`` package is imported.
"""

from __future__ import annotations

import base64
import contextlib
import datetime
import itertools
import json
import logging
import os
import re
import socket
import ssl
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import traceback
from pathlib import Path
from types import SimpleNamespace

import boto3
import certifi
import httpx
import pytest
import yaml
from botocore.config import Config
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from yarl import URL

from app.connectors.sources.web import address_guard
from app.services.model_identity.transport.private_client import private_copy
from app.sources.client.azure.guarded_transport import guarded_transport
from app.sources.client.minio.minio import _GuardedAIOHTTPSession
from app.utils import model_egress, streaming
from app.utils.model_egress import (
    EndpointRefused,
    guard_botocore_client,
    guard_httpx_client,
    guarded_async_client,
)
from app.utils.outbound_proxy import (
    _EXPORTED,
    _STANDARD_SPELLINGS,
    _hosts_in,
    is_internal_name,
    settings,
)
from tests.support.log_capture import assert_not_logged, logged_line

# Each client case starts a fresh interpreter that imports the application.
pytestmark = pytest.mark.timeout(240)

PYTHON_ROOT = Path(__file__).resolve().parents[3]
REPO = PYTHON_ROOT.parents[1]
_REPLY = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok"


def _head(conn: socket.socket) -> bytes:
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = conn.recv(4096)
        if not chunk:
            break
        data += chunk
    return data


def _pump(src: socket.socket, dst: socket.socket) -> None:
    try:
        while chunk := src.recv(4096):
            dst.sendall(chunk)
    except OSError:
        pass
    finally:
        dst.close()


class _Server:
    def __init__(self, handle) -> None:
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.handle = handle
        self.threads = [threading.Thread(target=self._serve, daemon=True)]
        self.closing = False
        self.threads[0].start()

    def close(self) -> None:
        """Stop serving and wait for the threads. A connection wakes ``accept``: closing alone does not on Linux."""
        self.closing = True
        with contextlib.suppress(OSError):
            socket.create_connection(("127.0.0.1", self.port), timeout=1).close()
        for thread in self.threads:  # the first is the accept loop, so the list is complete once it is joined
            thread.join(15)
            assert not thread.is_alive()
        self.sock.close()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            if self.closing:
                conn.close()
                return
            worker = threading.Thread(target=self._one, args=(conn,), daemon=True)
            self.threads.append(worker)
            worker.start()

    def _one(self, conn: socket.socket) -> None:
        conn.settimeout(10)
        try:
            self.handle(conn)
        except OSError:
            pass
        finally:
            conn.close()


class _Proxy(_Server):
    """Answers plain requests itself; tunnels every CONNECT to the local TLS server."""

    def __init__(self) -> None:
        self.seen: list[str] = []
        self.tunnel_to = 0
        super().__init__(self._proxy)
        self.url = f"http://127.0.0.1:{self.port}"

    def _proxy(self, conn: socket.socket) -> None:
        line = _head(conn).split(b"\r\n", 1)[0].decode()
        self.seen.append(line)
        if "/redirect?to=" in line:
            to = line.split("/redirect?to=", 1)[1].split(" ", 1)[0]
            conn.sendall(f"HTTP/1.1 302 Found\r\nLocation: {to}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode())
            return
        if not line.startswith("CONNECT"):
            conn.sendall(_REPLY)
            return
        upstream = socket.create_connection(("127.0.0.1", self.tunnel_to), timeout=10)
        conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
        back = threading.Thread(target=_pump, args=(upstream, conn), daemon=True)
        back.start()
        _pump(conn, upstream)
        back.join(5)


def _certificates(directory: Path) -> tuple[Path, Path, Path]:
    now = datetime.datetime.now(datetime.timezone.utc)

    def cert(subject, key, issuer, issuer_key, extension) -> x509.Certificate:
        return (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, subject)]))
            .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, issuer)]))
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(extension, critical=True)
            .sign(issuer_key, hashes.SHA256())
        )

    ca_key, key = (rsa.generate_private_key(public_exponent=65537, key_size=2048) for _ in range(2))
    ca = cert("test-ca", ca_key, "test-ca", ca_key, x509.BasicConstraints(ca=True, path_length=None))
    leaf = cert("api.external.test", key, "test-ca", ca_key,
                x509.SubjectAlternativeName([x509.DNSName("api.external.test")]))
    paths = directory / "ca.pem", directory / "leaf.pem", directory / "leaf.key"
    paths[0].write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    paths[1].write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
    paths[2].write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return paths


@pytest.fixture
def proxy():  # noqa: ANN201
    server = _Proxy()
    yield server
    server.close()


def _clean_env() -> dict[str, str]:
    drop = ("PROXY", "_CA_", "CERT", "PIPESHUB_", "NODE_")
    return {k: v for k, v in os.environ.items() if not any(d in k.upper() for d in drop)}


_CLIENTS = textwrap.dedent("""
    import app  # applies the settings
    import asyncio, json, sys
    import aiohttp, httplib2, httpx, requests

    async def aio(url):
        async with aiohttp.ClientSession() as s, s.get(url) as r:
            return await r.text()

    def get(client, url):
        try:
            if client == "aiohttp":
                return asyncio.run(aio(url))
            if client == "httpx":
                return httpx.get(url, timeout=5).text
            if client == "requests":
                return requests.get(url, timeout=5).text
            return httplib2.Http(timeout=5).request(url)[1].decode()
        except Exception as e:
            return "error: " + type(e).__name__ + ": " + str(e)

    print(json.dumps([get(c, u) for c, u in json.loads(sys.argv[1])]))
""")
CLIENTS = ("aiohttp", "httpx", "requests", "httplib2")

_MINIO = textwrap.dedent("""
    import asyncio, sys
    from app.sources.client.minio.minio import MinIORESTClientViaAccessKey
    from app.sources.external.minio.minio import MinIODataSource

    async def main():
        minio = MinIORESTClientViaAccessKey("key", "secret", sys.argv[1], verify_ssl=sys.argv[2] == "on", public_only=False)
        try:
            async with await minio.get_s3_client() as s3:
                await s3.get_object(Bucket="b", Key="k")
            data = MinIODataSource(minio)
            async with data.shared_client():
                await data._shared_client.get().get_object(Bucket="b", Key="k")
        except Exception as e:
            return "error: " + type(e).__name__ + ": " + str(e)
        return "ok"

    print(asyncio.run(main()))
""")


def _run(code: str, env: dict[str, str], *args: str) -> str:
    done = subprocess.run(
        [sys.executable, "-c", code, *args], cwd=PYTHON_ROOT, env={**_clean_env(), **env},
        capture_output=True, text=True, timeout=90, check=False,
    )
    assert done.returncode == 0, done.stderr[-3000:]
    return done.stdout.strip().splitlines()[-1]


def _get(env: dict[str, str], requests_: list[tuple[str, str]]) -> list[str]:
    return json.loads(_run(_CLIENTS, env, json.dumps(requests_)))


def test_external_calls_use_the_proxy_and_internal_ones_do_not(proxy: _Proxy) -> None:
    origin = _Server(lambda conn: (_head(conn), conn.sendall(_REPLY)))
    proxy.tunnel_to = origin.port  # httplib2 tunnels plain http as well
    env = {
        "PIPESHUB_HTTP_PROXY": proxy.url,
        "PIPESHUB_NO_PROXY": ".corp.test",
        "ARANGO_URL": "http://graph.store.test:8529",
        "CONNECTOR_BACKEND": "http://connectors:8088",
    }
    direct = [
        f"http://127.0.0.1:{origin.port}/local",
        f"http://localhost:{origin.port}/local",
        "http://graph.store.test:8529/store",
        "http://connectors:8088/service",
        "http://wiki.corp.test/suffix",
    ]
    calls = [(c, u) for c in CLIENTS for u in ["http://api.external.test/out", *direct]]
    answers = _get(env, calls)

    plain = "GET http://api.external.test/out HTTP/1.1"
    assert proxy.seen == [plain, plain, plain, "CONNECT api.external.test:80 HTTP/1.1"], proxy.seen
    by_call = dict(zip(calls, answers, strict=True))
    for client in CLIENTS:
        assert by_call[client, "http://api.external.test/out"] == "ok"
        assert by_call[client, direct[0]] == "ok"
    origin.close()


@pytest.mark.parametrize("trusted", [True, False])
def test_a_private_ca_is_trusted_only_when_configured(proxy: _Proxy, tmp_path: Path, trusted: bool) -> None:
    ca, leaf, key = _certificates(tmp_path)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(leaf, key)

    def serve(conn: socket.socket) -> None:
        with context.wrap_socket(conn, server_side=True) as tls:
            _head(tls)
            tls.sendall(_REPLY)

    origin = _Server(serve)
    proxy.tunnel_to = origin.port
    env = {"PIPESHUB_HTTPS_PROXY": proxy.url, **({"PIPESHUB_CA_CERT_FILE": str(ca)} if trusted else {})}
    (tmp_path / "other").mkdir()
    env["AWS_CA_BUNDLE"] = str(_certificates(tmp_path / "other")[0])  # botocore prefers it when left to choose
    answers = _get(env, [(c, "https://api.external.test/") for c in CLIENTS])
    listed = {**env, "PIPESHUB_PROXY_ALLOWED_HOSTS": "api.external.test"}  # only the proxy can look the name up
    answers.append(_run(_MINIO, listed, "https://api.external.test", "on"))
    unverified = _run(_MINIO, listed, "https://api.external.test", "off")
    origin.close()

    assert len(proxy.seen) >= len(CLIENTS)
    assert unverified == "ok", "verifySsl off stays off"
    if trusted:
        assert answers == ["ok"] * (len(CLIENTS) + 1)
    else:
        assert all("CERTIFICATE_VERIFY_FAILED" in a or "SSL" in a for a in answers), answers


def test_a_file_that_is_not_a_certificate_stops_the_process(tmp_path: Path) -> None:
    bad = tmp_path / "bad.pem"
    bad.write_text("not a certificate")
    with pytest.raises(ssl.SSLError):
        settings({"PIPESHUB_CA_CERT_FILE": str(bad)})


def test_nothing_changes_without_a_proxy_or_ca() -> None:
    assert settings({"MONGO_URI": "mongodb://mongodb:27017", "NO_PROXY": ".corp.test", "HTTP_PROXY": ""}) == {}
    code = "import app, aiohttp; print(getattr(aiohttp.ClientSession.__init__, '_pipeshub_env_proxy', False))"
    assert _run(code, {}) == "False"


def test_no_proxy_keeps_the_operators_entries_and_reads_every_store_host() -> None:
    out = settings({
        "PIPESHUB_HTTPS_PROXY": "http://proxy:3128",
        "no_proxy": ".corp.test",
        "MONGO_URI": "mongodb://user:p%40ss[@m1.db:27017,m2.db:27017/?authSource=admin",
        "PG_CORE_URL": "postgresql://u:secret@pg.db/app",
        "KAFKA_BROKERS": "k1:9092,k2:9092",
        "FRONTEND_PUBLIC_URL": "https://public.example.com",
        "PIPESHUB_STORAGE_S3_ENDPOINT": "http://minio:9000",
        "AWS_ENDPOINT_URL_S3": "https://s3.wasabisys.example",
    })
    hosts = out["NO_PROXY"].split(",")
    assert {".corp.test", "localhost", ".svc", "m1.db", "m2.db", "pg.db", "k1", "k2", "minio"} <= set(hosts)
    assert "s3.wasabisys.example" not in hosts
    assert "public.example.com" not in hosts
    assert not any("secret" in h or "@" in h for h in hosts)
    assert out["HTTPS_PROXY"] == "http://proxy:3128"
    assert "[::1]" not in settings({"PIPESHUB_HTTP_PROXY": "http://p:1", "NO_PROXY": "[::1]"})["NO_PROXY"].split(",")
    assert out["NODE_USE_ENV_PROXY"] == "1"


_GUARDED = textwrap.dedent("""
    import app
    import asyncio, json, socket, sys
    from aiohttp.resolver import ThreadedResolver
    from app.connectors.sources.web import address_guard

    NAMES = {"public.external.test": "93.184.216.34", "metadata.external.test": "169.254.169.254",
             "intranet.external.test": "10.0.0.5", "wiki.corp.test": "10.0.0.6", "localhost": "127.0.0.1"}
    real = socket.getaddrinfo

    def fake(host, port, *args, **kwargs):
        if host in NAMES:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (NAMES[host], port or 0))]
        if str(host).endswith(".test"):
            raise socket.gaierror(socket.EAI_NONAME, "unknown")
        return real(host, port, *args, **kwargs)

    socket.getaddrinfo = fake
    address_guard.DefaultResolver = ThreadedResolver

    async def get(url, kw):
        try:
            async with address_guard.create_guarded_session(**kw) as s, s.get(url) as r:
                return await r.text()
        except Exception as e:
            return "error: " + type(e).__name__

    async def main():
        print(json.dumps([await get(u, kw) for u, kw in json.loads(sys.argv[1])]))

    asyncio.run(main())
""")
# The sessions the callers build: an admin's endpoint where private addresses are allowed (the default)
# or blocked, and a person's own connector, which never uses the proxy.
TEAM = {"operator_proxy": True, "allow_private": True}
BLOCKED = {"operator_proxy": True, "allow_private": False}
PERSONAL = {"operator_hosts": False}


def _guarded(proxy: _Proxy, cases: list[tuple[str, dict]], **env: str) -> list[str]:
    base = {"PIPESHUB_HTTP_PROXY": proxy.url, "PIPESHUB_NO_PROXY": ".corp.test"}
    return json.loads(_run(_GUARDED, {**base, **env}, json.dumps(cases)))


def _sent(url: str) -> str:
    return f"GET {url} HTTP/1.1"


def test_only_an_admins_endpoint_is_sent_through_the_proxy(proxy: _Proxy) -> None:
    url = "http://public.external.test/team"
    team, personal = _guarded(proxy, [(url, TEAM), ("http://nodns.external.test/own", PERSONAL)])
    assert team == "ok"
    assert personal.startswith("error")
    assert proxy.seen == [_sent(url)]


@pytest.mark.parametrize("target", [
    "http://169.254.169.254/latest/meta-data/",
    "http://metadata.external.test/",
    "http://localhost:1/",  # NO_PROXY: direct, refused by the address rule
    "THE_PROXY",
])
def test_addresses_that_are_never_allowed_stay_refused(proxy: _Proxy, target: str) -> None:
    url = proxy.url + "/" if target == "THE_PROXY" else target
    first = "http://public.external.test/redirect?to=" + url
    direct, redirected = _guarded(proxy, [(url, TEAM), (first, TEAM)])
    assert direct.startswith("error")
    assert redirected.startswith("error")
    assert proxy.seen == [_sent(first)], "the refused address reached the proxy"


@pytest.mark.parametrize("target", [
    "http://10.0.0.5/",
    "http://intranet.external.test/",  # resolves here to a private address
    "http://wiki.corp.test/",  # the same on a NO_PROXY suffix: direct, refused by the resolver
])
def test_blocked_private_addresses_stay_blocked(proxy: _Proxy, target: str) -> None:
    first = "http://public.external.test/redirect?to=" + target
    direct, redirected = _guarded(
        proxy, [(target, BLOCKED), (first, BLOCKED)], PIPESHUB_BLOCK_PRIVATE_ADDRESSES="true",
    )
    assert direct.startswith("error")
    assert redirected.startswith("error")
    assert proxy.seen == [_sent(first)]


def test_a_public_only_request_through_the_proxy_refuses_private_names(proxy: _Proxy) -> None:
    """Also when the deployment allows private addresses for admins' endpoints."""
    url = "http://intranet.external.test/"
    assert _guarded(proxy, [(url, BLOCKED)])[0].startswith("error")
    assert proxy.seen == []


def test_allowed_private_addresses_go_to_the_proxy(proxy: _Proxy) -> None:
    url = "http://intranet.external.test/"
    assert _guarded(proxy, [(url, TEAM)]) == ["ok"]
    assert proxy.seen == [_sent(url)]


@pytest.mark.parametrize("target", ["http://intranet.external.test/", "http://10.0.0.5/"])
def test_a_host_the_operator_listed_keeps_its_exception_behind_the_proxy(proxy: _Proxy, target: str) -> None:
    host = target.split("/")[2]
    team, personal = _guarded(
        proxy, [(target, BLOCKED), (target, PERSONAL)],
        PIPESHUB_BLOCK_PRIVATE_ADDRESSES="true",
        WEB_CONNECTOR_ALLOWED_HOSTS=f"{host},169.254.169.254,metadata.external.test",
    )
    assert team == "ok"
    assert personal.startswith("error")
    assert proxy.seen == [_sent(target)]


@pytest.mark.parametrize("target", ["http://169.254.169.254/", "http://metadata.external.test/"])
def test_listing_a_metadata_address_does_not_open_it_behind_the_proxy(proxy: _Proxy, target: str) -> None:
    answer = _guarded(proxy, [(target, BLOCKED)], WEB_CONNECTOR_ALLOWED_HOSTS=target.split("/")[2])[0]
    assert answer.startswith("error")
    assert proxy.seen == []


async def _hop(client: str, url: str) -> str:
    """*url* through the request checks a connector's client runs on a proxied hop."""
    async def handler(request: object) -> str:
        return "sent"

    session = None
    if client == "web":
        kwargs = address_guard.guarded_session_kwargs(operator_proxy=True, allow_private=False)
        session, (check,) = kwargs["connector"], kwargs["middlewares"]
    elif client == "azure":
        transport = guarded_transport(public_only=False)
        session, (check,) = transport.session, transport.session._middlewares
    else:
        check = _GuardedAIOHTTPSession(allow_private=False, operator_hosts=client == "minio")._middleware
    try:
        return await check(SimpleNamespace(url=URL(url), proxy=URL("http://proxy:3128")), handler)
    except address_guard.UnsafeAddressError as e:
        return f"error: {e}"
    finally:
        if session is not None:
            await session.close()


@pytest.fixture
def listed_hosts(monkeypatch: pytest.MonkeyPatch):  # noqa: ANN201
    """Two hosts in WEB_CONNECTOR_ALLOWED_HOSTS behind a proxy: one resolves here to a private address."""
    def lookup(host, port, *args, **kwargs):  # noqa: ANN202
        if host == "wiki.external.test":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", port or 0))]
        raise socket.gaierror(socket.EAI_NONAME, "unknown")

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setenv("PIPESHUB_HTTP_PROXY", "http://proxy:3128")
    monkeypatch.setenv("HTTP_PROXY", "http://proxy:3128")
    monkeypatch.setenv("PIPESHUB_BLOCK_PRIVATE_ADDRESSES", "true")
    monkeypatch.delenv("PIPESHUB_PROXY_ALLOWED_HOSTS", raising=False)
    monkeypatch.setenv("WEB_CONNECTOR_ALLOWED_HOSTS", "wiki.external.test,nodns.external.test")
    address_guard._allowed_hosts.cache_clear()
    yield
    address_guard._allowed_hosts.cache_clear()


@pytest.mark.parametrize("client", ["web", "azure", "minio"])
async def test_a_team_client_keeps_the_listed_hosts_behind_the_proxy(listed_hosts: None, client: str) -> None:
    assert await _hop(client, "http://wiki.external.test/") == "sent"


async def test_a_personal_client_ignores_the_listed_hosts(listed_hosts: None) -> None:
    assert (await _hop("minio-personal", "http://wiki.external.test/")).startswith("error")


@pytest.mark.parametrize("client", ["azure", "minio"])
async def test_standard_proxy_variables_alone_give_listed_hosts_no_exception(
    listed_hosts: None, monkeypatch: pytest.MonkeyPatch, client: str,
) -> None:
    monkeypatch.delenv("PIPESHUB_HTTP_PROXY")
    assert (await _hop(client, "http://wiki.external.test/")).startswith("error")


@pytest.mark.parametrize("client", ["web", "azure", "minio"])
async def test_a_listed_host_that_does_not_resolve_here_must_also_be_proxy_resolved(
    listed_hosts: None, monkeypatch: pytest.MonkeyPatch, client: str,
) -> None:
    url = "http://nodns.external.test/"
    assert "PIPESHUB_PROXY_ALLOWED_HOSTS" in await _hop(client, url)
    monkeypatch.setenv("PIPESHUB_PROXY_ALLOWED_HOSTS", "nodns.external.test")
    assert await _hop(client, url) == "sent"


@pytest.mark.parametrize("listed", [False, True])
def test_a_name_only_the_proxy_resolves_needs_to_be_listed(proxy: _Proxy, listed: bool) -> None:
    """Listed names are the one case sent without any address check here."""
    url = "http://nodns.external.test/x"
    env = {"PIPESHUB_PROXY_ALLOWED_HOSTS": "nodns.external.test"} if listed else {}
    answer = _guarded(proxy, [(url, TEAM)], **env)[0]
    assert answer == "ok" if listed else answer.startswith("error")
    assert proxy.seen == ([_sent(url)] if listed else [])


def test_a_session_with_its_own_resolver_never_picks_up_the_proxy() -> None:
    code = textwrap.dedent("""
        import app, asyncio, aiohttp
        from aiohttp.resolver import ThreadedResolver

        async def main():
            own = aiohttp.ClientSession(connector=aiohttp.TCPConnector(resolver=ThreadedResolver()))
            plain = aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=2))
            print(own.trust_env, plain.trust_env)
            await own.close()
            await plain.close()

        asyncio.run(main())
    """)
    assert _run(code, {"PIPESHUB_HTTPS_PROXY": "http://proxy:3128"}) == "False True"


def test_proxy_credentials_are_not_logged(proxy: _Proxy) -> None:
    secret = "s3cr3t-pass"
    url = proxy.url.replace("//", f"//user:{secret}@")
    done = subprocess.run(
        [sys.executable, "-c", _CLIENTS, json.dumps([(c, "http://api.external.test/") for c in CLIENTS])],
        cwd=PYTHON_ROOT, env={**_clean_env(), "PIPESHUB_HTTP_PROXY": url},
        capture_output=True, text=True, timeout=120, check=False,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    assert secret not in done.stdout + done.stderr


@pytest.mark.parametrize("client", ["httplib2", "requests"])
def test_the_proxy_gets_the_decoded_password(client: str) -> None:
    sent: list[str] = []

    def handle(conn: socket.socket) -> None:
        head = _head(conn)
        sent.extend(re.findall(rb"(?i)proxy-authorization: basic (\S+)", head))
        if head.startswith(b"CONNECT"):
            conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            _head(conn)
        conn.sendall(_REPLY)

    server = _Server(handle)
    url = f"http://us%40er:p%40ss%3Aw%23rd@127.0.0.1:{server.port}"
    assert _get({"PIPESHUB_HTTP_PROXY": url}, [(client, "http://api.external.test/")]) == ["ok"]
    assert {base64.b64decode(value) for value in sent} == {b"us@er:p@ss:w#rd"}
    server.close()


def test_process_monitor_exports_the_settings_before_the_services_start() -> None:
    script = (REPO / "deployment" / "process_monitor.sh").read_text()
    block = script[script.index('outbound_settings=""'):script.index('done <<< "$outbound_settings"')]
    block += 'done <<< "$outbound_settings"\n'
    shell = textwrap.dedent(f"""
        set -eu
        log() {{ echo "$1"; }}
        cd() {{ builtin cd {PYTHON_ROOT}; }}
        timeout() {{ shift; "$@"; }}
        python() {{ {sys.executable} "$@"; }}
        {{block}}
        env
    """).replace("{block}", block)
    env = {**_clean_env(), "PIPESHUB_HTTPS_PROXY": "http://proxy:3128", "REDIS_HOST": "redis"}
    done = subprocess.run(["bash", "-c", shell], env=env, capture_output=True, text=True, timeout=60, check=True)
    exported = dict(line.split("=", 1) for line in done.stdout.splitlines() if "=" in line)

    assert exported["NODE_USE_ENV_PROXY"] == "1"
    assert exported["HTTPS_PROXY"] == exported["https_proxy"] == "http://proxy:3128"
    assert "redis" in exported["NO_PROXY"].split(",")


def test_the_start_script_and_the_native_launcher_pass_on_everything_the_helper_prints() -> None:
    script = (REPO / "deployment" / "process_monitor.sh").read_text()
    case = next(line for line in script.splitlines() if line.strip().startswith("HTTP_PROXY=*|"))
    launcher = (REPO / "deployment" / "native" / "launcher" / "src" / "config.ts").read_text()

    def listed(name: str) -> set[str]:
        return set(re.findall(r'"(\w+)"', launcher.split(f"const {name} = ", 1)[1].split("]", 1)[0]))

    assert set(re.findall(r"(\w+)=\*", case)) == set(_EXPORTED)
    assert listed("OUTBOUND_OUTPUT") == set(_EXPORTED)
    assert set(_STANDARD_SPELLINGS) <= listed("OUTBOUND_INPUT")


# --- model and self-hosted endpoints behind the proxy --------------------------------------------------

MODEL_NAMES = {
    "public.external.test": "93.184.216.34", "meta.external.test": "169.254.169.254",
    "priv.external.test": "10.0.0.5", "loop.external.test": "127.0.0.1", "127.1": "127.0.0.1",
    "0x7f.1": "127.0.0.1", "searxng": "127.0.0.1", "crawl4ai": "127.0.0.1",
}


@pytest.fixture
def behind_proxy(proxy: _Proxy, monkeypatch: pytest.MonkeyPatch):  # noqa: ANN201
    """The proxy in the environment, a fake DNS, and no connection that leaves this host."""
    for name in ("http_proxy", "https_proxy", "all_proxy", "no_proxy", "ALL_PROXY", "HTTPS_PROXY", "NO_PROXY",
                 "OLLAMA_API_URL", "PIPESHUB_BLOCK_PRIVATE_ADDRESSES", "PIPESHUB_PROXY_ALLOWED_HOSTS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTP_PROXY", proxy.url)
    monkeypatch.setenv("PIPESHUB_HTTP_PROXY", proxy.url)
    real_lookup, real_connect = socket.getaddrinfo, socket.socket.connect

    def lookup(host, port, *args, **kwargs):  # noqa: ANN202
        name = host.decode() if isinstance(host, bytes) else host
        if name in MODEL_NAMES:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (MODEL_NAMES[name], port or 0))]
        if str(name).endswith(".test"):
            raise socket.gaierror(socket.EAI_NONAME, "unknown")
        return real_lookup(host, port, *args, **kwargs)

    def connect(sock, address):  # noqa: ANN202
        if sock.family == socket.AF_INET and not address[0].startswith("127."):
            raise ConnectionRefusedError(f"test guard: no connection to {address[0]}")
        return real_connect(sock, address)

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(socket.socket, "connect", connect)
    return proxy


async def _model_call(url: str, **kwargs: str) -> str:
    async with guarded_async_client(kwargs.get("endpoint", url), timeout=5) as client:
        try:
            return (await client.get(url)).text
        except httpx.HTTPError as e:
            return f"error: {e}"


@pytest.mark.parametrize("url", [
    "http://169.254.169.254/latest/meta-data/",
    "http://meta.external.test/v1",
    "http://priv.external.test/v1",
    "http://unlisted.external.test/v1",
])
async def test_a_refused_model_endpoint_never_reaches_the_proxy(
    behind_proxy: _Proxy, monkeypatch: pytest.MonkeyPatch, url: str,
) -> None:
    monkeypatch.setenv("PIPESHUB_BLOCK_PRIVATE_ADDRESSES", "true")
    assert (await _model_call(url)).startswith("error")
    assert behind_proxy.seen == []


@pytest.mark.parametrize(("url", "env"), [
    ("http://public.external.test/v1", {}),
    ("http://priv.external.test/v1", {}),  # private addresses are allowed by default
    ("http://listed.external.test/v1", {"PIPESHUB_PROXY_ALLOWED_HOSTS": "listed.external.test"}),
])
async def test_an_allowed_model_endpoint_goes_through_the_proxy(
    behind_proxy: _Proxy, monkeypatch: pytest.MonkeyPatch, url: str, env: dict[str, str],
) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert await _model_call(url) == "ok"
    assert behind_proxy.seen == [f"GET {url} HTTP/1.1"]


async def test_a_vendors_own_address_needs_no_listing(behind_proxy: _Proxy) -> None:
    async with guarded_async_client(None, timeout=5) as client:
        assert (await client.get("http://vendor.external.test/v1")).text == "ok"


def test_the_blocking_client_is_checked_too(behind_proxy: _Proxy) -> None:
    client = httpx.Client(timeout=5)
    guard_httpx_client(client, "http://meta.external.test/v1")
    with pytest.raises(httpx.ConnectError):
        client.get("http://meta.external.test/v1")
    assert behind_proxy.seen == []


@pytest.mark.parametrize("name", ["searxng", "crawl4ai"])
async def test_a_service_of_this_install_is_dialled_directly(behind_proxy: _Proxy, name: str) -> None:
    origin = _Server(lambda conn: (_head(conn), conn.sendall(_REPLY)))
    assert await _model_call(f"http://{name}:{origin.port}/search") == "ok"
    assert behind_proxy.seen == []
    origin.close()


@pytest.mark.parametrize("url", ["http://10.0.0.5:11434/v1", "http://model-server:8000/v1", "http://[fd00::5]:8000/v1"])
def test_a_local_model_server_is_not_sent_to_the_proxy(behind_proxy: _Proxy, url: str) -> None:
    client = guarded_async_client(url, timeout=5)
    assert client._transport_for_url(httpx.URL(url)) is client._transport
    copy = private_copy(client, url)
    assert copy is not client
    assert copy._transport_for_url(httpx.URL(url)) is copy._transport


def test_a_custom_bedrock_endpoint_is_checked_before_the_proxy(behind_proxy: _Proxy) -> None:
    client = boto3.client(
        "bedrock-runtime", region_name="us-east-1", endpoint_url="http://meta.external.test",
        aws_access_key_id="test", aws_secret_access_key="test",
    )
    guard_botocore_client(client, "http://meta.external.test")
    with pytest.raises(EndpointRefused):
        client.invoke_model(modelId="m", body=b"{}")
    assert behind_proxy.seen == []


# --- downloads ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("public_only", [True, False])
async def test_only_a_team_download_takes_the_proxy(monkeypatch: pytest.MonkeyPatch, public_only: bool) -> None:
    asked: dict = {}

    def session(**kwargs: object) -> None:
        asked.update(kwargs)
        raise RuntimeError("stop here")

    monkeypatch.setattr(address_guard, "create_guarded_session", session)
    with pytest.raises(Exception):  # noqa: B017
        async for _ in streaming.stream_content("http://files.external.test/a", public_only=public_only):
            pass
    assert asked["operator_proxy"] is (not public_only)


# --- every server variable of the shipped deployments ---------------------------------------------------


def _service_environments() -> list[dict[str, str]]:
    compose = REPO / "deployment" / "docker-compose"
    found = []
    for name, service in (("docker-compose.yml", "pipeshub-ai"), ("docker-compose.parsing.yml", "parsing")):
        entries = yaml.safe_load((compose / name).read_text())["services"][service]["environment"]
        pairs = dict(e.split("=", 1) for e in entries if "=" in e)
        for _ in range(3):  # nested ${A:-...${B:-x}...}
            pairs = {k: re.sub(r"\$\{\w+(?::?-([^${}]*))?\}", lambda m: m.group(1) or "", v) for k, v in pairs.items()}
        found.append(pairs)
    return found


def test_every_service_and_store_of_the_compose_install_is_exempt() -> None:
    checked = 0
    for service in _service_environments():
        env = {**service, "PIPESHUB_HTTP_PROXY": "http://proxy:3128"}
        exempt = settings(env)["NO_PROXY"].split(",")
        for name, value in env.items():
            if re.search(r"_(URL|URI|HOST|BACKEND|BROKERS|ENDPOINTS?)$", name):
                for host in _hosts_in(value):
                    if is_internal_name(host) and host != "0.0.0.0":
                        checked += 1
                        assert host in exempt, f"{name}={value}"
    assert checked > 10


def test_a_server_variable_nobody_listed_is_exempt_when_its_host_is_internal() -> None:
    exempt = settings({
        "PIPESHUB_HTTP_PROXY": "http://proxy:3128",
        "OTEL_EXPORTER_OTLP_ENDPOINT": "http://otel-collector:4318",
        "SOMETHING_NEW_URL": "http://10.1.2.3:80",
        "VENDOR_API_URL": "https://api.vendor.example",
    })["NO_PROXY"].split(",")
    assert {"otel-collector", "10.1.2.3"} <= set(exempt)
    assert "api.vendor.example" not in exempt


# --- the private CA -------------------------------------------------------------------------------------


def _count(path: str) -> int:
    return Path(path).read_text(errors="ignore").count("BEGIN CERTIFICATE")


def test_the_ca_is_added_to_the_public_roots(tmp_path: Path) -> None:
    ca = str(_certificates(tmp_path)[0])
    roots = ssl.get_default_verify_paths().cafile or certifi.where()
    out = settings({"PIPESHUB_CA_CERT_FILE": ca})
    assert _count(out["SSL_CERT_FILE"]) == _count(roots) + 1 > 10


def test_the_ca_is_added_to_a_bundle_already_set(tmp_path: Path) -> None:
    ca = _certificates(tmp_path)[0]
    (tmp_path / "other").mkdir()
    earlier = str(_certificates(tmp_path / "other")[0])
    env = {"PIPESHUB_CA_CERT_FILE": str(ca), "SSL_CERT_FILE": earlier, "NODE_EXTRA_CA_CERTS": earlier}
    out = settings(env)
    for name in ("SSL_CERT_FILE", "NODE_EXTRA_CA_CERTS", "REQUESTS_CA_BUNDLE"):
        assert _count(out[name]) == 2, name
    # A child process gets the result and changes nothing.
    assert settings({**env, **out}) == {}


def test_an_existing_bundle_alone_changes_nothing() -> None:
    assert settings({"SSL_CERT_FILE": "/some/bundle.pem"}) == {}


# --- proxy URLs and passwords ---------------------------------------------------------------------------


@pytest.mark.parametrize("env", [
    {"PIPESHUB_HTTPS_PROXY": "https://user:pw@proxy:3128"},
    {"PIPESHUB_HTTP_PROXY": "HTTPS://proxy:3128", "PIPESHUB_WEB_FETCH_VIA_PROXY": "true"},
])
def test_an_https_proxy_url_is_refused(env: dict[str, str]) -> None:
    with pytest.raises(ValueError, match="must be a proxy URL") as refused:
        settings(env)
    assert "pw" not in str(refused.value)


def test_a_refused_tunnel_does_not_put_the_password_in_the_error() -> None:
    refuse = _Server(lambda conn: (_head(conn), conn.sendall(
        b"HTTP/1.1 407 Proxy Authentication Required\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")))
    code = textwrap.dedent("""
        import app, asyncio, aiohttp

        async def main():
            try:
                async with aiohttp.ClientSession() as s, s.get("https://api.external.test/"):
                    pass
            except aiohttp.ClientHttpProxyError as e:
                print(e.status, repr(e).replace(chr(10), " "), repr(e.__context__ if not e.__suppress_context__ else None))

        asyncio.run(main())
    """)
    line = _run(code, {"PIPESHUB_HTTPS_PROXY": f"http://user:s3cr3t-pass@127.0.0.1:{refuse.port}"})
    assert line.startswith("407")
    assert "Proxy-Authorization" not in line
    assert base64.b64encode(b"user:s3cr3t-pass").decode() not in line
    refuse.close()


# --- one rule for every proxy variable ------------------------------------------------------------------

_CANARY = "c4n4ry-p4ss"
_PROXY_VARIABLES = ("PIPESHUB_HTTP_PROXY", "PIPESHUB_HTTPS_PROXY")


@pytest.mark.parametrize("name", _PROXY_VARIABLES)
@pytest.mark.parametrize("value", [
    f"svc:{_CANARY}@proxy.test:3128",
    f"socks5://svc:{_CANARY}@proxy.test:1080",
    f"https://svc:{_CANARY}@proxy.test:3128",
    f"http://svc:{_CANARY}@proxy.test",
    f"http://svc:{_CANARY}@proxy.test:0",
    f"http://svc:{_CANARY}@proxy.test:99999",
    f"http://svc:{_CANARY}@:3128",
    f"http://svc:{_CANARY}/x@proxy.test:3128",
    f"http://svc:{_CANARY}@proxy.test:3128 other",
    _CANARY,
    f"http://CORP\\svc:{_CANARY}@proxy.test:3128",
    f"http://svc:{_CANARY}\\x@proxy.test:3128",
    f"http://svc:{_CANARY}%zz@proxy.test:3128",
    f"http://svc:{_CANARY}%C3@proxy.test:3128",
    f"http://svc:{_CANARY}%E2%9C%93@proxy.test:3128",
    f"http://svc:{_CANARY}\u00e9@proxy.test:3128",
    f"http://svc:{_CANARY}@b@proxy.test:3128",
    f"http://svc:{_CANARY}@pr\u00f6xy.test:3128",
])
def test_a_proxy_value_that_is_not_an_http_url_stops_the_start(name: str, value: str) -> None:
    with pytest.raises(ValueError, match=f"^{name} must be a proxy URL") as refused:
        settings({name: value})
    error = refused.value
    shown = "".join(traceback.format_exception(type(error), error, error.__traceback__)) + repr(error)
    assert _CANARY not in shown


@pytest.mark.parametrize("value", [
    "http://proxy:3128", "http://proxy:3128/", "HTTP://proxy:80", "http://u:p%40ss@10.0.0.1:8080",
    "http://[fd00::1]:3128", "http://svc:a!$&'()*+,;=-._~%C3%A9@proxy_1.corp:3128",
])
def test_a_well_formed_proxy_url_is_accepted(value: str) -> None:
    assert settings({"PIPESHUB_HTTPS_PROXY": value})["HTTPS_PROXY"] == value


def test_the_start_stops_and_the_log_never_shows_the_value() -> None:
    done = subprocess.run(
        [sys.executable, "-c", "import app"], cwd=PYTHON_ROOT, capture_output=True, text=True, timeout=120,
        env={**_clean_env(), "PIPESHUB_HTTPS_PROXY": f"svc:{_CANARY}@proxy.test:3128"}, check=False,
    )
    assert done.returncode != 0
    assert "PIPESHUB_HTTPS_PROXY must be a proxy URL" in done.stderr
    assert _CANARY not in done.stdout + done.stderr


def test_the_products_own_variables_win_over_the_standard_ones() -> None:
    out = settings({
        "HTTP_PROXY": "http://injected:1", "HTTPS_PROXY": "injected:1", "http_proxy": "http://injected:1",
        "PIPESHUB_HTTP_PROXY": "http://ours:2", "PIPESHUB_HTTPS_PROXY": "http://ours:3",
        "NO_PROXY": "a.test", "no_proxy": "b.test", "PIPESHUB_NO_PROXY": "c.test",
    })
    assert out["HTTP_PROXY"] == out["http_proxy"] == "http://ours:2"
    assert out["HTTPS_PROXY"] == out["https_proxy"] == "http://ours:3"
    assert out["NO_PROXY"] == out["no_proxy"]
    assert {"a.test", "b.test", "c.test"} <= set(out["NO_PROXY"].split(","))


def test_no_part_of_a_store_password_becomes_an_excluded_host() -> None:
    exempt = settings({
        "PIPESHUB_HTTP_PROXY": "http://proxy:3128",
        "MONGO_URI": f"mongodb://svc:ab,{_CANARY},cd@m1.db:27017,m2.db:27017/x",
    })["NO_PROXY"].split(",")
    assert {"m1.db", "m2.db"} <= set(exempt)
    assert not any(_CANARY in host or host in ("svc", "ab") for host in exempt)


@pytest.mark.parametrize("name", ["NO_PROXY", "no_proxy", "PIPESHUB_NO_PROXY"])
def test_a_star_turns_the_proxy_off_for_every_client(proxy: _Proxy, name: str) -> None:
    origin = _Server(lambda conn: (_head(conn), conn.sendall(_REPLY)))
    # A name only the fake lookup knows, so a client that skips the proxy reaches the local origin.
    code = textwrap.dedent("""
        import socket
        real = socket.getaddrinfo
        socket.getaddrinfo = lambda host, *a, **k: real(
            "127.0.0.1" if host in ("api.external.test", b"api.external.test") else host, *a, **k)
        # httplib2 connects its socket by name.
        connect = socket.socket.connect
        socket.socket.connect = lambda self, to: connect(
            self, ("127.0.0.1", *to[1:]) if to[0] == "api.external.test" else to)
    """) + _CLIENTS
    calls = [(c, f"http://api.external.test:{origin.port}/x") for c in CLIENTS]
    env = {"PIPESHUB_HTTP_PROXY": proxy.url, name: "a.test,*"}
    assert json.loads(_run(code, env, json.dumps(calls))) == ["ok"] * len(CLIENTS)
    assert proxy.seen == []
    origin.close()


@pytest.mark.parametrize("status", [407, 500])
def test_no_client_shows_the_proxy_password(status: int) -> None:
    reply = f"HTTP/1.1 {status} No\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode()
    refusing = _Server(lambda conn: (_head(conn), conn.sendall(reply)))
    code = textwrap.dedent("""
        import app, asyncio, base64, logging, sys, traceback
        logging.basicConfig(level=logging.DEBUG)
        import aiohttp, httplib2, httpx, requests
        from app.sources.client.graphql.client import GraphQLClient

        shown = []

        def record(e):
            shown.extend([str(e), repr(e), repr(e.__context__), "".join(traceback.format_exception(e))])

        class Client(GraphQLClient):
            def get_auth_header(self):
                return None

        async def main():
            for url in ("http://api.external.test/x", "https://api.external.test/x", "ws://api.external.test/x"):
                try:
                    async with aiohttp.ClientSession() as s:
                        if url.startswith("ws:"):
                            await s.ws_connect(url)
                        else:
                            async with s.get(url) as r:
                                shown.append(repr(r.request_info))
                                r.raise_for_status()
                except Exception as e:
                    record(e)
            result = await Client("http://api.external.test/graphql").execute("query { a }")
            shown.append(repr(result) + str(result.message))

        asyncio.run(main())
        for get in (requests.get, httpx.get, httplib2.Http(timeout=5).request):
            for url in ("http://api.external.test/x", "https://api.external.test/x"):
                try:
                    r = get(url)
                    if hasattr(r, "raise_for_status"):
                        r.raise_for_status()
                except Exception as e:
                    record(e)
        print(" || ".join(shown).replace(chr(10), " "))
    """)
    password = "c4n4ry-p4ss"
    done = subprocess.run(
        [sys.executable, "-c", code], cwd=PYTHON_ROOT, capture_output=True, text=True, timeout=200, check=False,
        env={**_clean_env(), **{f"PIPESHUB_{s}_PROXY": f"http://svc:{password}@127.0.0.1:{refusing.port}"
                                for s in ("HTTP", "HTTPS")}},
    )
    assert done.returncode == 0, done.stderr[-2000:]
    everything = done.stdout + done.stderr
    assert str(status) in done.stdout
    for secret in (password, base64.b64encode(f"svc:{password}".encode()).decode()):
        assert secret not in everything, everything[max(everything.find(secret) - 300, 0):][:600]
    refusing.close()


# --- names for this server, and vendor addresses --------------------------------------------------------


@pytest.mark.parametrize("host", ["loop.external.test", "127.1", "0x7f.1"])
async def test_a_name_for_this_server_is_dialled_here_not_by_the_proxy(behind_proxy: _Proxy, host: str) -> None:
    origin = _Server(lambda conn: (_head(conn), conn.sendall(_REPLY)))
    assert await _model_call(f"http://{host}:{origin.port}/v1") == "ok"
    assert behind_proxy.seen == []
    origin.close()


def test_the_blocking_client_dials_this_server_itself(behind_proxy: _Proxy) -> None:
    origin = _Server(lambda conn: (_head(conn), conn.sendall(_REPLY)))
    url = f"http://loop.external.test:{origin.port}/v1"
    client = httpx.Client(timeout=5)
    guard_httpx_client(client, url)
    assert client.get(url).text == "ok"
    assert behind_proxy.seen == []
    origin.close()


@pytest.mark.parametrize("blocking", [False, True])
async def test_a_name_is_dialled_here_only_while_it_points_to_this_server(
    behind_proxy: _Proxy, monkeypatch: pytest.MonkeyPatch, blocking: bool,
) -> None:
    origin = _Server(lambda conn: (_head(conn), conn.sendall(_REPLY)))
    name = "moving.external.test"
    url = f"http://{name}:{origin.port}/v1"
    client = httpx.Client(timeout=5) if blocking else httpx.AsyncClient(timeout=5)
    guard_httpx_client(client, url)
    through_proxy = []
    for address in ("127.0.0.1", "93.184.216.34", "127.0.0.1", "93.184.216.34"):
        monkeypatch.setitem(MODEL_NAMES, name, address)
        response = client.get(url) if blocking else await client.get(url)
        assert response.text == "ok"
        through_proxy.append(len(behind_proxy.seen))
    assert through_proxy == [0, 1, 1, 2]
    if blocking:
        client.close()
    else:
        await client.aclose()
    origin.close()


@pytest.mark.parametrize("blocking", [False, True])
async def test_a_redirect_from_this_server_to_a_public_name_uses_the_proxy(
    behind_proxy: _Proxy, blocking: bool,
) -> None:
    away = "http://public.external.test/next"
    origin = _Server(lambda conn: (_head(conn), conn.sendall(
        f"HTTP/1.1 302 Found\r\nLocation: {away}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode())))
    url = f"http://loop.external.test:{origin.port}/v1"
    client = httpx.Client(timeout=5) if blocking else httpx.AsyncClient(timeout=5)
    guard_httpx_client(client, url)
    # A caller may still ask for redirects, request by request.
    if blocking:
        assert client.get(url, follow_redirects=True).text == "ok"
        client.close()
    else:
        assert (await client.get(url, follow_redirects=True)).text == "ok"
        await client.aclose()
    assert behind_proxy.seen == [_sent(away)]
    origin.close()


@pytest.mark.parametrize("blocking", [False, True])
async def test_a_route_for_this_server_never_dials_another_address(
    behind_proxy: _Proxy, monkeypatch: pytest.MonkeyPatch, blocking: bool,
) -> None:
    # The name moves between the check and the dial: the route was taken for this server only.
    answers = iter(["127.0.0.1"])
    lookup = socket.getaddrinfo

    def moving(host, port, *args, **kwargs):  # noqa: ANN202
        if (host.decode() if isinstance(host, bytes) else host) == "moving.test":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (next(answers, "93.184.216.34"), port or 0))]
        return lookup(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", moving)
    dialled: list[str] = []
    connect = socket.socket.connect

    def note(sock, address):  # noqa: ANN202
        dialled.append(address[0])
        return connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", note)
    url = "http://moving.test:1/v1"
    if blocking:
        client = httpx.Client(timeout=2)
        guard_httpx_client(client, url)
        with pytest.raises(httpx.ConnectError, match="no longer points to this server"):
            client.get(url)
    else:
        async with guarded_async_client(url, timeout=2) as client:
            with pytest.raises(httpx.ConnectError, match="no longer points to this server"):
                await client.get(url)
    assert "93.184.216.34" not in dialled
    assert behind_proxy.seen == []


def test_a_requests_route_is_not_changed_by_another_request(
    behind_proxy: _Proxy, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # One thread's request sees the name point here; before httpx picks its transport, another
    # thread's request sees it point away. Each keeps the route its own check chose.
    here = _Server(lambda conn: (_head(conn), conn.sendall(_REPLY)))
    lookup = socket.getaddrinfo

    def moving(host, port, *args, **kwargs):  # noqa: ANN202
        if (host.decode() if isinstance(host, bytes) else host) == "moving.test":
            # Away only while the second request is made.
            address = "93.184.216.34" if checked.is_set() and not other_done.is_set() else "127.0.0.1"
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port or 0))]
        return lookup(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", moving)
    url = f"http://moving.test:{here.port}/v1"
    client = httpx.Client(timeout=5)
    guard_httpx_client(client, url)
    checked, other_done = threading.Event(), threading.Event()

    def pause(request: httpx.Request) -> None:
        if threading.current_thread().name == "first":
            checked.set()
            assert other_done.wait(5)

    client.event_hooks = {"request": [*client.event_hooks["request"], pause]}
    got: list[str] = []
    first = threading.Thread(target=lambda: got.append(client.get(url).text), name="first")
    first.start()
    assert checked.wait(5)
    assert client.get(url).text == "ok"  # through the proxy
    other_done.set()
    first.join(10)
    here.close()
    assert got == ["ok"]
    assert behind_proxy.seen == [_sent(url)], "only the request that saw another address used the proxy"


def test_bedrock_does_not_hand_this_server_to_the_proxy(behind_proxy: _Proxy) -> None:
    client = boto3.client(
        "bedrock-runtime", region_name="us-east-1", endpoint_url="http://loop.external.test",
        aws_access_key_id="test", aws_secret_access_key="test",
    )
    guard_botocore_client(client, "http://loop.external.test")
    with pytest.raises(EndpointRefused, match="PIPESHUB_NO_PROXY"):
        client.invoke_model(modelId="m", body=b"{}")
    assert behind_proxy.seen == []


async def test_an_empty_endpoint_is_a_vendors_own_address(behind_proxy: _Proxy) -> None:
    async with guarded_async_client("", timeout=5) as client:
        assert (await client.get("http://vendor.external.test/v1")).text == "ok"


def test_bedrock_with_an_empty_endpoint_leaves_the_lookup_to_the_proxy(behind_proxy: _Proxy) -> None:
    client = boto3.client(
        "bedrock-runtime", region_name="us-east-1", endpoint_url="http://unlisted.external.test",
        aws_access_key_id="test", aws_secret_access_key="test",
    )
    guard_botocore_client(client, "")
    client.invoke_model(modelId="m", body=b"{}")
    assert behind_proxy.seen


@pytest.fixture
def hanging_dns(behind_proxy: _Proxy, monkeypatch: pytest.MonkeyPatch):  # noqa: ANN201
    """Lookups of *.slow.test do not answer until the test is over; the fixture lists the names asked for."""
    release, lookup = threading.Event(), socket.getaddrinfo
    behind_proxy.hung = []

    def hang(host, *args, **kwargs):  # noqa: ANN202
        name = host.decode() if isinstance(host, bytes) else str(host)
        if name.endswith(".slow.test"):
            behind_proxy.hung.append(name)
            release.wait(20)
        return lookup(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", hang)
    yield behind_proxy
    release.set()


@pytest.mark.parametrize("listed", [False, True])
@pytest.mark.parametrize("blocking", [False, True])
async def test_a_hanging_lookup_counts_as_no_answer_after_the_connect_timeout(
    hanging_dns: _Proxy, monkeypatch: pytest.MonkeyPatch, blocking: bool, listed: bool,
) -> None:
    url = "http://model.slow.test/v1"
    if listed:
        monkeypatch.setenv("PIPESHUB_PROXY_ALLOWED_HOSTS", "model.slow.test")
    started = time.monotonic()
    try:
        if blocking:
            client = httpx.Client(timeout=0.5)
            guard_httpx_client(client, url)
            answer = client.get(url).text
        else:
            async with guarded_async_client(url, timeout=0.5) as client:
                answer = (await client.get(url)).text
    except httpx.ConnectError as e:
        answer = f"error: {e}"
    # wall-clock-ok: the lookup hangs for 20 s, the connect timeout is 0.5 s
    assert time.monotonic() - started < 10
    assert answer == "ok" if listed else "can't be looked up" in answer
    assert hanging_dns.seen == ([f"GET {url} HTTP/1.1"] if listed else [])


@pytest.mark.parametrize("blocking", [False, True])
async def test_the_time_spent_looking_a_name_up_comes_off_the_connect_timeout(
    hanging_dns: _Proxy, monkeypatch: pytest.MonkeyPatch, blocking: bool,
) -> None:
    url = "http://model.slow.test/v1"
    monkeypatch.setenv("PIPESHUB_PROXY_ALLOWED_HOSTS", "model.slow.test")
    left: list[float] = []

    def note(request: httpx.Request) -> None:
        left.append(request.extensions["timeout"]["connect"])

    async def note_async(request: httpx.Request) -> None:
        note(request)

    budgets: list[float] = []
    lookup_within, move_on_after = model_egress._lookup_within, model_egress.anyio.move_on_after
    monkeypatch.setattr(model_egress, "_lookup_within", lambda host, s: (budgets.append(s), lookup_within(host, s))[1])
    monkeypatch.setattr(model_egress.anyio, "move_on_after", lambda s, **kw: (budgets.append(s), move_on_after(s, **kw))[1])
    started = time.monotonic()
    if blocking:
        client = httpx.Client(timeout=1)
        guard_httpx_client(client, url)
        client.event_hooks = {"request": [*client.event_hooks["request"], note]}
        assert client.get(url).text == "ok"
    else:
        async with guarded_async_client(url, timeout=1) as client:
            client.event_hooks = {"request": [*client.event_hooks["request"], note_async]}
            assert (await client.get(url)).text == "ok"
    waited = time.monotonic() - started
    assert budgets[0] == 0.5, "the lookup gets half the connect timeout, the connection the rest"
    assert 0 < left[0] <= 0.5
    assert waited >= 0.4, "the lookup was not given its share"  # wall-clock-ok: a lower bound on a 0.5 s wait


def test_requests_waiting_on_one_hanging_name_share_one_lookup(hanging_dns: _Proxy) -> None:
    client = httpx.Client(timeout=0.2)
    guard_httpx_client(client, "http://shared.slow.test/v1")
    for _ in range(5):
        with pytest.raises(httpx.ConnectError):
            client.get("http://shared.slow.test/v1")
    assert hanging_dns.hung == ["shared.slow.test"]


def test_lookups_of_many_hanging_names_are_bounded(hanging_dns: _Proxy, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(model_egress, "_MAX_PENDING_LOOKUPS", 2, raising=False)
    # A lookup an earlier test left hanging counts too.
    monkeypatch.setattr(model_egress, "_pending_lookups", {})
    for number in range(5):
        url = f"http://many{number}.slow.test/v1"
        client = httpx.Client(timeout=0.2)
        guard_httpx_client(client, url)
        with pytest.raises(httpx.ConnectError, match="can't be looked up"):
            client.get(url)
    assert hanging_dns.hung == ["many0.slow.test", "many1.slow.test"]
    assert hanging_dns.seen == []


def test_a_lookup_thread_that_cannot_start_does_not_break_later_requests(
    behind_proxy: _Proxy, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = httpx.Client(timeout=5)
    guard_httpx_client(client, "http://no-thread.test/v1")

    def no_thread(_self: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    with monkeypatch.context() as full:
        full.setattr(threading.Thread, "start", no_thread)
        with pytest.raises(RuntimeError, match="can't start new thread"):
            client.get("http://no-thread.test/v1")
    with pytest.raises(httpx.ConnectError, match="can't be looked up"):
        client.get("http://no-thread.test/v1")


def test_bedrock_does_not_wait_for_a_hanging_lookup(hanging_dns: _Proxy) -> None:
    url = "http://model.slow.test"
    client = boto3.client(
        "bedrock-runtime", region_name="us-east-1", endpoint_url=url,
        aws_access_key_id="test", aws_secret_access_key="test", config=Config(connect_timeout=0.5),
    )
    guard_botocore_client(client, url)
    started = time.monotonic()
    with pytest.raises(EndpointRefused, match="can't be looked up"):
        client.invoke_model(modelId="m", body=b"{}")
    # wall-clock-ok: the lookup hangs for 20 s, the connect timeout is 0.5 s
    assert time.monotonic() - started < 10
    assert hanging_dns.seen == []


# --- cloud credential lookups ---------------------------------------------------------------------------

_METADATA_URLS = (
    "http://169.254.169.254/latest/api/token", "http://[fd00:ec2::254]/latest/api/token",
    "http://169.254.170.2/v2/credentials", "http://169.254.170.23/v1/credentials",
    "http://[fd00:ec2::23]/v1/credentials", "http://metadata.google.internal/computeMetadata/v1/",
    "http://[fd20:ce::254]/computeMetadata/v1/", "http://100.100.100.200/latest/meta-data/",
    "http://metadata.goog/computeMetadata/v1/", "http://metadata.google.internal./computeMetadata/v1/",
    "http://metadata.goog./computeMetadata/v1/",
)


@pytest.mark.parametrize("env", [
    {"PIPESHUB_HTTP_PROXY": "http://proxy.test:3128"},
    {"PIPESHUB_HTTPS_PROXY": "http://proxy.test:3128", "HTTP_PROXY": "http://other.test:3128"},
    {"PIPESHUB_HTTP_PROXY": "http://proxy.test:3128", "HTTPS_PROXY": "proxy.test:1080"},  # a standard one, completed
])
def test_no_client_asks_the_proxy_for_cloud_credentials(env: dict[str, str]) -> None:
    code = textwrap.dedent("""
        import app, json, sys
        import httpx, requests
        from aiohttp.helpers import get_env_proxy_for_url
        from botocore.httpsession import URLLib3Session
        from botocore.utils import get_environ_proxies
        from yarl import URL

        def proxied(url):
            found = []
            session = URLLib3Session(proxies=get_environ_proxies(url))
            if session._proxy_config.proxy_url_for(url):
                found.append("botocore")
            if requests.utils.get_environ_proxies(url).get("http"):
                found.append("requests")
            with httpx.Client() as client:
                if client._transport_for_url(httpx.URL(url)) is not client._transport:
                    found.append("httpx")
            try:
                get_env_proxy_for_url(URL(url))
                found.append("aiohttp")
            except LookupError:
                pass
            return found

        print(json.dumps({u: p for u in json.loads(sys.argv[1]) if (p := proxied(u))}))
    """)
    assert json.loads(_run(code, env, json.dumps(_METADATA_URLS))) == {}


# --- NO_PROXY as operators write it ---------------------------------------------------------------------


@pytest.mark.parametrize("entry", [
    "*.corp.test", "wiki.corp.test.", "WIKI.Corp.Test", "corp.test", ".corp.test", "a.test wiki.corp.test",
])
def test_every_client_reads_an_exclusion_the_same_way(proxy: _Proxy, entry: str) -> None:
    code = textwrap.dedent("""
        import app, json, urllib.request
        import httpx, requests, httplib2
        from aiohttp.helpers import get_env_proxy_for_url
        from botocore.utils import get_environ_proxies
        from yarl import URL

        url, found = "http://wiki.corp.test/x", []
        if get_environ_proxies(url): found.append("botocore")
        if requests.utils.get_environ_proxies(url).get("http"): found.append("requests")
        with httpx.Client() as client:
            if client._transport_for_url(httpx.URL(url)) is not client._transport: found.append("httpx")
        try:
            get_env_proxy_for_url(URL(url)); found.append("aiohttp")
        except LookupError:
            pass
        info = httplib2.proxy_info_from_environment("http")
        if info and info.applies_to("wiki.corp.test"): found.append("httplib2")
        print(json.dumps(found))
    """)
    assert json.loads(_run(code, {"PIPESHUB_HTTP_PROXY": proxy.url, "NO_PROXY": entry})) == []


@pytest.mark.parametrize("entry", ["10.0.0.0/8", "wiki.corp.test:8080", "10.*"])
def test_an_exclusion_that_cannot_work_everywhere_is_warned_about(entry: str, caplog) -> None:
    settings({"PIPESHUB_HTTP_PROXY": "http://proxy:3128", "NO_PROXY": entry})
    logged_line(caplog.records, logging.WARNING, "NO_PROXY", entry)


# --- operators' own CA bundles --------------------------------------------------------------------------


def test_a_librarys_own_ca_bundle_keeps_what_it_trusts(tmp_path: Path) -> None:
    ca, _, _ = _certificates(tmp_path)
    (tmp_path / "other").mkdir()
    other, _, _ = _certificates(tmp_path / "other")
    out = settings({"PIPESHUB_CA_CERT_FILE": str(ca), "REQUESTS_CA_BUNDLE": str(other)})
    merged = Path(out["REQUESTS_CA_BUNDLE"]).read_text()
    assert ca.read_text().strip() in merged and other.read_text().strip() in merged
    assert out["CURL_CA_BUNDLE"] == out["SSL_CERT_FILE"]
    # A second process start changes nothing more.
    assert "REQUESTS_CA_BUNDLE" not in settings({"PIPESHUB_CA_CERT_FILE": str(ca), **out})


def test_requests_keeps_what_curls_variable_made_it_trust(tmp_path: Path) -> None:
    """requests reads CURL_CA_BUNDLE only while REQUESTS_CA_BUNDLE, which gets set here, is not."""
    ca, _, _ = _certificates(tmp_path)
    (tmp_path / "curl").mkdir()
    curls, _, _ = _certificates(tmp_path / "curl")
    out = settings({"PIPESHUB_CA_CERT_FILE": str(ca), "CURL_CA_BUNDLE": str(curls)})
    for name in ("REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"):
        merged = Path(out[name]).read_text()
        assert ca.read_text().strip() in merged and curls.read_text().strip() in merged, name


def test_an_unreadable_curl_bundle_is_reported_under_its_own_name_only(tmp_path: Path, caplog) -> None:
    ca, _, _ = _certificates(tmp_path)
    out = settings({"PIPESHUB_CA_CERT_FILE": str(ca), "CURL_CA_BUNDLE": str(tmp_path)})
    assert out["REQUESTS_CA_BUNDLE"] == out["CURL_CA_BUNDLE"] == out["SSL_CERT_FILE"]
    logged_line(caplog.records, logging.WARNING, "CURL_CA_BUNDLE")
    assert_not_logged(caplog.records, "REQUESTS_CA_BUNDLE")


def test_an_unreadable_library_bundle_does_not_stop_the_start(tmp_path: Path, caplog) -> None:
    ca, _, _ = _certificates(tmp_path)
    out = settings({"PIPESHUB_CA_CERT_FILE": str(ca), "REQUESTS_CA_BUNDLE": str(tmp_path)})
    assert out["REQUESTS_CA_BUNDLE"] == out["SSL_CERT_FILE"]
    logged_line(caplog.records, logging.WARNING, "REQUESTS_CA_BUNDLE")


def test_each_product_variable_wins_over_its_own_standard_variable_only() -> None:
    out = settings({"PIPESHUB_HTTPS_PROXY": "http://ours:3128", "HTTP_PROXY": "http://injected:1",
                    "HTTPS_PROXY": "http://injected:1"})
    assert out["HTTPS_PROXY"] == "http://ours:3128"
    assert out["http_proxy"] == "http://injected:1"
    assert "HTTP_PROXY" not in out  # left as injected


# --- which proxy each client takes ----------------------------------------------------------------------

# Run with and without the app package. PySocks is hidden where the app is not imported: it arrived with
# this module, and without it is how an install ran before.
_ROUTES = """
    import json, os, sys
    if sys.argv[1] == "before":
        sys.modules["socks"] = None
    else:
        import app
    import asyncio, aiohttp, httplib2, httpx, requests
    from aiohttp.helpers import get_env_proxy_for_url
    from botocore.httpsession import URLLib3Session
    from botocore.utils import get_environ_proxies
    from requests.utils import select_proxy
    from yarl import URL

    def attempt(find):
        try:
            return find() or "direct"
        except LookupError:
            return "direct"
        except Exception as e:
            return "error: " + type(e).__name__

    def by_httpx(url):
        with httpx.Client() as client:
            transport = client._transport_for_url(httpx.URL(url))
            if transport is client._transport:
                return None
            origin = transport._pool._proxy_url
            return f"{origin.host.decode()}:{origin.port or 80}"

    def by_requests(url):
        proxy = select_proxy(url, requests.utils.get_environ_proxies(url))
        if proxy:
            requests.adapters.HTTPAdapter().proxy_manager_for(requests.utils.prepend_scheme_if_needed(proxy, "http"))
        return proxy

    def by_aiohttp(url):
        async def find():
            async with aiohttp.ClientSession() as session:
                if not session.trust_env:
                    return None
                proxy = get_env_proxy_for_url(URL(url))[0]
                return f"{proxy.host}:{proxy.port}"
        return asyncio.run(find())

    def by_httplib2(url):
        scheme, host = url.split("://")[0], url.split("/")[2]
        info = httplib2.proxy_info_from_environment(scheme)
        if not info or not info.applies_to(host):
            return None
        if httplib2.socks is None:  # fails for http, connects directly for https
            return "unsupported"
        return f"{info.proxy_host}:{info.proxy_port}"

    urls = ["http://api.external.test/x", "https://api.external.test/x"]
    routes = {
        "httpx": [attempt(lambda: by_httpx(u)) for u in urls],
        "requests": [attempt(lambda: by_requests(u)) for u in urls],
        "botocore": [attempt(lambda: URLLib3Session(
            proxies=get_environ_proxies(u))._proxy_config.proxy_url_for(u)) for u in urls],
        "aiohttp": [attempt(lambda: by_aiohttp(u)) for u in urls],
        "httplib2": [attempt(lambda: by_httplib2(u)) for u in urls],
    }
    extra = {"environment": {k: v for k, v in os.environ.items() if "proxy" in k.lower()}}
    if sys.argv[1] == "after":
        from app.connectors.sources.web.address_guard import create_guarded_session
        from app.utils.model_egress import guarded_async_client

        async def guarded():
            async with create_guarded_session(allow_private=True, operator_proxy=True) as session, \
                    guarded_async_client(urls[0], timeout=1) as model:
                return [session.trust_env, len(model.event_hooks["request"])]

        extra["guarded"] = attempt(lambda: asyncio.run(guarded()))
    print(json.dumps([routes, extra]))
"""


def _routes(mode: str, env: dict[str, str]) -> tuple[dict[str, list[str]], dict]:
    routes, extra = json.loads(_run(textwrap.dedent(_ROUTES), env, mode))
    return routes, extra


_STANDARD_CASES = {
    "host": "proxy.test", "host-port": "proxy.test:3128", "url-no-port": "http://proxy.test",
    "url": "http://proxy.test:3128", "https": "https://proxy.test:3128", "socks": "socks5://proxy.test:1080",
    "path": "http://proxy.test:3128/path", "bad-character": "http://u:a^b@proxy.test:3128",
    "garbage": "not a proxy", "none": "none", "false": "false",
}
_OURS = "http://ours.test:3128"


@pytest.mark.parametrize("case", [*_STANDARD_CASES, "cases-differ", "all-proxy"])
def test_routes_with_standard_variables_only_are_as_before_and_ours_take_them_over(case: str) -> None:
    if case == "cases-differ":
        standard = {"HTTP_PROXY": "http://upper.test:1", "http_proxy": "http://lower.test:2",
                    "HTTPS_PROXY": "http://upper.test:1", "https_proxy": "http://lower.test:2"}
    elif case == "all-proxy":
        standard = {"ALL_PROXY": "socks5://proxy.test:1080"}
    else:
        standard = {"HTTP_PROXY": _STANDARD_CASES[case], "HTTPS_PROXY": _STANDARD_CASES[case]}

    # Standard variables only: the same routes, the same environment, nothing added.
    routes, extra = _routes("after", standard)
    before, before_extra = _routes("before", standard)
    assert routes == before
    assert extra["environment"] == before_extra["environment"]
    # httpx cannot build a client at all with a SOCKS proxy, as before.
    assert extra["guarded"] == ([False, 0] if case not in ("socks", "all-proxy") else "error: ImportError")

    # One product variable beside them: https goes to it from every client, and plain http takes the
    # standard value only when that is usable.
    usable = {"host": "proxy.test:80", "host-port": "proxy.test:3128", "url-no-port": "proxy.test:80",
              "url": "proxy.test:3128", "cases-differ": "lower.test:2"}.get(case)
    if usable is None and case not in ("none", "false"):
        # It names a proxy for plain http that not every client can use: going direct would drop it.
        with pytest.raises(ValueError, match="PIPESHUB_HTTP_PROXY is not set"):
            settings({**standard, "PIPESHUB_HTTPS_PROXY": _OURS})
        routes, extra = {}, {"guarded": [True]}
    else:
        routes, extra = _routes("after", {**standard, "PIPESHUB_HTTPS_PROXY": _OURS})
    for client, (http, https) in routes.items():
        assert "ours.test:3128" in https, client
        assert (usable in http) if usable else http == "direct", (client, http)
    assert extra["guarded"][0] is True

    # Both product variables: the standard ones no longer matter.
    routes, _ = _routes("after", {**standard, "PIPESHUB_HTTP_PROXY": _OURS, "PIPESHUB_HTTPS_PROXY": _OURS})
    assert all("ours.test:3128" in route for pair in routes.values() for route in pair), routes


@pytest.mark.parametrize("case", [c for c in _STANDARD_CASES if c != "url"])
def test_a_product_variable_takes_only_a_complete_http_url(case: str) -> None:
    with pytest.raises(ValueError, match="^PIPESHUB_HTTPS_PROXY must be a proxy URL"):
        settings({"PIPESHUB_HTTPS_PROXY": _STANDARD_CASES[case]})


@pytest.mark.parametrize(("env", "names", "expected"), [
    ({"HTTPS_PROXY": "http://svc:pw@proxy.test:3128"}, "HTTPS_PROXY", ""),
    ({"HTTP_PROXY": "http://proxy.test:3128"}, "HTTP_PROXY", "add 169.254.169.254 to NO_PROXY"),
    ({"HTTP_PROXY": "http://p.test:1", "PIPESHUB_NO_PROXY": "a.test"}, "HTTP_PROXY", "PIPESHUB_NO_PROXY is not"),
])
def test_one_line_says_what_does_not_use_a_standard_proxy(env: dict[str, str], names: str, expected: str) -> None:
    done = subprocess.run(
        [sys.executable, "-c", "import app"], cwd=PYTHON_ROOT, capture_output=True, text=True, timeout=120,
        env={**_clean_env(), **env}, check=True,
    )
    lines = [line for line in done.stderr.splitlines() if "PROXY" in line]
    assert len(lines) == 1, done.stderr
    assert lines[0].count("PIPESHUB_HTTPS_PROXY") == 1 and names in lines[0] and expected in lines[0]
    assert "proxy.test" not in lines[0] and "svc:pw" not in lines[0]


def test_an_ignored_standard_value_is_cleared_and_named(caplog) -> None:
    both = {"PIPESHUB_HTTP_PROXY": _OURS, "PIPESHUB_HTTPS_PROXY": _OURS}
    out = settings({**both, "ALL_PROXY": f"socks5://svc:{_CANARY}@o.test:1"})
    assert out["ALL_PROXY"] == out["all_proxy"] == ""
    logged_line(caplog.records, logging.WARNING, "ALL_PROXY is ignored")
    assert_not_logged(caplog.records, _CANARY)


@pytest.mark.parametrize(("ours", "theirs", "missing"), [
    ("PIPESHUB_HTTP_PROXY", "HTTPS_PROXY", "PIPESHUB_HTTPS_PROXY"),
    ("PIPESHUB_HTTPS_PROXY", "http_proxy", "PIPESHUB_HTTP_PROXY"),
    ("PIPESHUB_HTTP_PROXY", "ALL_PROXY", "PIPESHUB_HTTPS_PROXY"),
])
@pytest.mark.parametrize("value", [f"https://svc:{_CANARY}@o.test:1", f"socks5://svc:{_CANARY}@o.test:1", "squid"])
def test_a_product_variable_for_one_scheme_does_not_drop_the_other_schemes_proxy(
    ours: str, theirs: str, missing: str, value: str,
) -> None:
    with pytest.raises(ValueError, match=f"{missing} is not set") as refused:
        settings({ours: _OURS, theirs: value})
    assert theirs in str(refused.value) and _CANARY not in str(refused.value)


def test_an_unused_all_proxy_is_ignored_when_each_scheme_has_a_proxy() -> None:
    out = settings({"PIPESHUB_HTTPS_PROXY": _OURS, "HTTP_PROXY": "http://o.test:1", "ALL_PROXY": "socks5://o.test:1"})
    assert out["ALL_PROXY"] == ""


@pytest.mark.parametrize("with_ca", [False, True])
def test_applying_the_settings_to_their_own_result_changes_nothing(tmp_path: Path, with_ca: bool) -> None:
    # The start script or launcher applies them, and every Python process applies them again.
    url = "http://p.test:3128"
    choices = {
        "PIPESHUB_HTTP_PROXY": [None, url, "  "],
        "PIPESHUB_HTTPS_PROXY": [None, url],
        "HTTP_PROXY": [None, "", "other.test:3128", "none", "false"],
        "https_proxy": [None, "http://s.test", "none"],
        "ALL_PROXY": [None, "all.test:1", "none", "socks5://s.test:1"],
        "NO_PROXY": [None, "a.corp.test, *.b.test, [::1], c.test:80, host.docker.internal, münchen.test, d.test."],
    }
    base = {"PG_CORE_URL": "postgresql://u:p@pg.db.internal./app", "QDRANT_HOST": "qdrant",
            "MONGO_URI": "mongodb://DB.münchen.test:27017"}
    if with_ca:
        base["PIPESHUB_CA_CERT_FILE"] = str(_certificates(tmp_path)[0])
    changed, applied = [], 0
    for values in itertools.product(*choices.values()):
        env = {**base, **{k: v for k, v in zip(choices, values, strict=True) if v is not None}}
        try:
            # Only what the start script and the launcher pass on reaches the next process.
            env.update({k: v for k, v in settings(env).items() if k in _EXPORTED})
        except ValueError:
            continue  # the start stops
        applied += 1
        if again := settings(env):
            changed.append((values, again))
    assert applied > 200
    assert not changed, f"{len(changed)} of {applied}: {changed[:2]}"


def test_a_non_ascii_exemption_names_the_host_that_clients_look_up(caplog: pytest.LogCaptureFixture) -> None:
    # Clients encode names with IDNA 2008, where straße.test and strasse.test are different domains.
    out = settings({"PIPESHUB_HTTPS_PROXY": _OURS, "PIPESHUB_NO_PROXY": "straße.test, *.bücher.test, ☃.test"})
    entries = out["NO_PROXY"].split(",")
    assert "xn--strae-oqa.test" in entries
    assert "strasse.test" not in entries
    assert ".xn--bcher-kva.test" in entries
    assert not any("n3h" in entry or "☃" in entry for entry in entries)
    logged_line(caplog.records, logging.WARNING, "PIPESHUB_NO_PROXY: entry 3 is left out")


@pytest.mark.parametrize("path", ["missing.pem", "."])
def test_an_unreadable_ca_file_names_the_variable_not_the_path(tmp_path: Path, path: str) -> None:
    value = str(tmp_path / "secret-folder" / path)
    with pytest.raises(ValueError, match="PIPESHUB_CA_CERT_FILE") as error:
        settings({"PIPESHUB_CA_CERT_FILE": value})
    assert "secret-folder" not in "".join(traceback.format_exception(error.value))


@pytest.mark.parametrize("word", ["none", "direct"])
def test_a_cleared_scheme_is_served_the_same_in_every_process(word: str) -> None:
    env = {"PIPESHUB_HTTPS_PROXY": _OURS, "HTTP_PROXY": word, "ALL_PROXY": "other.test:3128"}
    first = settings(env)
    # Each Python process applies the settings again to what the first pass exported.
    env.update(first)
    env.update(settings(env))
    assert first["HTTP_PROXY"] == env["HTTP_PROXY"] == "http://other.test:3128"


@pytest.mark.parametrize("spelling", ["ALL_PROXY", "all_proxy"])
def test_all_proxy_serves_the_scheme_nothing_else_covers(spelling: str) -> None:
    # Node and aiohttp do not read ALL_PROXY, so the schemes it serves are named for them.
    out = settings({"PIPESHUB_HTTPS_PROXY": _OURS, spelling: "other.test:3128"})
    assert out["HTTP_PROXY"] == out["http_proxy"] == "http://other.test:3128"
    assert out["HTTPS_PROXY"] == _OURS
    kept = settings({"PIPESHUB_HTTPS_PROXY": _OURS, "HTTP_PROXY": "http://o.test:1", spelling: "other.test:3128"})
    assert kept.get("HTTP_PROXY", "http://o.test:1") == "http://o.test:1"


@pytest.mark.parametrize("raw", [
    f"http://u:{_CANARY},x@h.test:1", f"http://u:{_CANARY} x@h.test:1", f"u:1234,{_CANARY}@h.test:1",
    f"http://{_CANARY}:1234",
])
def test_an_excluded_entry_from_a_pasted_url_is_named_by_position_only(raw: str, caplog) -> None:
    settings({"PIPESHUB_HTTP_PROXY": _OURS, "NO_PROXY": raw})
    last = len(raw.replace(" ", ",").split(","))
    logged_line(caplog.records, logging.WARNING, "NO_PROXY: entry", f" {last}")  # by position
    assert_not_logged(caplog.records, _CANARY, "1234")


def test_the_ca_bundle_is_written_without_a_writable_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ca, _, _ = _certificates(tmp_path)
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))

    def no_tmp() -> str:
        raise FileNotFoundError("No usable temporary directory")

    monkeypatch.setattr(tempfile, "gettempdir", no_tmp)
    out = settings({"PIPESHUB_CA_CERT_FILE": str(ca)})
    assert Path(out["SSL_CERT_FILE"]).parent == tmp_path / "home"


@pytest.mark.parametrize("url", ["http://[fd00:ec2::254]/latest", "http://[fd00:ec2::23]/v1/credentials"])
def test_botocore_sends_an_ipv6_metadata_request_past_the_proxy(url: str) -> None:
    # Through URLLib3Session.send, so that a botocore that stops asking the patched method is noticed.
    code = textwrap.dedent("""
        import app, json, sys
        from botocore.awsrequest import AWSRequest
        from botocore.httpsession import URLLib3Session
        from botocore.utils import get_environ_proxies
        from urllib3.util import connection

        dialled = []

        def record(address, *args, **kwargs):
            dialled.append(address[0])
            raise OSError("not connecting")

        connection.create_connection = record
        try:
            URLLib3Session(proxies=get_environ_proxies(sys.argv[1]), timeout=1).send(
                AWSRequest(method="GET", url=sys.argv[1]).prepare())
        except Exception:
            pass
        print(json.dumps(dialled))
    """)
    dialled = json.loads(_run(code, {"PIPESHUB_HTTP_PROXY": "http://127.0.0.1:9"}, url))
    assert dialled and "127.0.0.1" not in dialled


@pytest.mark.parametrize("name", ["PIPESHUB_NO_PROXY", "NO_PROXY", "no_proxy"])
@pytest.mark.parametrize("raw", [
    f"http://u:{_CANARY},x@h.test:1", f"u:{_CANARY},x@h.test:1", f"u:{_CANARY}/x h.test",
])
def test_a_pasted_url_never_reaches_a_client(name: str, raw: str, caplog) -> None:
    out = settings({"PIPESHUB_HTTP_PROXY": _OURS, name: f"a.test,{raw},10.0.0.0/8,fd00::/8,b.test:80,::1"})
    entries = out["NO_PROXY"].split(",")
    assert {"a.test", "10.0.0.0/8", "b.test:80", "::1"} <= set(entries)
    assert "fd00::/8" not in entries, "httpx cannot build a client with it"
    assert not any(_CANARY in e or "@" in e or "://" in e for e in entries)
    logged_line(caplog.records, logging.WARNING, f"{name}: entry 2")
    assert_not_logged(caplog.records, _CANARY)


@pytest.mark.parametrize("entry", [
    "fd00::/8", "::/0", "::1/128", "[::1]:8080", "[fd00::1]:443", "[::1]/128", "münchen.test", ".münchen.test",
    "[::1]", "fd00::1", "10.0.0.0/8", "b.test:80", "*.corp.test", "fe80::1%eth0",
])
def test_httpx_can_build_a_client_from_every_exported_exclusion(entry: str, monkeypatch: pytest.MonkeyPatch) -> None:
    out = settings({"PIPESHUB_HTTP_PROXY": _OURS, "PIPESHUB_NO_PROXY": entry})
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.setenv("HTTP_PROXY", _OURS)
    monkeypatch.setenv("NO_PROXY", out["NO_PROXY"])
    httpx.Client().close()


def test_a_non_ascii_exclusion_is_kept_in_the_form_clients_read() -> None:
    entries = settings({"PIPESHUB_HTTP_PROXY": _OURS, "PIPESHUB_NO_PROXY": "münchen.test"})["NO_PROXY"].split(",")
    assert {"xn--mnchen-3ya.test", ".xn--mnchen-3ya.test"} <= set(entries)


@pytest.mark.parametrize("raw", [f"http://u:{_CANARY},x@h.test:1", f"u:{_CANARY},x@h.test:1"])
def test_every_client_still_works_with_a_url_pasted_into_no_proxy(proxy: _Proxy, raw: str) -> None:
    env = {"PIPESHUB_HTTP_PROXY": proxy.url, "PIPESHUB_NO_PROXY": raw}
    calls = [(c, "http://api.external.test/out") for c in ("aiohttp", "httpx", "requests")]
    assert _get(env, calls) == ["ok"] * 3
