"""Past a table ceiling a table gets plain text and the record completes.

Table enrichment is best-effort by contract and the rows are already correct, so a refusal of core is an ordinary failure of
that one call: no retry of the record, no failed record. Core counts each refusal; the counters are core's own (no caller label
bounds anything).
"""

from __future__ import annotations

from typing import Any

import pytest

from app.models.blocks import GroupType
from app.modules.parsers.html_parser.html_to_blocks import HtmlToBlocksConverter
from app.services.paid_calls.endpoint import API_PREFIX
from app.services.paid_calls.interface import PaidCeilingExceeded, TablePurpose
from app.utils import table_enrichment as te
from app.utils.table_enrichment import enhance_tables_with_llm
from tests.unit.services.paid_calls.table_support import (
    LOG,
    Provider,
    install_provider,
    open_remote,
    paid_cache,
)
from tests.unit.services.paid_calls.test_table_formats_equivalence import (
    _config,
    parse_csv,
    shape,
)
from tests.unit.services.paid_calls.test_table_remote_equivalence import KEYS, variables

THREE_TABLES = (
    "<html><body>"
    + "".join(
        f"<h1>T{n}</h1><table><tr><th>Name</th><th>Role</th></tr><tr><td>P{n}</td><td>Lead</td></tr>"
        f"<tr><td>S{n}</td><td>Engineer</td></tr></table>"
        for n in range(3)
    )
    + "</body></html>"
)
THREE_CSV_TABLES = b"a,b\n1,2\n3,4\n5,6\n\n\nc,d\n7,8\n9,10\n11,12\n\n\ne,f\n13,14\n15,16\n17,18\n"


class RefusalSpy:
    """Wraps core's ceilings: counts what it refused, so "core counted" is observed and not assumed."""

    def __init__(self, remote: Any) -> None:  # noqa: ANN401
        self.refused: list[str] = []
        ceilings = remote.world.deps.ceilings
        real = ceilings.charge_table

        async def charge(jti: str, purpose: TablePurpose, *, rows: int = 0) -> None:
            try:
                await real(jti, purpose, rows=rows)
            except PaidCeilingExceeded as exc:
                self.refused.append(exc.scope)
                raise

        ceilings.charge_table = charge


async def test_a_table_over_the_ceiling_gets_plain_text_and_the_record_completes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Blocks: 1 call allowed, 3 tables: 1 enriched, 2 plain; the record completes; core counted the refusals."""
    monkeypatch.setenv("PAID_CALLS_TABLE_CALLS_PER_RECORD", "1")
    provider = install_provider(monkeypatch, Provider())
    remote = await open_remote()
    spy = RefusalSpy(remote)
    container = HtmlToBlocksConverter().convert(THREE_TABLES)
    with paid_cache(monkeypatch), remote.record():
        from app.services.paid_calls.accessors import indexing_table_model

        handle = await indexing_table_model(object())
        stats = await enhance_tables_with_llm(container, _config(), LOG, llm=handle)
    groups = [g for g in container.block_groups if g.type == GroupType.TABLE]
    summaries = [g.data["table_summary"] for g in groups]
    assert len(groups) == 3
    assert summaries.count("A table.") == 1, summaries
    assert sum(1 for s in summaries if s.startswith("A table with ")) == 2, summaries
    assert provider.total == 1, "nothing was retried past the refusal"
    assert len(spy.refused) >= 2 and set(spy.refused) == {"table_calls"}
    assert stats.attempted == 3


async def test_a_csv_with_three_tables_over_the_ceiling_completes_with_plain_tables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PAID_CALLS_TABLE_CALLS_PER_RECORD", "1")
    provider = install_provider(monkeypatch, Provider())
    remote = await open_remote()
    spy = RefusalSpy(remote)
    with paid_cache(monkeypatch), remote.record():
        out = await parse_csv(THREE_CSV_TABLES, "b.csv")
    # ``table_calls`` counts the eight purposes other than ``table_rows``: one header detection was allowed, the rest refused
    assert [c for c in provider.calls if c != "KeyedRowDescriptions"] == ["CSVHeaderDetection"]
    assert spy.refused and set(spy.refused) == {"table_calls"}, "core refused and counted the calls past the ceiling"
    assert out.count("A table with ") >= 2, "the tables past the ceiling have the plain summary"


async def test_a_refusal_is_a_failure_of_that_call_not_a_failed_model_that_retries_the_record(monkeypatch: pytest.MonkeyPatch) -> None:
    """The negative control: if the table adapter let ``PaidCeilingExceeded`` through (it is a ``NonRetryableError``), the
    whole record would fail; it must come back as an ordinary failure of one call."""
    from app.services.paid_calls.interface import TableCeilingReached
    from app.services.paid_calls.table_sites import table_call

    monkeypatch.setenv("PAID_CALLS_TABLE_CALLS_PER_RECORD", "1")
    install_provider(monkeypatch, Provider())
    remote = await open_remote()
    with paid_cache(monkeypatch), remote.record():
        from app.services.paid_calls.accessors import indexing_table_model

        handle = await indexing_table_model(object())
        await table_call(handle, TablePurpose.CSV_SUMMARY, dict(variables()[TablePurpose.CSV_SUMMARY]))
        other = {**variables()[TablePurpose.EXCEL_SUMMARY], "sample_data": "[]"}      # not a cache hit: a miss to be counted
        with pytest.raises(TableCeilingReached):
            await table_call(handle, TablePurpose.EXCEL_SUMMARY, other)


async def test_a_csv_whose_sample_is_over_the_size_limit_gets_plain_text_and_the_record_completes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Header detection samples ten rows without an overall bound: wide, long cells pass core's size limit. That table
    gets plain text and the record completes; before, core's refusal was final and failed the record."""
    provider = install_provider(monkeypatch, Provider())
    remote = await open_remote()
    cell = "x" * 100_000
    content = ("a,b,c,d,e\n" + "".join(",".join([cell] * 5) + "\n" for _ in range(10))).encode()
    with paid_cache(monkeypatch), remote.record():
        await parse_csv(content, "wide.csv")
    assert "CSVHeaderDetection" not in provider.calls, "the oversized sample was not sent"


async def test_a_too_large_table_call_is_not_sent_and_degrades_like_the_ceiling(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.paid_calls.interface import (
        PaidCallRefused,
        TableCeilingReached,
        TableTooLarge,
    )
    from app.services.paid_calls.table_sites import MAX_VARIABLE_CHARS, table_call

    provider = install_provider(monkeypatch, Provider())
    remote = await open_remote()
    sent: list[str] = []
    real = remote.paid.table_purpose

    async def spy(run: Any, purpose: TablePurpose, given: dict) -> Any:  # noqa: ANN401
        sent.append(purpose.value)
        return await real(run, purpose, given)

    monkeypatch.setattr(remote.paid, "table_purpose", spy)
    with paid_cache(monkeypatch), remote.record():
        from app.services.paid_calls.accessors import indexing_table_model

        handle = await indexing_table_model(object())
        big = {"rows_text": "x" * (MAX_VARIABLE_CHARS + 1)}
        with pytest.raises(TableTooLarge) as caught:
            await table_call(handle, TablePurpose.CSV_HEADER_DETECTION, big)
        assert isinstance(caught.value, TableCeilingReached), "the parsers' and the all-failed rule's plain-text path"
        assert sent == [] and provider.total == 0

        async def refuses(reason: str) -> Any:  # noqa: ANN401
            async def answer(*_a: Any, **_k: Any) -> Any:  # noqa: ANN401
                raise PaidCallRefused(reason)
            return answer

        small = dict(variables()[TablePurpose.CSV_SUMMARY])
        monkeypatch.setattr(remote.paid, "table_purpose", await refuses("variables_too_large"))
        with pytest.raises(TableTooLarge):
            await table_call(handle, TablePurpose.CSV_SUMMARY, small)
        monkeypatch.setattr(remote.paid, "table_purpose", await refuses("bad_variables"))
        with pytest.raises(PaidCallRefused) as refused:
            await table_call(handle, TablePurpose.CSV_SUMMARY, small)
        assert not isinstance(refused.value, TableTooLarge), "any other refusal stays final"


def test_tables_that_all_reached_the_ceiling_are_not_a_failed_model() -> None:
    """With a ceiling of one call, a one-table record can spend it on an unusable answer and have its follow-up refused:
    every table then "failed", and the all-failed escalation must not make that an error of the record. A model that
    failed on another table still escalates."""
    from app.services.paid_calls.interface import PaidCallFailed, TableCeilingReached

    ceiling = TableCeilingReached("table_calls")
    try:
        raise RuntimeError("table failed") from ceiling
    except RuntimeError as wrapped:
        chained = wrapped
    assert te._model_failed([ceiling, chained]) is None
    outage = PaidCallFailed("model failed")
    assert te._model_failed([ceiling, outage]) is outage


async def test_no_caller_field_moves_a_ceiling(monkeypatch: pytest.MonkeyPatch) -> None:
    """A rotating ``unit`` label is refused; 1-row batches stop at the row ceiling; the same batch 50 times is one
    count (the repeats are memo hits)."""
    monkeypatch.setenv("PAID_CALLS_TABLE_ROWS_PER_RECORD", "5")
    provider = install_provider(monkeypatch, Provider())
    remote = await open_remote()
    given = variables()[TablePurpose.TABLE_ROWS]

    # a label of the caller's: refused, and it spent nothing
    for label in ("a", "b", "c"):
        response = await remote.paid._send(
            f"{API_PREFIX}/table/call", run=remote.run, deadline_s=5.0,
            json={"purpose": "table_rows", "variables": given, "unit": label},
        )
        assert response.status_code == 403
    assert provider.total == 0

    with paid_cache(monkeypatch):
        for _ in range(50):                      # the same batch 50 times: one provider call, one count
            await remote.paid.table_purpose(remote.run, TablePurpose.TABLE_ROWS, dict(given))
        assert provider.total == 1
        carried = remote.world.deps.ceilings._counters._n["pcc:jti1:t:rows"]
        assert carried == len(KEYS)

        refused = 0
        for n in range(20):                      # 1-row batches that differ: the row counter stops them
            one = {**given, "row_count": 1, "keys": [te.row_keys([{"c": n}])[0]], "keyed_rows_data": f"[ABCD]: {n}"}
            try:
                await remote.paid.table_purpose(remote.run, TablePurpose.TABLE_ROWS, one)
            except PaidCeilingExceeded as exc:
                assert exc.scope == "table_rows"
                refused += 1
    assert refused >= 10, refused


def test_the_label_the_round_four_build_took_is_gone_from_the_interface() -> None:
    import inspect

    from app.services.paid_calls import interface
    from app.services.paid_calls.ceilings import SpendCeilings

    assert not hasattr(interface, "TablePayload") and not hasattr(interface, "TableResult")
    assert list(inspect.signature(SpendCeilings.charge_table).parameters) == ["self", "jti", "purpose", "rows"]
    assert shape is not None
