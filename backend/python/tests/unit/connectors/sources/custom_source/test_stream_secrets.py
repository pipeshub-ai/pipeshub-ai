"""The forms a secret takes in a pushed item, what must stay whole, and how much work the scan may take."""

import asyncio
import json
import subprocess
import threading
import time
import tracemalloc

import pytest
from fastapi import HTTPException

from app.connectors.core.base.connector.stream_purpose import streaming_for_indexing
from app.connectors.sources.custom_source import stream
from app.models.blocks import BlocksContainer
from tests.support.cpu_budget import thread_cpu

from .test_stream import PASSWORD, _record, _serve, _Storage

UUID = "4f9c2a7e-18b3-4c51-9d0e-7a6b5c4d3e21"


@pytest.mark.parametrize("text", [
    f'{{"user":"a","password":"{PASSWORD}"}}',
    f'{{"a":1}}\n{{"b":2,"api_token":"{PASSWORD}"}}\n',
    f"ENV DB_PASSWORD={PASSWORD}\n",
    f"docker run -e API_TOKEN={PASSWORD} image\n",
    f"//registry.example.org/:_authToken={PASSWORD}\n",
    f"Authorization: Bearer {PASSWORD}{PASSWORD}\n",
    f"Server=db;User Id=a;Password={PASSWORD};\n",
    f"db: {{user: a, password: {PASSWORD}}}\n",
    f"* TOKEN={PASSWORD}\n> SECRET: {PASSWORD}\nsee `API_KEY={PASSWORD}` here\n<pre>TOKEN={PASSWORD}</pre>\n",
])
@pytest.mark.parametrize("mime", ["text/plain", "text/markdown"])
async def test_common_forms_of_a_secret_are_removed(monkeypatch, text, mime) -> None:
    _, chunks = await _serve(monkeypatch, _Storage(text.encode()), _record(mime))
    assert PASSWORD.encode() not in b"".join(chunks)


@pytest.mark.parametrize("text", [
    f"credential_id: {UUID}\n",
    "clientSecretName: tls-cert-2024-prod01\n",
    "the access_key_location: shelf-b12-row-34 of the store\n",
    f'{{"credentialId": "{UUID}"}}\n',
])
async def test_an_id_or_a_name_of_a_credential_stays_whole(monkeypatch, text) -> None:
    _, chunks = await _serve(monkeypatch, _Storage(text.encode()), _record())
    assert b"".join(chunks) == text.encode()


async def test_two_keys_that_are_both_secrets_are_both_kept(monkeypatch) -> None:
    keys = ["AKIA" + "Q3EXAMPL7TESTKE1", "AKIA" + "Q3EXAMPL7TESTKE2"]
    content = json.dumps({keys[0]: 1, keys[1]: 2}).encode()
    _, chunks = await _serve(monkeypatch, _Storage(content), _record("application/json"))
    served = json.loads(b"".join(chunks))
    assert sorted(served.values()) == [1, 2] and not set(keys) & set(served)


@pytest.mark.parametrize("odd", ["1e999", '"\\ud800"'])
async def test_json_that_cannot_be_written_again_is_scanned_as_text(monkeypatch, odd) -> None:
    content = f'{{"password": "{PASSWORD}", "n": {odd}}}'.encode()
    _, chunks = await _serve(monkeypatch, _Storage(content), _record("application/json"))
    body = b"".join(chunks).decode()
    assert PASSWORD not in body and odd in body


@pytest.mark.parametrize("unit", ["token:", "a.", "token= ", "bearer ", "password=a.b.c.d.e/", "secret='", "x-"])
def test_the_scan_answers_a_worst_input_in_time(unit) -> None:
    text = "token " + unit * (512 * 1024 // len(unit))
    with thread_cpu() as cpu:
        stream._redact_text(text)
    assert cpu.seconds < 10


async def test_two_scans_run_at_a_time(monkeypatch) -> None:
    running, most, lock = 0, 0, threading.Lock()
    pair = threading.Barrier(2)  # a scan goes on only once a second one has started

    def scan(content: bytes, _mime: str) -> bytes:
        nonlocal running, most
        with lock:
            running += 1
            most = max(most, running)
        pair.wait(timeout=30)
        time.sleep(0.05)  # both stay a moment, so that a third one let in would be counted
        with lock:
            running -= 1
        return content

    monkeypatch.setattr(stream, "_redact", scan)
    await asyncio.gather(*(_serve(monkeypatch, _Storage(b"x"), _record()) for _ in range(6)))
    assert most == 2


@pytest.mark.parametrize("mime", ["text/plain", "text/markdown", "application/blocks"])
async def test_indexing_a_text_over_the_limit_gets_a_notice_that_replaces_the_old_version(monkeypatch, mime) -> None:
    monkeypatch.setattr(stream, "MAX_TEXT_BYTES", 100_000)
    storage = _Storage(b"y" * 200_000)
    with streaming_for_indexing():
        _, chunks = await _serve(monkeypatch, storage, _record(mime))
    body = b"".join(chunks)
    assert b"yyyy" not in body and b"r1" in body and storage.read.closed
    if mime == "application/blocks":
        assert BlocksContainer(**json.loads(body)).blocks[0].data


@pytest.mark.parametrize("mime", ["text/html", "image/svg+xml", "text/plain"])
async def test_the_content_is_never_sniffed_and_an_active_type_is_an_attachment(monkeypatch, mime) -> None:
    response, _ = await _serve(monkeypatch, _Storage(b"<b>x</b>"), _record(mime))
    assert response.headers["x-content-type-options"] == "nosniff"
    assert (response.headers.get("content-disposition") == "attachment") is (mime != "text/plain")


async def test_json_above_its_limit_is_scanned_as_text_within_its_memory_and_time() -> None:
    """Parsed, these empty lists would take over twenty times their size."""
    rows = ",\n".join([",".join(["[]"] * 1000)] * 3200)
    content = f'{{"token": "{PASSWORD}",\n "rows": [{rows}]}}'.encode()
    assert len(content) > stream.MAX_JSON_BYTES

    tracemalloc.start()
    try:
        with thread_cpu() as cpu:
            out = stream._redact(content, "application/json")
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert PASSWORD.encode() not in out
    assert peak < 6 * len(content), f"{peak >> 20} MB"
    assert cpu.seconds < 60


async def test_a_large_text_is_scanned_in_a_process_of_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    def here(*_args: object) -> bytes:
        raise AssertionError("scanned in the service's own process")

    monkeypatch.setattr(stream, "_redact", here)
    monkeypatch.setattr(stream, "_APART_BYTES", 10)

    out = stream._redact_apart(f"notes\nDB_PASSWORD={PASSWORD}\n".encode(), "text/plain")

    assert PASSWORD.encode() not in out
    assert out.startswith(b"notes\nDB_PASSWORD=")


async def test_a_scan_that_dies_serves_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    def dies(*_args: object) -> bytes:
        raise subprocess.CalledProcessError(137, "scan")

    monkeypatch.setattr(stream, "_redact_apart", dies)

    with pytest.raises(HTTPException) as refused:
        await _serve(monkeypatch, _Storage(f"DB_PASSWORD={PASSWORD}".encode()), _record("text/plain"))

    assert refused.value.status_code == 502
