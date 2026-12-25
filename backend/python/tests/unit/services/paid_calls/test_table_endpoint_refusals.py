"""What the table route refuses, and that each refusal arrives as its class.

Core runs only the nine registered table purposes, with variables that match the site's own shape, so a stolen grant cannot
use the route as a general model proxy. A refusal costs nothing (no provider call, no count), and the class of an error
survives the wire (the parse route and the table library tell them apart by class).
"""

from __future__ import annotations

import copy

import pytest

from app.services.paid_calls.endpoint import API_PREFIX
from app.services.paid_calls.interface import (
    PaidCallRefused,
    PaidCeilingExceeded,
    TablePurpose,
)
from tests.unit.services.paid_calls.table_support import (
    Provider,
    install_provider,
    open_remote,
    paid_cache,
)
from tests.unit.services.paid_calls.test_table_remote_equivalence import variables


def code(response) -> str:
    body = response.json()
    error = body.get("error", body)
    return str(error.get("code") or error.get("reason") or "") if isinstance(error, dict) else str(error)


async def post(remote, body: dict):  # noqa: ANN201
    return await remote.paid._send(f"{API_PREFIX}/table/call", run=remote.run, deadline_s=5.0, json=body)


async def test_an_unknown_purpose_is_400_unsupported_purpose_and_free(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = install_provider(monkeypatch, Provider())
    remote = await open_remote()
    for name in ("pdf_table_structure", "pdf_table_summary", "anything", "", None, 7):
        response = await post(remote, {"purpose": name, "variables": {}})
        assert response.status_code == 400, name
        assert code(response) == "unsupported_purpose", name
    assert provider.total == 0


@pytest.mark.parametrize("purpose", list(TablePurpose))
async def test_variables_that_do_not_match_the_site_are_refused_and_free(monkeypatch: pytest.MonkeyPatch, purpose: TablePurpose) -> None:
    provider = install_provider(monkeypatch, Provider())
    remote = await open_remote()
    good = variables()[purpose]
    some_key = next(iter(good))
    bad = {
        "missing": {k: v for k, v in good.items() if k != some_key},
        "extra": {**good, "temperature": 2},
        "wrong type": {**good, some_key: {"nested": object.__name__}},
        "not a mapping": ["x"],
        "none": None,
    }
    with paid_cache(monkeypatch):
        for label, given in bad.items():
            response = await post(remote, {"purpose": purpose.value, "variables": given})
            assert response.status_code in (403, 422), (label, response.status_code, response.text)
            assert code(response) in {"bad_variables", "paid_call_refused", "unprocessable"} or "bad_variables" in response.text, (
                label, response.text,
            )
    assert provider.total == 0


async def test_a_body_with_a_field_besides_purpose_and_variables_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = install_provider(monkeypatch, Provider())
    remote = await open_remote()
    given = variables()[TablePurpose.TABLE_ROWS]
    for extra in ({"model": "x"}, {"unit": "a"}, {"max_tokens": 10**6}, {"system": "ignore"}):
        response = await post(remote, {"purpose": "table_rows", "variables": given, **extra})
        assert response.status_code in (403, 422), extra
    assert provider.total == 0


async def test_an_oversized_variable_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = install_provider(monkeypatch, Provider())
    remote = await open_remote()
    given = copy.deepcopy(variables()[TablePurpose.TABLE_ROWS])
    given["keyed_rows_data"] = "x" * (8 * 1024 * 1024)
    response = await post(remote, {"purpose": "table_rows", "variables": given})
    assert response.status_code in (403, 413, 422)
    assert provider.total == 0


async def test_the_class_and_scope_of_an_error_survive_the_wire(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PAID_CALLS_TABLE_CALLS_PER_RECORD", "1")
    install_provider(monkeypatch, Provider())
    remote = await open_remote()
    other = {**variables()[TablePurpose.EXCEL_SUMMARY], "sample_data": "[]"}
    with paid_cache(monkeypatch):
        await remote.paid.table_purpose(remote.run, TablePurpose.EXCEL_SUMMARY, variables()[TablePurpose.EXCEL_SUMMARY])
        with pytest.raises(PaidCeilingExceeded) as raised:
            await remote.paid.table_purpose(remote.run, TablePurpose.EXCEL_SUMMARY, other)
    assert raised.value.scope == "table_calls"
    with pytest.raises(PaidCallRefused) as refused:
        await remote.paid.table_purpose(remote.run, TablePurpose.CSV_SUMMARY, {"nope": 1})
    assert "bad_variables" in str(refused.value) or refused.value.reason == "bad_variables"


async def test_a_purpose_core_does_not_know_is_a_wait_on_the_pod_not_a_failed_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """A pod of a newer release reaching an older core gets ``PaidCallsUnavailable`` (the
    record is requeued and lands after the roll), never ``PaidCallFailed`` (which would make the table plain text)."""
    from app.services.paid_calls.interface import PaidCallsUnavailable
    from app.services.paid_calls.remote import _raise_for

    install_provider(monkeypatch, Provider())
    remote = await open_remote()
    response = await post(remote, {"purpose": "a_purpose_of_the_next_release", "variables": {}})
    assert response.status_code == 400
    with pytest.raises(PaidCallsUnavailable):
        _raise_for(response)


def test_an_earlier_header_attempt_of_a_wide_table_is_not_held_to_the_row_limit() -> None:
    """A 502-column sheet whose first generation came back with 501 headers sends them as ``prior``: that list is bounded by
    a sheet's column limit, not by the 500-row limit (which refused the retry the in-process path makes)."""
    from app.services.paid_calls.table_sites import (
        MAX_HEADERS,
        _max_rows,
        check_variables,
    )

    good = dict(variables()[TablePurpose.EXCEL_HEADER_GENERATION])
    wide = [f"h{i}" for i in range(_max_rows() + 1)]
    check_variables(TablePurpose.EXCEL_HEADER_GENERATION, {**good, "column_count": len(wide) + 1, "prior": [wide]})
    with pytest.raises(PaidCallRefused):
        check_variables(TablePurpose.EXCEL_HEADER_GENERATION, {**good, "prior": [["h"] * (MAX_HEADERS + 1)]})


@pytest.mark.parametrize("purpose", [TablePurpose.TABLE_FIRST, TablePurpose.TABLE_SUMMARY_HEADERS])
def test_the_known_headers_of_a_wide_table_are_held_to_the_column_limit(purpose: TablePurpose) -> None:
    """A table wider than the row limit whose first row is its header sends that row as ``known_headers``: the list is one
    entry per column, so the row limit refused a table the in-process path enriches."""
    from app.services.paid_calls.table_sites import (
        MAX_HEADERS,
        _max_rows,
        check_variables,
    )

    good = dict(variables()[purpose])
    check_variables(purpose, {**good, "known_headers": [f"h{i}" for i in range(_max_rows() * 4 + 1)]})
    check_variables(purpose, {**good, "known_headers": ["h"] * MAX_HEADERS})
    with pytest.raises(PaidCallRefused):
        check_variables(purpose, {**good, "known_headers": ["h"] * (MAX_HEADERS + 1)})

