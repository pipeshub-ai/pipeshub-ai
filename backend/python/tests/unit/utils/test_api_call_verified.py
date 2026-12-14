"""A download whose sender says what it must hash to (``X-Content-SHA256``) is checked as it is read, on every read path of ``make_api_call`` (whole,
limited, and spooled to a file), and a body that is cut short, damaged or another file never reaches a parser, is never retried, and leaves nothing in
the spool. The spool is the service's own (``app.utils.spool``)."""
# ruff: noqa: ANN201, ANN202
from __future__ import annotations

import asyncio
import hashlib
import os
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web

from app.utils import api_call
from app.utils import spool as sp
from tests.unit.services.messaging.spool_support import spool_files

CHUNK = 256 * 1024


def body_of(name: str, size: int) -> bytes:
    seed = hashlib.sha256(name.encode()).digest()
    out = bytearray()
    while len(out) < size:
        seed = hashlib.sha256(seed).digest()
        out += seed * 64
    return bytes(out[:size])


def sender(hits: list[str]):
    """``/b/{name}?size=&damage=``: the body of the name, with its length and digest said first; ``flip`` changes one byte of the right length, ``cut``
    ends the connection half way, ``nolength`` says no length, ``nodigest`` says no digest."""
    async def handler(request: web.Request) -> web.StreamResponse:
        hits.append(request.match_info["name"])
        size = int(request.query.get("size", "1000000"))
        damage = request.query.get("damage", "")
        data = body_of(request.match_info["name"], size)
        headers = {"Content-Type": "application/octet-stream"}
        if damage != "nodigest":
            headers["X-Content-SHA256"] = hashlib.sha256(data).hexdigest()
        if damage != "nolength":
            headers["Content-Length"] = str(size)
        sent = bytearray(data)
        if damage == "flip":
            sent[size // 2] ^= 1
        resp = web.StreamResponse(headers=headers)
        await resp.prepare(request)
        for i in range(0, size, CHUNK):
            if damage == "cut" and i >= size // 2:
                request.transport.close()
                return resp
            await resp.write(bytes(sent[i:i + CHUNK]))
        await resp.write_eof()
        return resp

    return handler


async def mount(serve, hits: list[str]) -> str:
    serve.add("/b/{name}", sender(hits))
    return await serve.up()


async def fetch(url: str, how: str):
    """The body through one read path: ``whole`` (no limit), ``limited`` (a size limit), ``spooled`` (to a file; a body below the spool's threshold stays bytes)."""
    if how == "spooled":
        got = await api_call.make_api_call(url, "t", spool_body=True, size_hint=0)
        data = got["data"]
        if isinstance(data, sp.SpoolHandle):
            try:
                return data.read_bytes()
            finally:
                data.release()
        return data
    got = await api_call.make_api_call(url, "t", max_bytes=(1 << 30) if how == "limited" else None)
    return got["data"]


@pytest.mark.parametrize("how", ["whole", "limited", "spooled"])
@pytest.mark.parametrize("size", [5000, 300_000])  # below and above the spool's 64 KiB threshold in these tests
async def test_a_body_with_the_right_digest_comes_back_whole(serve, spool, how, size):
    hits: list[str] = []
    base = await mount(serve, hits)
    assert await fetch(f"{base}/b/ok?size={size}", how) == body_of("ok", size)
    assert spool_files(spool) == []


@pytest.mark.parametrize("how", ["whole", "limited", "spooled"])
@pytest.mark.parametrize("size", [5000, 300_000])
async def test_a_body_of_the_right_length_with_one_byte_changed_is_refused_once_and_leaves_nothing(serve, spool, how, size):
    hits: list[str] = []
    base = await mount(serve, hits)
    with pytest.raises(api_call.ContentMismatchError):
        await fetch(f"{base}/b/bad?size={size}&damage=flip", how)
    assert hits == ["bad"]  # not tried again
    assert spool_files(spool) == []


@pytest.mark.parametrize("how", ["whole", "limited", "spooled"])
async def test_a_body_cut_short_is_never_returned(serve, spool, how):
    hits: list[str] = []
    base = await mount(serve, hits)
    with pytest.raises((aiohttp.ClientPayloadError, api_call.ContentMismatchError)):
        await fetch(f"{base}/b/cut?size=400000&damage=cut", how)
    assert hits == ["cut"] and spool_files(spool) == []


@pytest.mark.parametrize("how", ["whole", "limited", "spooled"])
async def test_a_body_with_no_length_is_still_checked_against_its_digest(serve, spool, how):
    hits: list[str] = []
    base = await mount(serve, hits)
    assert await fetch(f"{base}/b/ok?size=200000&damage=nolength", how) == body_of("ok", 200000)
    with pytest.raises(api_call.ContentMismatchError):
        await _lying_sender(how)


async def _lying_sender(how: str):
    """A sender that says no length and a digest that is not the body's."""
    async def lying(request: web.Request) -> web.Response:
        return web.Response(body=body_of("x", 200000), headers={"X-Content-SHA256": "0" * 64})

    app = web.Application()
    app.router.add_get("/lie", lying)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        return await fetch(f"http://127.0.0.1:{port}/lie", how)
    finally:
        await runner.cleanup()


async def test_a_sender_that_says_no_digest_is_read_as_before(serve, spool):
    hits: list[str] = []
    base = await mount(serve, hits)
    assert await fetch(f"{base}/b/ok?size=200000&damage=nodigest", "limited") == body_of("ok", 200000)


async def test_concurrent_downloads_some_damaged_or_cut_each_get_exactly_their_own_outcome(serve, spool):
    hits: list[str] = []
    base = await mount(serve, hits)
    modes = ["whole", "limited", "spooled"]
    jobs = [(f"n{i}", ["", "flip", "cut", ""][i % 4], modes[i % 3]) for i in range(24)]  # the read mode is set per job: all three run, each with every damage
    assert {(d, m) for _, d, m in jobs} >= {(d, m) for d in ("", "flip", "cut") for m in modes}

    async def one(name: str, damage: str, how: str):
        try:
            data = await fetch(f"{base}/b/{name}?size=300000&damage={damage}", how)
            return "ok" if data == body_of(name, 300000) else "WRONG BYTES"
        except api_call.ContentMismatchError:
            return "mismatch"
        except aiohttp.ClientPayloadError:
            return "cut"

    results = await asyncio.gather(*(one(n, d, m) for n, d, m in jobs))
    expected = {"": {"ok"}, "flip": {"mismatch"}, "cut": {"cut", "mismatch"}}
    assert all(r in expected[d] for r, (_, d, _) in zip(results, jobs, strict=True)), list(zip(results, jobs, strict=True))
    assert spool_files(spool) == []


async def test_the_digest_check_is_what_refuses_a_flipped_body(serve, spool, monkeypatch):
    """With the check disabled a damaged body of the right length would be returned: this is the test that fails then."""
    hits: list[str] = []
    base = await mount(serve, hits)
    with pytest.raises(api_call.ContentMismatchError):
        await fetch(f"{base}/b/bad?size=100000&damage=flip", "limited")
    monkeypatch.setattr(api_call, "_declared_digest", lambda headers: None)
    assert await fetch(f"{base}/b/bad?size=100000&damage=flip", "limited") != body_of("bad", 100000)


def test_the_spool_folder_is_private_whatever_the_umask(tmp_path):
    old = os.umask(0)
    try:
        spool_dir = sp.RecordSpool(str(tmp_path / "spool"), budget_bytes=10**9)
        try:
            assert stat.S_IMODE(os.stat(spool_dir.root).st_mode) == 0o700 and stat.S_IMODE(os.stat(spool_dir.dir).st_mode) == 0o700
        finally:
            spool_dir.close()
    finally:
        os.umask(old)


async def test_a_full_spool_volume_is_one_clear_error_and_not_three_downloads(serve, spool, monkeypatch):
    import errno

    def full(fd, data):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(sp.os, "write", full)
    hits: list[str] = []
    base = await mount(serve, hits)
    with pytest.raises(sp.SpoolFull):
        await fetch(f"{base}/b/big?size=600000", "spooled")
    assert hits == ["big"] and spool_files(spool) == []  # not asked again, nothing left behind, and not answered with the body in memory


@pytest.mark.timeout(900)
def test_a_one_gib_download_keeps_memory_flat_and_checks_length_and_sha(tmp_path):
    """The body is hashed and spooled to a file as it arrives: peak resident size (VmHWM) grows by far less than the body, and the file is handed back
    only when the length and the sha-256 are right (a body of the right length with a wrong digest is refused)."""
    root = Path(__file__).resolve().parents[3]
    script = textwrap.dedent(f"""
        import asyncio, hashlib, os, sys
        sys.path.insert(0, {str(root)!r})
        os.environ["INDEXING_SPOOL_THRESHOLD_BYTES"] = str(1 << 20)
        from aiohttp import web
        from app.utils import api_call, spool as sp
        CH = b"\\0" * (1 << 20)
        N = 1024
        digest = hashlib.sha256()
        for _ in range(N): digest.update(CH)
        good = digest.hexdigest()

        def make(sha):
            async def h(request):
                r = web.StreamResponse(headers={{"X-Content-SHA256": sha, "Content-Length": str(N << 20)}})
                await r.prepare(request)
                for _ in range(N): await r.write(CH)
                return r
            return h

        def hwm():
            for line in open("/proc/self/status"):
                if line.startswith("VmHWM:"):
                    return int(line.split()[1])

        async def main():
            app = web.Application()
            app.router.add_get("/ok", make(good))
            app.router.add_get("/bad", make("0" * 64))
            runner = web.AppRunner(app); await runner.setup()
            site = web.TCPSite(runner, "127.0.0.1", 0); await site.start()
            port = site._server.sockets[0].getsockname()[1]
            sp.set_record_spool(sp.RecordSpool({str(tmp_path / "spool")!r}, budget_bytes=4 << 30))
            before = hwm()
            got = await api_call.make_api_call(f"http://127.0.0.1:{{port}}/ok", "t", spool_body=True)
            handle = got["data"]
            size = os.fstat(handle.fd).st_size if hasattr(handle, "fd") else -1
            print("GROWN_MIB", round((hwm() - before) / 1024, 1), "HANDLE", type(handle).__name__, flush=True)
            handle.release()
            try:
                await api_call.make_api_call(f"http://127.0.0.1:{{port}}/bad", "t", spool_body=True); print("ACCEPTED /bad")
            except api_call.ContentMismatchError:
                print("REFUSED /bad")
            await runner.cleanup()
        asyncio.run(main())
    """)
    out = subprocess.run([sys.executable, "-I", "-c", script], capture_output=True, text=True, timeout=600, check=False)
    assert out.returncode == 0, out.stderr[-800:]
    grown = float(out.stdout.split("GROWN_MIB")[1].split()[0])
    assert "HANDLE SpoolHandle" in out.stdout and "REFUSED /bad" in out.stdout
    assert grown < 120, f"peak RSS grew {grown} MiB for a 1 GiB body"
