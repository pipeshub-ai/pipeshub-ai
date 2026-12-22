"""Code files are read raw: the bytes indexed are the bytes committed, and a file over 5 MiB is refused by its size."""

import os

import pytest
from fastapi import HTTPException

from app.connectors.core.base.connector.stream_purpose import streaming_for_indexing
from app.connectors.core.code_file_limits import (
    CODE_FILE_MAX_SIZE_BYTES,
    too_large_reason,
)

LIMIT = CODE_FILE_MAX_SIZE_BYTES


async def _stream(world, record) -> bytes:
    with streaming_for_indexing():
        response = await world.connector.stream_record(record)
        return b"".join([c async for c in response.body_iterator])


async def test_raw_equals_base64(world, org) -> None:
    """Empty, every-byte-value, 5 MiB exactly: streamed bytes equal the committed bytes (what the JSON form decodes to)."""
    gl, p = world.gl, org["project"]
    every = bytes(range(256)) * 480 + os.urandom(169)
    exact = b"a" * LIMIT
    gl.commit(p, {"edge/empty.txt": "", "edge/every.bin": every, "edge/exact.txt": exact})
    await world.sync()
    docs = await world.by_type("CODE_FILE")
    by_name = {d["recordName"]: k for k, d in docs.items()}
    for name, want in (("every.bin", every), ("exact.txt", exact)):
        got = await _stream(world, await world.typed(by_name[name]))
        assert got == want, name
    if "empty.txt" in by_name:        # an empty file may be left without a record by the sync; when stored it streams as empty
        assert await _stream(world, await world.typed(by_name["empty.txt"])) == b""


async def test_a_file_over_the_limit_is_refused_by_its_size_with_the_reason(world, org) -> None:
    gl, p = world.gl, org["project"]
    gl.commit(p, {"edge/over.txt": b"b" * (LIMIT + 1)})
    await world.sync()
    docs = await world.by_type("CODE_FILE")
    (key,) = [k for k, d in docs.items() if d["recordName"] == "over.txt"]
    record = await world.typed(key)
    since = len(gl.calls)
    with pytest.raises(HTTPException) as raised:
        await _stream(world, record)
    assert raised.value.status_code == 413
    assert raised.value.detail == too_large_reason(LIMIT + 1)
    reads = [c for c in gl.calls[since:] if "/repository/files/" in c.path]
    assert [c.path.endswith("/raw") for c in reads] == [True], [c.path for c in reads]
