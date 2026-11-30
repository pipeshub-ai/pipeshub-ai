"""QA L2e E2 round 3: the verified spooled download (app.utils.api_call.read_verified_to_file / make_api_call with X-Content-SHA256).

Attacks: where the spool lives and with what mode, what a SIGKILL mid-download leaves, a file-size limit hit mid-download (EFBIG, the disk-full path
through the kernel), many concurrent downloads with some damaged or cut, memory of make_api_call vs download_verified."""
# ruff: noqa: ANN001, ANN201, ANN202, S101
from __future__ import annotations

import asyncio
import hashlib
import multiprocessing as mp
import os
import resource
import signal
import stat
import time

import pytest
from aiohttp import web

CHUNK = 256 * 1024


def body_of(name: str, size: int) -> bytes:
    seed = hashlib.sha256(name.encode()).digest()
    out = bytearray()
    while len(out) < size:
        seed = hashlib.sha256(seed).digest()
        out += seed * 64
    return bytes(out[:size])


async def handler(request):
    name = request.match_info["name"]
    size = int(request.query.get("size", "1000000"))
    damage = request.query.get("damage", "")
    slow = float(request.query.get("slow", "0"))
    data = body_of(name, size)
    headers = {"Content-Type": "application/octet-stream", "X-Content-SHA256": hashlib.sha256(data).hexdigest()}
    sent = bytearray(data)
    if damage == "flip":
        sent[size // 2] ^= 1
    if damage != "nolength":
        headers["Content-Length"] = str(size)
    resp = web.StreamResponse(headers=headers)
    await resp.prepare(request)
    for i in range(0, size, CHUNK):
        if damage == "cut" and i >= size // 2:
            request.transport.close()
            return resp
        await resp.write(bytes(sent[i:i + CHUNK]))
        if slow:
            await asyncio.sleep(slow)
    await resp.write_eof()
    return resp


async def start_server():
    app = web.Application()
    app.router.add_get("/b/{name}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    return runner, site._server.sockets[0].getsockname()[1]  # noqa: SLF001


def _child_download(url, spool_dir, fsize_limit, mode, q):
    os.environ["PIPESHUB_DOWNLOAD_TMPDIR"] = spool_dir
    if fsize_limit:
        resource.setrlimit(resource.RLIMIT_FSIZE, (fsize_limit, fsize_limit))
    from app.utils import api_call

    def hwm():  # VmHWM is this process's own peak (ru_maxrss carries the parent's peak across fork and exec)
        for line in open("/proc/self/status"):
            if line.startswith("VmHWM:"):
                return int(line.split()[1])
        return 0

    async def go():
        before = hwm()
        try:
            if mode == "make":
                out = await api_call.make_api_call(url, "t")
                n = len(out["data"])
            else:
                f = await api_call.download_verified(url, "t")
                n = f.seek(0, 2)
                f.close()
            q.put(("ok", n, (hwm() - before) // 1024, before // 1024))
        except BaseException as exc:  # noqa: BLE001
            q.put(("raised", f"{type(exc).__name__}: {str(exc)[:200]}", (hwm() - before) // 1024, before // 1024))

    asyncio.run(go())


def spool_fds(pid, spool_dir):
    out = []
    for fd in os.listdir(f"/proc/{pid}/fd"):
        try:
            target = os.readlink(f"/proc/{pid}/fd/{fd}")
        except OSError:
            continue
        if target.startswith(spool_dir):
            st = os.stat(f"/proc/{pid}/fd/{fd}")
            out.append((target, oct(stat.S_IMODE(st.st_mode)), st.st_size))
    return out


@pytest.mark.timeout(300)
async def test_a_download_killed_midway_leaves_nothing_in_the_spool_folder_and_the_spool_is_private(tmp_path):
    runner, port = await start_server()
    spool = str(tmp_path / "spool")
    os.makedirs(spool)
    try:
        q = mp.get_context("spawn").Queue()
        p = mp.get_context("spawn").Process(target=_child_download,
                                             args=(f"http://127.0.0.1:{port}/b/k?size={64 * 1024 * 1024}&slow=0.01", spool, 0, "download", q))
        p.start()
        seen = []
        deadline = time.time() + 120
        while time.time() < deadline:
            seen = spool_fds(p.pid, spool)
            if seen and seen[0][2] > 16 * 1024 * 1024:
                break
            await asyncio.sleep(0.2)
        names_while_open = os.listdir(spool)
        os.kill(p.pid, signal.SIGKILL)
        p.join(10)
        print("spool fd while downloading:", seen, "names in the folder:", names_while_open, "after SIGKILL:", os.listdir(spool))
        assert seen, "the download never rolled over to a file"
        assert all(" (deleted)" in t for t, _, _ in seen) and names_while_open == [], "the spool has a name a crash would leave behind"
        assert all(m == "0o600" for _, m, _ in seen), seen
        assert os.listdir(spool) == []
    finally:
        await runner.cleanup()


def test_the_data_folder_the_spool_makes_is_not_world_writable(tmp_path, monkeypatch):
    monkeypatch.delenv("PIPESHUB_DOWNLOAD_TMPDIR", raising=False)
    monkeypatch.setenv("PIPESHUB_DATA_DIR", str(tmp_path / "data"))
    from app.utils import api_call

    old = os.umask(0)  # as a container started without a umask could have
    try:
        d = api_call._spool_dir()  # noqa: SLF001
    finally:
        os.umask(old)
    mode = stat.S_IMODE(os.stat(d).st_mode)
    print("spool folder", d, oct(mode))
    assert not mode & stat.S_IWOTH, f"{d} is {oct(mode)}"


@pytest.mark.timeout(300)
@pytest.mark.parametrize("mode", ["make", "download"])
async def test_a_file_size_limit_hit_midway_fails_the_download_and_leaves_nothing(tmp_path, mode):
    runner, port = await start_server()
    spool = str(tmp_path / "spool")
    os.makedirs(spool)
    try:
        q = mp.get_context("spawn").Queue()
        p = mp.get_context("spawn").Process(target=_child_download,
                                             args=(f"http://127.0.0.1:{port}/b/f?size={48 * 1024 * 1024}", spool, 20 * 1024 * 1024, mode, q))
        t0 = time.time()
        p.start()
        result = await asyncio.to_thread(q.get, True, 280)
        p.join(10)
        print(mode, "with a 20 MiB file-size limit:", result, f"after {time.time() - t0:.1f}s", "left:", os.listdir(spool))
        assert result[0] == "raised", result
        assert os.listdir(spool) == []
    finally:
        await runner.cleanup()


@pytest.mark.timeout(300)
async def test_concurrent_downloads_some_damaged_or_cut_each_get_exactly_their_own_outcome(tmp_path, monkeypatch):
    monkeypatch.setenv("PIPESHUB_DOWNLOAD_TMPDIR", str(tmp_path / "spool"))
    os.makedirs(tmp_path / "spool")
    from app.utils import api_call

    runner, port = await start_server()
    try:
        plan = [(f"c{i}", 3 * 1024 * 1024 + i * 777 if i % 2 else 12 * 1024 * 1024 + i, ["", "", "flip", "cut", "", "nolength", "", "flip"][i % 8]) for i in range(16)]

        async def one(name, size, damage):
            try:
                out = await api_call.make_api_call(f"http://127.0.0.1:{port}/b/{name}?size={size}&damage={damage}", "t")
                return name, damage, "ok", out["data"] == body_of(name, size)
            except Exception as exc:  # noqa: BLE001
                return name, damage, type(exc).__name__, None

        results = await asyncio.gather(*(one(*x) for x in plan))
        for r in results:
            print(r)
        for name, damage, outcome, exact in results:
            if damage in ("flip", "cut"):
                assert outcome != "ok", (name, damage)
            else:
                assert outcome == "ok" and exact, (name, damage, outcome)
        assert os.listdir(tmp_path / "spool") == []
    finally:
        await runner.cleanup()


@pytest.mark.timeout(300)
@pytest.mark.parametrize("mode", ["make", "download"])
async def test_peak_memory_of_a_256_mib_verified_download(tmp_path, mode):
    runner, port = await start_server()
    spool = str(tmp_path / "spool")
    os.makedirs(spool)
    try:
        q = mp.get_context("spawn").Queue()
        p = mp.get_context("spawn").Process(target=_child_download, args=(f"http://127.0.0.1:{port}/b/m?size={256 * 1024 * 1024}", spool, 0, mode, q))
        p.start()
        result = await asyncio.to_thread(q.get, True, 280)
        p.join(10)
        print(mode, "256 MiB:", result, "MiB of peak RSS growth")
        assert result[0] == "ok"
    finally:
        await runner.cleanup()
