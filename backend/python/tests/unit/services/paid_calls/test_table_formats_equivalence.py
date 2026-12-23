"""A table format parsed as a remote record equals the same parse in process.

Each case parses one format twice against a counting provider: in process (the model in hand, today's route) and as a remote
record (the pod holds a handle; core runs every table site). The output container, the provider request count and the stored
keys must be equal; then the remote parse is replayed against the cache the in-process parse wrote and must pay nothing.
"""

from __future__ import annotations

import io
import logging
import re
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from docling_core.types.doc.document import DoclingDocument
from openpyxl import Workbook

from app.core.org_context import for_org
from app.modules.parsers.csv.csv_parser import CSVParser
from app.modules.parsers.excel.excel_parser import ExcelParser
from app.modules.parsers.html_parser.docling_html_parser import DoclingHtmlParser
from app.modules.parsers.html_parser.html_to_blocks import HtmlToBlocksConverter
from app.modules.parsers.pdf.docling_processor import DoclingProcessor
from app.services.paid_calls.caps import AiMode, TablesPlan
from app.utils.table_enrichment import enhance_tables_with_llm
from tests.support.paid_cache import CountingModel
from tests.unit.services.paid_calls.support import caps
from tests.unit.services.paid_calls.table_support import (
    LOG,
    ORG,
    Provider,
    in_process,
    install_provider,
    open_remote,
    paid_cache,
)

ROWS = [["Product", "Price", "Region"], ["Kelpie K5", 1200, "EU"], ["Kelpie K3", 800, "US"], ["Dingo D1", 450, "EU"]]
CSV_BYTES = "\n".join(",".join(str(c) for c in row) for row in ROWS).encode()
TSV_BYTES = "\n".join("\t".join(str(c) for c in row) for row in ROWS).encode()
HTML = (
    "<html><body><h1>Team</h1><table><tr><th>Name</th><th>Role</th></tr>"
    "<tr><td>Priya</td><td>Lead</td></tr><tr><td>Sam</td><td>Engineer</td></tr></table></body></html>"
)


def xlsx() -> bytes:
    book = Workbook()
    for row in ROWS:
        book.active.append(row)
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def shape(container: Any) -> str:  # noqa: ANN401
    """The container as JSON, with the random ids every parse mints replaced (they are the only legitimate difference)."""
    return _UUID.sub("<id>", container.model_dump_json())


def _config() -> MagicMock:
    config = MagicMock()
    config.get_config = AsyncMock(return_value={})
    return config


async def parse_csv(content: bytes, name: str, config: dict | None = None) -> str:
    result = await CSVParser(config_service=_config()).parse(content, name, config or {})
    return shape(result.block_container)


async def parse_xlsx(config: dict | None = None) -> str:
    result = await ExcelParser(LOG, _config()).parse(xlsx(), "b.xlsx", config or {})
    return shape(result.block_container)


async def parse_blocks() -> str:
    container = HtmlToBlocksConverter().convert(HTML)
    await enhance_tables_with_llm(container, _config(), LOG)
    return shape(container)


async def parse_docling_html() -> str:
    from app.modules.parsers.pdf import docling_processor

    docling_processor._get_converter.cache_clear()
    parsed = await DoclingHtmlParser(LOG, None).parse(HTML.encode(), "t.html")
    doc = DoclingDocument.model_validate_json(parsed.raw_document)
    return shape(await DoclingProcessor(logger=LOG, config=_config()).create_blocks(doc))


async def parse_docling_markdown(markdown: str) -> str:
    """A page's markdown through Docling (``.md``), as the OCR path hands it over, then the blocks with their tables."""
    from app.modules.parsers.pdf import docling_processor

    docling_processor._get_converter.cache_clear()
    processor = DoclingProcessor(logger=LOG, config=_config())
    doc = await processor.parse_document("page.md", markdown.encode())
    return shape(await processor.create_blocks(doc))


CASES = {
    "csv": lambda: parse_csv(CSV_BYTES, "b.csv"),
    "tsv": lambda: parse_csv(TSV_BYTES, "b.tsv"),
    "xlsx": lambda: parse_xlsx(),
    "blocks": lambda: parse_blocks(),
    "docling-html": lambda: parse_docling_html(),
}


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch) -> CountingModel:
    """The model core and the in-process parse both acquire; building one anywhere else is a failure of the test."""
    counting = CountingModel("indexing")

    async def get_llm(*_a: Any, **_k: Any) -> tuple[CountingModel, dict]:  # noqa: ANN401
        return counting, {}

    monkeypatch.setattr("app.utils.llm.get_llm_for_role", get_llm)
    return counting


@pytest.mark.parametrize("case", list(CASES))
async def test_a_remote_record_equals_the_in_process_parse_and_replays_its_cache(
    monkeypatch: pytest.MonkeyPatch, model: CountingModel, case: str,
) -> None:
    """Identical output, no extra provider request, 0 provider requests on replay."""
    local_provider = install_provider(monkeypatch, Provider())
    with paid_cache(monkeypatch) as local_store, in_process():
        local = await CASES[case]()
    assert local_provider.total >= 1, "the case does not reach the model"
    local_files = {k for k in local_store.files if not k[2].startswith("manifests/")}

    remote_provider = install_provider(monkeypatch, Provider())
    remote = await open_remote(model=model)
    with paid_cache(monkeypatch) as remote_store, remote.record():
        served = await CASES[case]()
    assert served == local
    assert remote_provider.total == local_provider.total
    assert {k for k in remote_store.files if not k[2].startswith("manifests/")} == local_files

    replay_provider = install_provider(monkeypatch, Provider())
    replay = await open_remote(model=model, jti="jti-replay")
    with paid_cache(monkeypatch, local_store), replay.record():
        replayed = await CASES[case]()
    assert replayed == local
    assert replay_provider.total == 0, "the cache the in-process parse wrote is hit in full"


async def test_an_update_pays_only_for_new_rows(monkeypatch: pytest.MonkeyPatch, model: CountingModel) -> None:
    """Rows an update keeps (``table_row_memory``) are still kept when the table's model is a handle, so only the
    new rows are paid for."""
    from app.utils import table_enrichment as te
    from app.utils.table_row_memory import StoredTable

    log = logging.getLogger("t")
    old = [{"a": "1", "b": "2"}, {"a": "3", "b": "4"}]
    new = [*old, {"a": "5", "b": "6"}]
    provider = install_provider(monkeypatch, Provider())
    with paid_cache(monkeypatch), in_process():
        await te.describe_row_dicts(model, old, "A table.", log)
    first = provider.total

    remote_provider = install_provider(monkeypatch, Provider())
    remote = await open_remote(model=model)
    with paid_cache(monkeypatch), remote.record():
        from app.services.paid_calls.accessors import indexing_table_model

        handle = await indexing_table_model(object())
        texts = await te.describe_row_dicts(handle, new, "A table.", log)
    assert len(texts) == 3 and remote_provider.total == first
    assert StoredTable is not None


@pytest.mark.parametrize("plan_tables", [TablesPlan.ALLOWED, TablesPlan.PLAIN])
@pytest.mark.parametrize("skip", [False, True])
async def test_mode_and_skip_keep_todays_order(monkeypatch: pytest.MonkeyPatch, model: CountingModel, plan_tables, skip: bool) -> None:
    """The mode's table decision (``caps.tables``) and the caller's ``skip_table_enrichment`` are applied in today's
    order, in each of the four combinations, so a record gives the output the in-process parse gives: a model is asked only
    when the mode allows it and the caller did not skip."""
    from tests.unit.modules.pipeline.ai_mode_support import FakeAiConfig, use_gate

    config = {"skip_table_enrichment": True} if skip else {}
    use_gate(FakeAiConfig("cloud" if plan_tables is TablesPlan.ALLOWED else "cpu"))
    local_provider = install_provider(monkeypatch, Provider())
    with paid_cache(monkeypatch), in_process(), for_org(ORG, job="test"):
        local = await parse_csv(CSV_BYTES, "b.csv", config)

    remote_provider = install_provider(monkeypatch, Provider())
    remote = await open_remote(model=model, plan=caps(tables=plan_tables, mode=AiMode.CLOUD if plan_tables is TablesPlan.ALLOWED else AiMode.PRIVATE))
    with paid_cache(monkeypatch), remote.record():
        served = await parse_csv(CSV_BYTES, "b.csv", config)
    assert served == local
    assert remote_provider.total == local_provider.total
    assert (local_provider.total > 0) == (plan_tables is TablesPlan.ALLOWED and not skip)


@pytest.mark.parametrize("case", ["csv", "xlsx", "blocks", "docling-html"])
async def test_a_remote_record_reads_no_ai_setting_and_builds_no_model(monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    """In a remote record the pod reads no ``aiModels``, no AI mode and builds no model."""

    def forbidden(name: str) -> Any:  # noqa: ANN401
        async def raiser(*_a: Any, **_k: Any) -> None:  # noqa: ANN401
            raise AssertionError(f"the pod called {name} in a remote record")

        return raiser

    install_provider(monkeypatch, Provider())
    remote = await open_remote(model=CountingModel("indexing"))
    config_reads: list[str] = []

    async def get_config(path: str, *_a: Any, **_k: Any) -> dict:  # noqa: ANN401
        config_reads.append(path)
        return {}

    pod_config = MagicMock()
    pod_config.get_config = get_config
    monkeypatch.setattr("app.utils.llm.get_llm_for_role", forbidden("get_llm_for_role"))
    monkeypatch.setattr("app.modules.pipeline.ai_mode.indexing_mode", forbidden("indexing_mode"))
    monkeypatch.setattr("app.modules.pipeline.ai_mode.indexing_allows", forbidden("indexing_allows"))
    with paid_cache(monkeypatch), remote.record(), patch(f"{__name__}._config", lambda: pod_config):
        await CASES[case]()
    assert config_reads == [], config_reads
