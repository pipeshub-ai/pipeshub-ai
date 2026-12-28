"""``tests.support.wire_serialisers.pg_bind_bytes`` against the bytes asyncpg really sends to a real PostgreSQL.

The size function stands in for the pgvector client in the unit bound test (``test_wire_bytes_bound_client_bodies_per_store``);
this test is its validation: the same arguments go through a byte-counting TCP proxy, and the function must be within a fixed 100 B (Bind
framing) and 0.2% of the count. It needs a PostgreSQL server binary directory and no extension or schema.
Run: KERNEL_TEST_PG_BINS=<pg bin> pytest tests/integration/vector_db/test_pgvector_bind_size.py -m integration
"""

from __future__ import annotations

import asyncio
import os
import random
import socket
import subprocess
from typing import TYPE_CHECKING

import asyncpg
import pytest

from app.services.vector_db.pgvector import writes
from tests.support import wire_points as wp
from tests.support import wire_serialisers as ws

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

SQL = """SELECT count(*) FROM (SELECT $1::text, $2::int, $3::int) a,
 unnest($4::uuid[], $5::text[], $6::text[], $7::text[], $8::text[], $9::text[], $10::text[], $11::text[], $12::text[], $13::int[], $14::int[], $17::text[], $18::text[],
        $19::text[], $20::text[], $21::text[], $22::text[], $24::bigint[]) t,
 (SELECT $15::bigint[], $16::real[], $23::uuid[]) z"""


@pytest.fixture
def pg_port(tmp_path) -> Iterator[int]:
    bins = [b for b in os.environ.get("KERNEL_TEST_PG_BINS", "").split(",") if b]
    if not bins:
        pytest.skip("KERNEL_TEST_PG_BINS is not set")
    b = bins[0]
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    subprocess.run([f"{b}/initdb", "-D", str(tmp_path / "data"), "-U", "postgres", "--auth=trust", "-E", "UTF8"], check=True, capture_output=True)
    subprocess.run([f"{b}/pg_ctl", "-D", str(tmp_path / "data"), "-w", "-l", str(tmp_path / "log"), "-o",
                    f"-p {port} -c unix_socket_directories= -c listen_addresses=127.0.0.1", "start"], check=True, capture_output=True)
    try:
        yield port
    finally:
        subprocess.run([f"{b}/pg_ctl", "-D", str(tmp_path / "data"), "-m", "immediate", "stop"], capture_output=True)


async def test_the_bind_size_function_matches_the_bytes_asyncpg_sends(pg_port: int) -> None:
    sent = 0

    async def pipe(r: asyncio.StreamReader, w: asyncio.StreamWriter, count: bool) -> None:
        nonlocal sent
        try:
            while data := await r.read(65536):
                if count:
                    sent += len(data)
                w.write(data)
                await w.drain()
        except OSError:
            pass
        finally:
            w.close()

    async def handle(cr: asyncio.StreamReader, cw: asyncio.StreamWriter) -> None:
        sr, sw = await asyncio.open_connection("127.0.0.1", pg_port)
        await asyncio.gather(pipe(cr, sw, True), pipe(sr, cw, False))

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    conn = await asyncpg.connect(host="127.0.0.1", port=port, user="postgres", database="postgres")
    rng = random.Random(7)

    async def real(points) -> int:
        nonlocal sent
        b = writes.prepare(points)
        args = (b.org, 1, 1, b.point_ids, b.group_keys, b.vrids, b.block_ids, b.ent_types, b.ent_ids, b.ent_kinds, b.ent_levels, b.embeddings,
                b.term_start, b.term_end, b.terms, b.weights, b.payloads, b.contents, b.owner_ids, b.item_ids, b.partition_keys,
                b.statuses, list(b.point_ids), b.said_ats)
        before = sent
        await conn.fetch(SQL, *args)
        await asyncio.sleep(0.05)
        return sent - before

    try:
        await real(wp.make_points(rng, 1, 8, nnz=2))  # parse and cache the statement
        for n, dims, nnz, membership in ((1, 128, 0, "small"), (1, 128, 200, "small"), (20, 128, 200, "small"), (20, 384, 30, "scope"), (50, 3072, 150, "small")):
            points = wp.make_points(rng, n, dims, nnz=nnz, membership=membership)
            got = await real(points)
            model = ws.pg_bind_bytes(points, groups=False)
            # the function leaves out the message header, format codes and statement name: a fixed 100 B or less per statement
            assert 0 <= got - model <= 100 + 0.002 * got, f"n={n} d={dims} nnz={nnz}: asyncpg sent {got} B, the size function says {model} B"
    finally:
        await conn.close()
        server.close()
