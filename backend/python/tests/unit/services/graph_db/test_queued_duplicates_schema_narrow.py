"""A schema refusal inside the duplicate promotion is raised, not turned into "no copy was promoted".

``update_queued_duplicates_status`` samples whether the live records schema declares the owed fields, builds the copies' payload and the
reference's bookkeeping (with the reconcile token) by that one answer, and writes them. If the schema is narrower when the write runs, the
store refuses it with ``RecordSchemaNarrowError``, which its owner runs again; returning -1 instead leaves the copies QUEUED with nothing to retry them.
"""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.exceptions.graph_db_exceptions import RecordSchemaNarrowError
from app.modules.pipeline import parser_identity
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider

pytestmark = pytest.mark.asyncio

REF = {"_key": "ref", "md5Checksum": "m", "sizeInBytes": 3, "orgId": "o", "indexingStatus": "COMPLETED", "virtualRecordId": "v"}
COPY = {"_key": "copy", "md5Checksum": "m", "sizeInBytes": 3, "orgId": "o", "indexingStatus": "QUEUED"}


def _provider(*, owed: bool, monkeypatch: pytest.MonkeyPatch) -> tuple[ArangoHTTPProvider, AsyncMock]:
    provider = ArangoHTTPProvider.__new__(ArangoHTTPProvider)
    provider.logger = logging.getLogger("t")
    provider.http_client = MagicMock()
    provider.http_client.execute_aql = AsyncMock(side_effect=[[REF], [COPY]])
    provider.accepts_owed_copy_fields = AsyncMock(return_value=owed)             # type: ignore[method-assign]
    provider._promote_queued_copies = AsyncMock(return_value=1)                  # type: ignore[method-assign]
    batch = AsyncMock(return_value=True)
    provider.batch_update_nodes = batch                                          # type: ignore[method-assign]
    monkeypatch.setattr(parser_identity, "promotion_plan", AsyncMock(return_value=None))
    return provider, batch


@pytest.mark.parametrize("stage", ["bookkeeping", "promotion"])
async def test_a_schema_refusal_in_either_write_is_raised_for_its_owner_to_run_again(stage: str, monkeypatch: pytest.MonkeyPatch) -> None:
    provider, batch = _provider(owed=True, monkeypatch=monkeypatch)
    refusal = RecordSchemaNarrowError("the records schema is narrower than this process's")
    if stage == "bookkeeping":
        batch.side_effect = refusal
    else:
        provider._promote_queued_copies.side_effect = refusal                    # type: ignore[attr-defined]
    with pytest.raises(RecordSchemaNarrowError):
        await provider.update_queued_duplicates_status("ref", "COMPLETED", "v", run_md5="m")


async def test_the_token_follows_the_one_answer_the_payload_was_built_with(monkeypatch: pytest.MonkeyPatch) -> None:
    for owed in (True, False):
        provider, batch = _provider(owed=owed, monkeypatch=monkeypatch)
        assert await provider.update_queued_duplicates_status("ref", "COMPLETED", "v", run_md5="m") == 1
        bookkeeping = batch.await_args.args[0][0]
        assert ("duplicateReconcileToken" in bookkeeping) is owed, bookkeeping
    assert provider.accepts_owed_copy_fields.await_count == 1                    # type: ignore[attr-defined]


async def test_other_failures_still_answer_minus_one(monkeypatch: pytest.MonkeyPatch) -> None:
    provider, batch = _provider(owed=True, monkeypatch=monkeypatch)
    batch.side_effect = RuntimeError("boom")
    assert await provider.update_queued_duplicates_status("ref", "COMPLETED", "v", run_md5="m") == -1


async def test_a_schema_read_that_throws_raises_and_is_not_remembered_as_narrow() -> None:
    provider = ArangoHTTPProvider.__new__(ArangoHTTPProvider)
    provider._owed_schema_accepted = False
    provider._owed_schema_recheck_at = 0.0
    provider.http_client = MagicMock()
    provider.http_client.get_collection_schema = AsyncMock(side_effect=[RuntimeError("down"), {"rule": {"properties": {}}}, {}])
    with pytest.raises(RuntimeError):
        await provider.accepts_owed_copy_fields()
    assert provider._owed_schema_recheck_at == 0.0 and provider._owed_schema_accepted is False   # nothing was cached as "narrow"
    assert await provider.accepts_owed_copy_fields() is False                                    # a schema that was read and lacks the fields: no
    provider._owed_schema_recheck_at = 0.0
    assert await provider.accepts_owed_copy_fields() is True                                     # no validation rule refuses nothing
