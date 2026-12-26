"""An endpoint that goes away in the middle of a record fails the record transient.

The paid-call code is written to survive a failing model: a page is retried and given up, a table falls back to plain text. An
error of the interface is not a failing model. With the endpoint gone after the first call, the record must end with
``PaidCallsUnavailable`` (the route answers 424), never with empty pages or plain tables.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.modules.parsers.excel.prompt_template import (
    KeyedRowDescription,
    TableEnrichment,
)
from app.services.paid_calls.accessors import indexing_table_model
from app.services.paid_calls.interface import PaidCallsUnavailable
from tests.support.table_model import keyed_rows
from tests.unit.services.paid_calls.table_support import (
    Provider,
    install_provider,
    open_remote,
    paid_cache,
)
from tests.unit.services.paid_calls.test_table_formats_equivalence import (
    CASES,
    parse_blocks,
)


def goes_away_after_the_first_call(remote: Any) -> Any:  # noqa: ANN401
    """A ``Provider.behave``: the first provider call is answered, and the endpoint is gone from then on."""

    def behave(schema: type, messages: list, n: int) -> Any:  # noqa: ANN401
        if n == 1:
            remote.fabric._asgi.clear()
            if schema is TableEnrichment:
                # A first answer without a summary or headers: the library asks the second question of the table.
                rows = keyed_rows(messages)
                return TableEnrichment(
                    summary="", headers=[], header_row_count=0,
                    descriptions=[KeyedRowDescription(key=k, description="d") for k, _r in rows],
                )
        return None

    return behave


@pytest.mark.parametrize("case", ["csv", "tsv", "xlsx", "blocks", "docling-html"])
async def test_the_endpoint_gone_mid_tables_fails_the_record_transient(monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    """Between two calls of one table, for each table format: no table gets plain text."""
    remote = await open_remote(page_deadline_s=0.05)
    provider = install_provider(monkeypatch, Provider(behave=goes_away_after_the_first_call(remote)))
    with paid_cache(monkeypatch), remote.record(), pytest.raises(PaidCallsUnavailable):
        await CASES[case]()
    assert provider.total == 1, "the first call was served; nothing was paid after the endpoint went away"


async def test_the_endpoint_gone_before_the_model_is_acquired_fails_the_record_transient(monkeypatch: pytest.MonkeyPatch) -> None:
    """The record's table model is asked for once; an endpoint that is gone then is the same transient failure, not a
    record without a model (which would index every table as plain text)."""
    remote = await open_remote(page_deadline_s=0.05)
    remote.fabric._asgi.clear()
    install_provider(monkeypatch, Provider())
    with remote.record(), pytest.raises(PaidCallsUnavailable):
        await indexing_table_model(object())


async def test_a_table_the_library_would_have_degraded_is_not_degraded_when_core_is_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The negative control of p1: ``enhance_tables_with_llm`` turns every ordinary failure of a table into plain text; the
    same call with the endpoint gone raises instead."""
    remote = await open_remote(page_deadline_s=0.05)
    install_provider(monkeypatch, Provider())
    with paid_cache(monkeypatch), remote.record():
        handle = await indexing_table_model(object())          # acquired while core was up
        remote.fabric._asgi.clear()
        from app.models.blocks import GroupType  # noqa: F401
        from app.modules.parsers.html_parser.html_to_blocks import HtmlToBlocksConverter
        from app.utils.table_enrichment import enhance_tables_with_llm
        from tests.unit.services.paid_calls.test_table_formats_equivalence import (
            HTML,
            LOG,
            _config,
        )

        container = HtmlToBlocksConverter().convert(HTML)
        with pytest.raises(PaidCallsUnavailable):
            await enhance_tables_with_llm(container, _config(), LOG, llm=handle)
    assert parse_blocks is not None
