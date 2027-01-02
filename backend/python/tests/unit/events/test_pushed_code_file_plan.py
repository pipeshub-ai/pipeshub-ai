"""A pushed file is read by the type of what was stored, whatever its title: nothing is skipped as generated or as a
data dump for looking like a file name. A repository file is still judged by its name."""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import FastAPI, Request

from app.api.middlewares.auth import authMiddleware
from app.api.routes import parsing
from app.config.constants.arangodb import ProgressStatus
from app.config.file_types import Route
from app.events import events, processor
from app.events.dedup import DedupDecision
from app.events.events import EventProcessor
from app.events.processor import Processor
from app.models.blocks import Block, BlocksContainer, BlockType
from app.modules.parsers.code_parser import routing
from app.modules.parsers.code_parser.code_file_parser import CodeFileParser
from app.modules.parsers.code_parser.routing import CodeFileRoute, SkipCause
from app.modules.parsers.code_parser.secret_scan import MAX_SCAN_BYTES
from app.modules.parsers.text.source_text import is_document_name
from app.modules.pipeline import parser_identity as pi
from app.modules.transformers.pipeline import IndexingPipeline
from app.services.parsing.client import ParsingClient
from app.services.parsing.interface import ParseResult, ParserProvider
from app.services.parsing.registry import ParserRegistry
from tests.unit.events.test_repository_source_text_identity import _event, _repo_world

if TYPE_CHECKING:
    from typing import Any

    from tests.support.parser_identity_world import World

TEXT = b"def add(a, b):\n    return a + b\n"
TOKEN = "ghp_" + "a1B2" * 9
TOKEN_LINE = f"token = {TOKEN}\n".encode()
PLAIN = ("text/plain", "txt", CodeFileRoute.TEXT, None)
SHELL = ("application/x-sh", "sh", CodeFileRoute.CODE, "bash")  # Bash's grammar since registry version 10
PYTHON = ("text/x-python", "py", CodeFileRoute.CODE, "python")
TYPESCRIPT = ("application/typescript", "ts", CodeFileRoute.CODE, "typescript")
#: (title, declared mime, stored ending, route, parser)
PUSHED = [
    *[
        (title, *PLAIN)
        for title in (
            "events.jsonl", "package-lock.json", "poetry.lock", "app.min.js", "Export format, data.csv",
            "settings.json", "deploy.yaml",
        )
    ],
    ("events.jsonl", *SHELL),
    ("Export format, data.csv", *SHELL),
    ("package-lock.json", *PYTHON),
    ("deploy.yaml", *PYTHON),
    ("app.min.js", *TYPESCRIPT),
    ("yarn.lock", *TYPESCRIPT),
    ("logo.png", *TYPESCRIPT),
    ("App.tsx", "application/typescript", "tsx", CodeFileRoute.CODE, "tsx"),
]


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("USE_PARSING_SERVICE", raising=False)
    pi.end_run_identity()


@pytest.fixture
def plans(monkeypatch: pytest.MonkeyPatch) -> list[routing.CodeFilePlan]:
    """Every plan made, by either caller."""
    made: list[routing.CodeFilePlan] = []

    def spy(*args: Any, **kwargs: Any) -> routing.CodeFilePlan:  # noqa: ANN401
        made.append(routing.plan_code_file(*args, **kwargs))
        return made[-1]

    monkeypatch.setattr(events, "plan_code_file", spy)
    monkeypatch.setattr(processor, "plan_code_file", spy)
    return made


def _world(connector: str, record_type: str, title: str, mime: str, ext: str) -> World:
    """A record not indexed yet, read by the real code reader up to the parser it hands the file to."""
    world = _repo_world(connector, record_type, mime=mime, ext=ext, name=title)
    world.state.update({"indexingStatus": "NOT_STARTED", "externalRecordId": "item-1", "connectorId": "source-1"})
    # The parsing service path is taken only with all three clients and the setting on.
    world.ep.parsing_client = MagicMock(circuit_open=False)
    world.ep.parsing_client.parse = AsyncMock(side_effect=_PlannedError)
    world.ep.extraction_client = MagicMock()
    world.ep.sink_orchestrator = MagicMock()
    reader = world.processor
    reader.process_code_document = Processor.process_code_document.__get__(reader)
    reader.graph_provider = world.graph
    reader.config_service.get_config = AsyncMock(return_value={})  # saved, without filters: "Index Generated Code" reads as off
    reader.process_delimited_document = MagicMock(side_effect=world._parse)
    reader.process_structured_document = MagicMock(side_effect=world._parse)
    reader._lookup_code_file_path = AsyncMock(return_value=None)
    reader._skip_code_file = MagicMock(side_effect=world._parse)
    reader._drop_code_blocks = AsyncMock()
    reader.parsers.__getitem__.return_value.parse_to_blocks_off_loop = AsyncMock(return_value=None)
    return world


async def _deliver(connector: str, record_type: str, title: str, mime: str, ext: str, data: bytes) -> None:
    world = _world(connector, record_type, title, mime, ext)
    await world.run(_event(world, connector, mime=mime, ext=ext, name=title, buffer=data, event_type="newRecord"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("record_type", "title", "mime", "ext", "route", "parser"),
    [("CODE_FILE", *case) for case in PUSHED]
    # A plain file is read by the code reader only when what was stored is source.
    + [("FILE", *case) for case in PUSHED if case[3] is CodeFileRoute.CODE],
)
async def test_the_stored_type_decides_the_plan_of_a_pushed_file(
    plans: list[routing.CodeFilePlan], record_type: str, title: str, mime: str, ext: str,
    route: CodeFileRoute, parser: str | None,
) -> None:
    await _deliver("CUSTOM SOURCE", record_type, title, mime, ext, TEXT)

    assert plans, "the code reader never planned the file"
    assert {(p.route, p.parser) for p in plans} == {(route, parser)}


@pytest.mark.asyncio
@pytest.mark.parametrize(("title", "mime", "ext", "route", "parser"), PUSHED)
async def test_the_parsing_service_path_plans_it_the_same(
    monkeypatch: pytest.MonkeyPatch, plans: list[routing.CodeFilePlan], title: str, mime: str, ext: str,
    route: CodeFileRoute, parser: str | None,
) -> None:
    monkeypatch.setenv("USE_PARSING_SERVICE", "true")
    world = _world("CUSTOM SOURCE", "CODE_FILE", title, mime, ext)

    with contextlib.suppress(Exception):  # what the service would do with the file is not this test's matter
        await world.run(_event(world, "CUSTOM SOURCE", mime=mime, ext=ext, name=title, buffer=TEXT, event_type="newRecord"))

    if route is CodeFileRoute.TEXT and not is_document_name(title):
        # Text with no grammar is read here as its lines, as it is without the service.
        world.ep.parsing_client.parse.assert_not_awaited()
        world.processor.process_plain_text_document.assert_called_once()
    else:
        world.ep.parsing_client.parse.assert_awaited()
        named = parser if route is CodeFileRoute.CODE else None
        assert world.ep.parsing_client.parse.await_args.kwargs.get("language") == named
    assert len(plans) >= 2, "the judgement before the duplicate check and the service path both plan"
    assert {(p.route, p.parser) for p in plans} == {(route, parser)}


class _PlannedError(Exception):
    """Ends a run at the parsing service."""


LIMIT = routing.engine.MAX_FILE_SIZE_BYTES
SCANNED = MAX_SCAN_BYTES  # the most the secret scan reads


def _too_large(limit: int) -> str:
    return (
        f"This file is over {limit // (1024 * 1024)} MB, the limit for source files. "
        "Send a smaller one, for example split into parts."
    )


def _refused_world(record_type: str, title: str, mime: str, ext: str) -> tuple[World, list[tuple[Any, ...]]]:
    """A custom source record whose refusal is written by the real code, and what was written."""
    world = _world("CUSTOM SOURCE", record_type, title, mime, ext)
    marked: list[tuple[Any, ...]] = []

    async def mark(_record_id: str, status: ProgressStatus, reason: str | None = None, **_k: Any) -> None:  # noqa: ANN401
        marked.append((status, reason))

    reader = world.processor
    reader._mark_record = mark
    reader._release_skipped_content = AsyncMock()
    reader._skip_code_file = Processor._skip_code_file.__get__(reader)
    return world, marked


@pytest.mark.asyncio
@pytest.mark.parametrize("service", ["false", "true"])
@pytest.mark.parametrize("event_type", ["newRecord", "updateRecord"])
@pytest.mark.parametrize(
    ("record_type", "title", "mime", "ext"),
    [
        ("CODE_FILE", "notes.txt", "text/plain", "txt"),
        ("CODE_FILE", "poetry.lock", "text/plain", "txt"),
        ("CODE_FILE", "package-lock.json", "application/json", "json"),
        ("CODE_FILE", "deploy.yaml", "application/yaml", "yaml"),
        ("CODE_FILE", "rows", "text/csv", "csv"),
        ("CODE_FILE", "page", "text/html", "html"),
        ("CODE_FILE", "app.min.js", "application/javascript", "js"),
        ("FILE", "run", "application/x-sh", "sh"),
    ],
)
async def test_a_pushed_source_file_over_the_code_size_limit_is_listed_with_the_reason_and_never_read(
    monkeypatch: pytest.MonkeyPatch, plans: list[routing.CodeFilePlan], service: str, event_type: str,
    record_type: str, title: str, mime: str, ext: str,
) -> None:
    monkeypatch.setenv("USE_PARSING_SERVICE", service)
    world, marked = _refused_world(record_type, title, mime, ext)

    await world.run(_event(
        world, "CUSTOM SOURCE", mime=mime, ext=ext, name=title, buffer=b"a" * (LIMIT + 1), event_type=event_type,
    ))

    assert marked == [(ProgressStatus.FILE_TYPE_NOT_SUPPORTED, _too_large(LIMIT))]
    assert world.parses == 0
    assert plans == []
    world.processor._release_skipped_content.assert_awaited_once()
    assert "secretsRedacted" not in world.state


@pytest.mark.asyncio
async def test_the_limit_never_passes_what_the_secret_scan_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(routing.engine, "MAX_FILE_SIZE_BYTES", SCANNED * 3)
    world, marked = _refused_world("CODE_FILE", "notes.txt", "text/plain", "txt")
    await world.run(_event(
        world, "CUSTOM SOURCE", mime="text/plain", ext="txt", name="notes.txt",
        buffer=TOKEN_LINE + b"a" * SCANNED, event_type="newRecord",
    ))

    assert marked == [(ProgressStatus.FILE_TYPE_NOT_SUPPORTED, _too_large(SCANNED))]
    assert world.parses == 0


@pytest.mark.asyncio
async def test_a_pushed_source_file_at_the_limit_is_read(plans: list[routing.CodeFilePlan]) -> None:
    await _deliver("CUSTOM SOURCE", "CODE_FILE", "poetry.lock", "text/plain", "txt", b"a" * LIMIT)

    assert {p.route for p in plans} == {CodeFileRoute.TEXT}


CHINESE = "\u4e2d\u6587" * 4001
NOT_UTF8 = "This source file is not plain text in UTF-8. Save it as UTF-8 and send it again."
UNREADABLE = {
    "nul-at-byte-10": b"# notes\n  \x00\n" + TOKEN_LINE,
    "nul-after-byte-8000": b"a\n" * 4001 + b"\x00\n" + TOKEN_LINE,
    "utf-16": (CHINESE + "\n" + TOKEN_LINE.decode()).encode("utf-16"),
    "utf-32": (CHINESE + "\n" + TOKEN_LINE.decode()).encode("utf-32"),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("service", ["false", "true"])
@pytest.mark.parametrize("data", list(UNREADABLE.values()), ids=list(UNREADABLE))
@pytest.mark.parametrize(
    ("title", "mime", "ext"),
    [("notes.txt", "text/plain", "txt"), ("settings.json", "application/json", "json"), ("a.py", "text/x-python", "py")],
)
async def test_a_pushed_source_file_the_secret_scan_cannot_read_is_refused(
    monkeypatch: pytest.MonkeyPatch, plans: list[routing.CodeFilePlan], service: str, data: bytes,
    title: str, mime: str, ext: str,
) -> None:
    monkeypatch.setenv("USE_PARSING_SERVICE", service)
    world, marked = _refused_world("CODE_FILE", title, mime, ext)

    await world.run(_event(world, "CUSTOM SOURCE", mime=mime, ext=ext, name=title, buffer=data, event_type="newRecord"))

    assert marked == [(ProgressStatus.FILE_TYPE_NOT_SUPPORTED, NOT_UTF8)]
    assert world.parses == 0
    assert plans == []
    assert "secretsRedacted" not in world.state


@pytest.mark.asyncio
async def test_utf_8_text_of_any_language_is_read_with_its_token_redacted() -> None:
    world = _world("CUSTOM SOURCE", "CODE_FILE", "notes.txt", "text/plain", "txt")
    data = (CHINESE + "\n").encode() + TOKEN_LINE

    await world.run(_event(
        world, "CUSTOM SOURCE", mime="text/plain", ext="txt", name="notes.txt", buffer=data, event_type="newRecord",
    ))

    read = world.processor.process_plain_text_document.call_args.args[2]
    assert TOKEN not in read
    assert CHINESE in read
    assert world.state["secretsRedacted"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("route", [Route.PDF, Route.DOCX, Route.XLSX, Route.IMAGE])
async def test_a_document_sent_as_a_source_file_is_read_as_before(route: Route) -> None:
    data = b"%PDF\x00" + b"a" * (LIMIT + 1)

    judged = await EventProcessor._judge_before_dedup(
        "CUSTOM SOURCE", route, "report", "pdf", "pdf", {}, data, "CODE_FILE", scans_for_secrets=True,
    )

    assert judged.skip is None


@pytest.mark.asyncio
@pytest.mark.parametrize("title", ["List helpers", "helpers.go", "helpers.py"])
async def test_a_copy_of_a_pushed_file_takes_its_language_from_the_type(title: str) -> None:
    world = _world("CUSTOM SOURCE", "CODE_FILE", title, "text/x-python", "py")
    world.processor.project_code_blocks_to_graph = AsyncMock()

    async def a_copy_is_attached(*_args: Any, before_reusing_status: Any, **_kwargs: Any) -> DedupDecision:  # noqa: ANN401
        await before_reusing_status()
        return DedupDecision(skip_indexing=True, virtual_record_id="vr-twin")

    world.ep._check_duplicate_by_md5 = a_copy_is_attached

    await world.run(_event(
        world, "CUSTOM SOURCE", mime="text/x-python", ext="py", name=title, buffer=TEXT, event_type="newRecord",
    ))

    assert world.processor.project_code_blocks_to_graph.await_args.kwargs["language"] == "python"


@pytest.mark.asyncio
@pytest.mark.parametrize("title", ["List helpers", "helpers.go"])
async def test_the_blocks_from_the_parsing_service_take_their_language_from_the_type(
    monkeypatch: pytest.MonkeyPatch, title: str,
) -> None:
    monkeypatch.setenv("USE_PARSING_SERVICE", "true")
    monkeypatch.setattr(IndexingPipeline, "build_reconciliation_context", AsyncMock(return_value=None))
    world = _world("CUSTOM SOURCE", "FILE", title, "text/x-python", "py")
    world.processor.project_code_blocks_to_graph = AsyncMock(side_effect=_PlannedError)
    world.ep.parsing_client.parse = AsyncMock(return_value=ParseResult(
        block_container=BlocksContainer(blocks=[Block(index=0, type=BlockType.TEXT, data="def add")]), provider_used=ParserProvider.DEFAULT, metadata={},
    ))

    with pytest.raises(_PlannedError):  # the run ends at the projection
        await world.run(_event(
            world, "CUSTOM SOURCE", mime="text/x-python", ext="py", name=title, buffer=TEXT, event_type="newRecord",
        ))

    world.ep.parsing_client.parse.assert_awaited()
    assert world.processor.project_code_blocks_to_graph.await_args.kwargs["language"] == "python"


@pytest.mark.asyncio
@pytest.mark.parametrize("service", ["false", "true"])
@pytest.mark.parametrize("title", ["events.jsonl", "data.csv", "run.py", ""])
# A FILE reached the code reader here by its shell mime; since Bash has a grammar no code mime lacks one.
@pytest.mark.parametrize("record_type", ["CODE_FILE"])
async def test_a_pushed_script_with_no_grammar_is_read_as_text_whatever_its_title(
    monkeypatch: pytest.MonkeyPatch, plans: list[routing.CodeFilePlan], record_type: str, title: str, service: str,
) -> None:
    monkeypatch.setenv("USE_PARSING_SERVICE", service)
    world = _world("CUSTOM SOURCE", record_type, title, "text/plain", "fish")

    # With the parsing service, a title that names a document is sent there; everything else is read here as its lines.
    sent = service == "true" and is_document_name(title)
    with pytest.raises(_PlannedError) if sent else contextlib.nullcontext():
        await world.run(_event(
            world, "CUSTOM SOURCE", mime="text/plain", ext="fish", name=title, buffer=TEXT, event_type="newRecord",
        ))

    assert {(p.route, p.parser) for p in plans} == {(CodeFileRoute.TEXT, None)}
    if sent:
        assert world.ep.parsing_client.parse.await_args.kwargs.get("language") is None
    elif is_document_name(title):
        # Open follow-up: without the parsing service a title that names a data file is still read as Markdown.
        world.ep.parsing_client.parse.assert_not_awaited()
        world.processor.process_md_document.assert_called_once()
        world.processor.process_plain_text_document.assert_not_called()
    else:
        world.ep.parsing_client.parse.assert_not_awaited()
        world.processor.process_plain_text_document.assert_called_once()
    world.processor.parsers.__getitem__.return_value.parse_to_blocks_off_loop.assert_not_awaited()


@pytest.mark.asyncio
async def test_python_titled_as_go_is_parsed_as_python_by_the_parsing_service(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real client, the real route and the real code parser: the service would take the language from the title."""
    monkeypatch.setenv("USE_PARSING_SERVICE", "true")
    monkeypatch.setattr(IndexingPipeline, "build_reconciliation_context", AsyncMock(return_value=None))
    monkeypatch.setattr(parsing, "acquire_gate_with_backpressure", AsyncMock(return_value=True))
    world = _world("CUSTOM SOURCE", "CODE_FILE", "x.go", "text/x-python", "py")
    world.processor.project_code_blocks_to_graph = AsyncMock(side_effect=_PlannedError)

    async def authenticated(request: Request) -> Request:
        request.state.user = {"token_type": "scoped", "scopes": ["document:parse"], "orgId": world.state["orgId"]}
        return request

    app = FastAPI()
    app.state.parser_registry = ParserRegistry()
    app.state.parser_registry.register("code", ParserProvider.DEFAULT, CodeFileParser())
    app.state.governor = MagicMock()
    app.state.governor.gate.return_value = MagicMock(limit=5, in_use=0)
    app.include_router(parsing.router)
    app.dependency_overrides[authMiddleware] = authenticated
    client = ParsingClient(service_url="http://parsing", max_retries=1)
    monkeypatch.setattr(client, "_make_client", lambda: httpx.AsyncClient(transport=httpx.ASGITransport(app=app)))
    monkeypatch.setattr(client, "_auth_headers", AsyncMock(return_value={}))  # the app above takes any caller
    world.ep.parsing_client = client

    with pytest.raises(_PlannedError):  # the run ends at the projection
        await world.run(_event(
            world, "CUSTOM SOURCE", mime="text/x-python", ext="py", name="x.go", buffer=TEXT, event_type="newRecord",
        ))

    container = world.processor.project_code_blocks_to_graph.await_args.kwargs["block_containers"]
    parsed = {b.code_metadata.language for b in [*container.blocks, *container.block_groups] if b.code_metadata}
    assert parsed == {"python"}


@pytest.mark.asyncio
async def test_no_language_from_the_type_means_none_whatever_the_title(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(processor.code_graph_switch, "CODE_GRAPH_ENABLED", True)
    reader = MagicMock()
    reader._lookup_code_file_path = AsyncMock(return_value=None)

    await Processor.project_code_blocks_to_graph(
        reader, record_id="r", org_id="o", record_group_id=None, connector_id=None, record_name="helpers.go",
        language="", content=TEXT, propagate_failure=True,
    )

    reader.parsers.__getitem__.assert_not_called()


@pytest.mark.asyncio
async def test_a_repository_file_with_no_name_is_still_read_by_its_path(plans: list[routing.CodeFilePlan]) -> None:
    world = _world("GITHUB", "CODE_FILE", "", "text/plain", "")

    async for _ in world.processor.process_code_document("", "rec-1", TEXT, "vr-1", None, file_path="src/a.py"):
        pass
    await world.ep._judge_before_dedup(
        "GITHUB", Route.CODE, "", None, None, {"filePath": "src/a.py"}, TEXT, "FILE",
    )

    assert len(plans) >= 2
    assert {(p.route, p.parser) for p in plans} == {(CodeFileRoute.CODE, "python")}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("title", "cause"),
    [
        ("events.jsonl", SkipCause.NO_PARSER), ("package-lock.json", SkipCause.GENERATED),
        ("poetry.lock", SkipCause.GENERATED), ("app.min.js", SkipCause.GENERATED),
    ],
)
async def test_a_repository_connector_still_skips_by_name(
    plans: list[routing.CodeFilePlan], title: str, cause: SkipCause,
) -> None:
    world = _world("GITHUB", "CODE_FILE", title, "text/plain", title.rsplit(".", 1)[-1])

    async for _ in world.processor.process_code_document(title, "rec-1", TEXT, "vr-1", title.rsplit(".", 1)[-1]):
        pass

    assert [(p.route, p.skip_cause) for p in plans] == [(CodeFileRoute.SKIP, cause)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("title", "route"),
    [
        ("Export format, data.csv", CodeFileRoute.DELIMITED), ("settings.json", CodeFileRoute.STRUCTURED),
        ("deploy.yaml", CodeFileRoute.STRUCTURED),
    ],
)
async def test_a_repository_data_file_keeps_the_reader_of_its_name(
    plans: list[routing.CodeFilePlan], title: str, route: CodeFileRoute,
) -> None:
    world = _world("GITHUB", "CODE_FILE", title, "text/plain", title.rsplit(".", 1)[-1])

    async for _ in world.processor.process_code_document(title, "rec-1", TEXT, "vr-1", title.rsplit(".", 1)[-1]):
        pass

    assert [p.route for p in plans] == [route]
