"""A table purpose served in core answers what the site answers in the pod's process.

The pod holds a handle in the model's place (``TableModelHandle``); ``table_call`` sends the purpose and its string
variables to core, which runs the site's own function with its own model. The answer comes back in the cache's encoding and
is read as a cache hit is read.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from app.exceptions.non_retryable import NonRetryableError
from app.services.paid_calls.accessors import indexing_table_model
from app.services.paid_calls.interface import (
    PaidCallRefused,
    PaidCallsUnavailable,
    TablePurpose,
)
from app.services.paid_calls.table_sites import TableModelHandle, sites, table_call
from app.utils import table_enrichment as te
from app.utils.indexing_helpers import format_rows_with_index
from app.utils.llm import AISettingsUnavailableError, LLMNotConfiguredError
from tests.support.paid_cache import CountingModel
from tests.unit.services.paid_calls.support import (
    Fabric,
    caps,
    grant_context,
    make_world,
    remote_for,
)
from tests.unit.services.paid_calls.table_support import (
    NONE,
    ORG,
    REC,
    Provider,
    in_process,
    install_provider,
    open_remote,
    paid_cache,
)

ROWS = [{"a": "1", "b": 2}, {"a": "3", "b": None}]
KEYS = te.row_keys(ROWS)
GRID = [["1", "2"], ["3", "4"]]
SAMPLE = json.dumps([{"a": "1", "b": "2"}], indent=2)


def variables() -> dict[TablePurpose, dict[str, Any]]:
    return {
        TablePurpose.CSV_HEADER_DETECTION: {"rows_text": "a,b\n1,2\n3,4\n5,6"},
        TablePurpose.CSV_HEADER_GENERATION: {"sample_data": SAMPLE, "column_count": 2, "sample_count": 1},
        TablePurpose.CSV_SUMMARY: {"sample_data": SAMPLE, "headers": str(["a", "b"])},
        TablePurpose.EXCEL_HEADER_DETECTION: {"rows_text": "a | b\n1 | 2\n3 | 4"},
        TablePurpose.EXCEL_HEADER_GENERATION: {"sample_data": SAMPLE, "column_count": 2, "sample_count": 1, "prior": [["x"]]},
        TablePurpose.EXCEL_SUMMARY: {"sample_data": SAMPLE, "headers": str(["a", "b"])},
        TablePurpose.TABLE_FIRST: {
            "row_count": 2, "keyed_rows_data": te.format_rows_with_keys(GRID, KEYS, numbered=True), "keys": list(KEYS),
            "known_headers": None,
        },
        TablePurpose.TABLE_SUMMARY_HEADERS: {
            "row_count": 2, "numbered_rows_data": format_rows_with_index(GRID), "known_headers": ["A", "B"],
        },
        TablePurpose.TABLE_ROWS: {
            "table_summary": "A table.", "row_count": 2, "keyed_rows_data": te.format_rows_with_keys(ROWS, KEYS), "keys": list(KEYS),
        },
    }


def dump(answer: Any) -> Any:  # noqa: ANN401
    return answer.model_dump() if hasattr(answer, "model_dump") else answer


def test_the_cases_cover_every_purpose() -> None:
    assert set(variables()) == set(TablePurpose) == set(sites())


@pytest.mark.parametrize("purpose", list(TablePurpose))
async def test_each_purpose_answers_the_same_in_process_and_remote(monkeypatch: pytest.MonkeyPatch, purpose: TablePurpose) -> None:
    given = variables()[purpose]
    process_provider = install_provider(monkeypatch, Provider())
    with paid_cache(monkeypatch), in_process():
        local = await table_call(CountingModel("indexing"), purpose, dict(given))
    process_calls = process_provider.total

    remote_provider = install_provider(monkeypatch, Provider())
    remote = await open_remote()
    with paid_cache(monkeypatch), remote.record() as record:
        handle = await indexing_table_model(object())
        assert isinstance(handle, TableModelHandle) and handle.record is record
        served = await table_call(handle, purpose, dict(given))
    assert dump(served) == dump(local)
    # Core makes exactly the provider calls the process made, for every purpose: a remote side that regenerated an earlier
    # attempt and landed on the same headers would differ here.
    assert remote_provider.total == process_calls
    assert process_calls == 1


async def test_a_null_answer_stays_null_across_the_wire(monkeypatch: pytest.MonkeyPatch) -> None:
    install_provider(monkeypatch, Provider(behave=lambda *_a: NONE))
    remote = await open_remote()
    with paid_cache(monkeypatch) as store, remote.record():
        handle = await indexing_table_model(object())
        assert await table_call(handle, TablePurpose.TABLE_ROWS, dict(variables()[TablePurpose.TABLE_ROWS])) is None
    assert results(store) == {}


async def test_an_answer_the_site_does_not_store_is_returned_and_not_stored(monkeypatch: pytest.MonkeyPatch) -> None:
    """An incomplete row batch comes back to the pod (the site would return it) and core does not store it."""
    from app.modules.parsers.excel.prompt_template import (
        KeyedRowDescription,
        KeyedRowDescriptions,
    )

    def half(schema: type, _messages: list, _n: int) -> Any:  # noqa: ANN401
        if schema is KeyedRowDescriptions:
            return KeyedRowDescriptions(descriptions=[KeyedRowDescription(key=KEYS[0], description="only the first")])
        return None

    install_provider(monkeypatch, Provider(behave=half))
    remote = await open_remote()
    with paid_cache(monkeypatch) as store, remote.record():
        handle = await indexing_table_model(object())
        served = await table_call(handle, TablePurpose.TABLE_ROWS, dict(variables()[TablePurpose.TABLE_ROWS]))
    assert [d.description for d in served.descriptions] == ["only the first"]
    assert results(store) == {}


def results(store: Any) -> dict:  # noqa: ANN401
    """The stored answers of the paid cache (the run's own manifest is not one)."""
    return {k: v for k, v in store.files.items() if not k[2].startswith("manifests/")}


async def test_the_variables_core_renders_are_the_strings_the_pod_sent_so_the_cache_key_is_the_in_process_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row batch served in core stores its answer under the key the in-process site would have used: a cache written by one
    path is hit by the other (replay, at the purpose level)."""
    install_provider(monkeypatch, Provider())
    given = variables()[TablePurpose.TABLE_ROWS]
    with paid_cache(monkeypatch) as store, in_process():
        await table_call(CountingModel("indexing"), TablePurpose.TABLE_ROWS, dict(given))
    written = dict(store.files)
    assert written

    provider = install_provider(monkeypatch, Provider())
    remote = await open_remote()
    with paid_cache(monkeypatch, store), remote.record():
        handle = await indexing_table_model(object())
        await table_call(handle, TablePurpose.TABLE_ROWS, dict(given))
    assert provider.total == 0, "the remote call replays the in-process cache: 0 provider calls"
    assert results(store) == {k: v for k, v in written.items() if not k[2].startswith("manifests/")}, "and writes nothing new"


@pytest.mark.parametrize(
    ("raised", "expected"),
    [
        (LLMNotConfiguredError("no model"), LLMNotConfiguredError),
        # Unreadable settings are a wait: core answers 503 + Retry-After, the client waits within the call's deadline, and the
        # record is requeued as in process (the class that leaves the calling code is the interface's transient one).
        (AISettingsUnavailableError("unreadable"), PaidCallsUnavailable),
    ],
)
async def test_table_model_raises_what_the_site_raised(raised: Exception, expected: type[Exception]) -> None:
    """The pod gets the same class at the point where the site acquired its model."""

    async def broken(_config: Any, _org: str) -> Any:  # noqa: ANN401
        raise raised

    world = make_world(table_model=broken)
    paid = remote_for(Fabric({"core": world.app}), page_deadline_s=0.05)
    run = await paid.open_run(grant_context(), orphan={})
    with pytest.raises(expected):
        await paid.table_model(run)


async def test_table_model_says_yes_when_core_can_build_a_model() -> None:
    remote = await open_remote()
    assert await remote.paid.table_model(remote.run) is True


async def test_a_model_that_cannot_be_built_stays_an_error_not_a_no(monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(_config: Any, _org: str) -> Any:  # noqa: ANN401
        raise ValueError("the SDK refused the configuration")

    world = make_world(table_model=broken)
    paid = remote_for(Fabric({"core": world.app}))
    run = await paid.open_run(grant_context(), orphan={})
    with pytest.raises(Exception) as raised:
        await paid.table_model(run)
    assert not isinstance(raised.value, (LLMNotConfiguredError,)), "never answered as 'no model' (plain tables)"


async def test_a_foreign_record_never_reads_another_records_table_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    """Record B stored an answer for exactly this input; record A's grant makes the same call and pays for its own."""
    given = variables()[TablePurpose.TABLE_ROWS]
    provider = install_provider(monkeypatch, Provider())
    with paid_cache(monkeypatch) as store, in_process(ORG, "recB"):
        await table_call(CountingModel("indexing"), TablePurpose.TABLE_ROWS, dict(given))
    assert provider.total == 1 and {r for (_o, r, _p) in results(store)} == {"recB"}

    remote = await open_remote()          # the grant is record rec1's
    with paid_cache(monkeypatch, store), remote.record():
        handle = await indexing_table_model(object())
        await table_call(handle, TablePurpose.TABLE_ROWS, dict(given))
    assert provider.total == 2, "record A did not read record B's entry"
    assert {r for (_o, r, _p) in results(store)} == {"recB", REC}


async def test_a_table_purpose_is_refused_when_the_plan_says_plain() -> None:
    from app.services.paid_calls.caps import TablesPlan

    plain = caps(tables=TablesPlan.PLAIN)
    remote = await open_remote(plan=plain)
    with pytest.raises(PaidCallRefused):
        await remote.paid.table_model(remote.run)
    with pytest.raises(PaidCallRefused):
        await remote.paid.table_purpose(remote.run, TablePurpose.CSV_SUMMARY, variables()[TablePurpose.CSV_SUMMARY])
    assert isinstance(NonRetryableError(), Exception)
