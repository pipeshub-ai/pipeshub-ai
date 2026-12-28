"""A pushed file titled like a generated one is read by its declared type: nothing pushed is skipped as generated."""
from __future__ import annotations

import contextlib
from unittest.mock import AsyncMock

import pytest

from app.modules.pipeline import parser_identity as pi
from tests.unit.events.test_pushed_code_file_plan import _refused_world
from tests.unit.events.test_repository_source_text_identity import _event

JS = b"function add(a, b) {\n  return a + b;\n}\n"
LOCK = b'{"lockfileVersion": 3, "packages": {}}\n'


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("USE_PARSING_SERVICE", raising=False)
    pi.end_run_identity()


@pytest.mark.asyncio
@pytest.mark.parametrize("service", ["false", "true"])
@pytest.mark.parametrize(
    ("title", "content"), [("package-lock.json", LOCK), ("app.min.js", JS), ("Cargo.lock", JS)],
)
async def test_it_is_read_and_not_refused(
    monkeypatch: pytest.MonkeyPatch, title: str, content: bytes, service: str,
) -> None:
    monkeypatch.setenv("USE_PARSING_SERVICE", service)
    ext = "txt"
    world, marked = _refused_world("CODE_FILE", title, "text/plain", ext)
    service_parse = world.ep.parsing_client.parse = AsyncMock(side_effect=RuntimeError("stop at the service"))

    with contextlib.suppress(Exception):  # the run ends where the service would read the file
        await world.run(_event(
            world, "CUSTOM SOURCE", mime="text/plain", ext=ext, name=title, buffer=content, event_type="newRecord",
        ))

    assert marked == []
    if service == "true":
        service_parse.assert_awaited()
    else:
        assert world.parses == 1
        assert world.processor.process_md_document.call_args.kwargs["md_binary"].strip().encode() == content.strip()
