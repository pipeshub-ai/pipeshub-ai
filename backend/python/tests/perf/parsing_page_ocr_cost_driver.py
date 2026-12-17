"""Runs inside the parsing container for the page OCR cost job (``parsing-page-ocr-cost.yml``).

Parses the PDFs it is given through the container's own ``/api/v1/parse`` with ``ParsingClient`` and the container's
service token, and prints one JSON document of measurements on its last line:

    python parsing_page_ocr_cost_driver.py <directory with image_100.pdf, long_3000.pdf, many_candidates_400.pdf> <concurrency>

``test_parsing_page_ocr_cost.py`` (on the runner) reads that JSON and holds it to the budgets. Nothing here asserts.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterator

PORT = 8092
CGROUP_PEAK = Path("/sys/fs/cgroup/memory.peak")
CGROUP_MAX = Path("/sys/fs/cgroup/memory.max")


def _read_int(path: Path) -> int | None:
    try:
        text = path.read_text().strip()
        return None if text == "max" else int(text)
    except (OSError, ValueError):
        return None


@contextlib.contextmanager
def _case_peak() -> Iterator[dict[str, Any]]:
    """The container's memory peak over one case, filled in when the block ends: ``memory_peak`` and ``peak_scope``.

    A reset of ``memory.peak`` holds only for reads through the descriptor that wrote it (cgroup v2, Linux 6.12+), so
    one descriptor resets and reads. ``peak_scope`` says what the number covers: ``case`` after a reset, ``container``
    (the peak since the container started, an upper bound) when the reset could not be made (the kernel refused it,
    or ``/sys/fs/cgroup`` is mounted read-only, as in a container by default), None with no ``memory.peak``.
    """
    out: dict[str, Any] = {"memory_peak": None, "peak_scope": None}
    scope = "case"
    try:
        fd = os.open(CGROUP_PEAK, os.O_RDWR)
    except OSError:
        scope = "container"
        try:
            fd = os.open(CGROUP_PEAK, os.O_RDONLY)
        except OSError:
            yield out
            return
    try:
        if scope == "case":
            try:
                os.write(fd, b"0")
            except OSError:
                scope = "container"
        yield out
        os.lseek(fd, 0, os.SEEK_SET)
        text = os.read(fd, 64).decode().strip()
        out["memory_peak"] = None if text == "max" else int(text)
        out["peak_scope"] = scope
    finally:
        os.close(fd)


async def _client() -> Any:  # noqa: ANN401
    """A ParsingClient built from the parsing app's own container, so it carries the container's service token."""
    from app.containers.parsing import ParsingAppContainer, initialize_container
    from app.services.parsing.client import ParsingClient

    container = ParsingAppContainer.init("parsing_page_ocr_cost")
    await initialize_container(container)
    return ParsingClient(service_url=f"http://localhost:{PORT}", config_service=container.config_service())


async def _parse_once(client: object, path: Path, org_id: str | None) -> dict:
    from app.services.parsing.interface import ParserProvider

    started = time.monotonic()
    result = await client.parse(  # type: ignore[attr-defined]
        file_content=path.read_bytes(), record_name=path.name, mime_type="application/pdf", extension="pdf",
        org_id=org_id, provider=ParserProvider.DEFAULT,
    )
    metadata = result.metadata or {}
    return {
        "seconds": time.monotonic() - started,
        "ocr_pages": metadata.get("ocr_pages") or [],
        "ocr_provider": metadata.get("ocr_provider"),
        "note": metadata.get("indexing_note"),
        "page_count": metadata.get("page_count"),
    }


async def main(directory: Path, concurrency: int) -> dict:
    client = await _client()
    org_id = os.environ.get("PAGE_OCR_COST_ORG_ID") or None
    out: dict = {"memory_max": _read_int(CGROUP_MAX), "cases": {}}
    for name in ("image_100", "long_3000", "many_candidates_400"):
        path = directory / f"{name}.pdf"
        n = concurrency if name == "image_100" else 1
        with _case_peak() as peak:
            started = time.monotonic()
            runs = await asyncio.gather(*[_parse_once(client, path, org_id) for _ in range(n)])
            wall = time.monotonic() - started
        out["cases"][name] = {"parses": n, "wall_seconds": wall, **peak, "runs": runs}
    return out


if __name__ == "__main__":
    print(json.dumps(asyncio.run(main(Path(sys.argv[1]), int(sys.argv[2])))))
