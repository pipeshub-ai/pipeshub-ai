"""The ``mails`` schema is kept by generation, as the records schema is (no store).

An older start puts its narrow mail rule back; ArangoDB then checks the whole document on every update, so every later write of
a mail that holds a newer field is refused with errorNum 1620. The guard puts generation ``MAIL_SCHEMA_GENERATION`` back, and a
refused mail write inside the transaction that also writes its record aborts that transaction, so the record never commits
without its mail.
"""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import CollectionNames
from app.exceptions.graph_db_exceptions import RecordSchemaNarrowError
from app.schema.arango.documents import (
    MAIL_SCHEMA_GENERATION,
    RECORD_SCHEMA_GENERATION,
    mail_record_schema,
    record_schema,
)
from app.services.graph_db.arango import record_schema_guard as guard_module
from app.services.graph_db.arango.arango_http_client import (
    ArangoHTTPClient,
    _record_schema_guarded,
)
from app.services.graph_db.arango.record_schema_guard import (
    RecordSchemaGuard,
    generation_of_schema,
)
from tests.support.eventually import until

MAILS = CollectionNames.MAILS.value
MAIL_REFUSAL = '{"error":true,"errorNum":1620,"errorMessage":"Document does not match the mail record schema."}'
RECORD_REFUSAL = '{"error":true,"errorNum":1620,"errorMessage":"Document does not match the record schema."}'
NARROW_MAIL = {"rule": {"type": "object", "additionalProperties": False}}  # what an image before the address fields applies


class Server:
    """The live schemas of ArangoDB, by collection, and the schema writes."""

    def __init__(self, **live: dict[str, Any] | None) -> None:
        self.live: dict[str, dict[str, Any] | None] = dict(live)
        self.puts: list[str] = []

    async def get_collection_schema(self, name: str) -> dict | None:
        return self.live.get(name)

    async def list_running_transactions(self) -> list[dict[str, Any]]:
        return []

    async def update_collection_schema(self, name: str, schema: dict | None = None, timeout: float | None = None) -> bool:
        self.puts.append(name)
        self.live[name] = schema
        return True


class FreeLock:
    async def acquire(self, ttl_ms: int) -> bool:
        return True

    async def renew(self, ttl_ms: int) -> bool:
        return True

    async def release(self) -> None:
        return None


async def _free_lock() -> FreeLock:
    return FreeLock()


def _mail_guard(server: Any) -> RecordSchemaGuard:  # noqa: ANN401
    return RecordSchemaGuard(
        server, logging.getLogger("test"), schema=mail_record_schema, generation=MAIL_SCHEMA_GENERATION,
        collection=MAILS, lock_factory=_free_lock,
    )


class _Client(ArangoHTTPClient):
    """The client with its network replaced; the 1620 hook, the transaction book and the commit check are the real ones."""

    def __init__(self, server: Server, replies: list[Any]) -> None:
        super().__init__("http://x", "u", "p", "db", logging.getLogger("test"))
        self.server, self.replies = server, list(replies)
        self.sent: list[tuple[str, str | None]] = []
        self.aborted: list[str] = []
        self.committed: list[str] = []
        self.record_guard = RecordSchemaGuard(
            server, logging.getLogger("test"), schema=record_schema, generation=RECORD_SCHEMA_GENERATION, lock_factory=_free_lock,
        )
        self.typed_guards = {MAILS: _mail_guard(server)}

    async def _get_session(self) -> Any:  # noqa: ANN401
        raise AssertionError("no network in this test")

    async def get_collection_schema(self, name: str) -> dict | None:
        return await self.server.get_collection_schema(name)

    async def list_running_transactions(self) -> list[dict[str, Any]]:
        return []

    async def update_collection_schema(self, name: str, schema: dict | None = None, timeout: float | None = None) -> bool:
        return await self.server.update_collection_schema(name, schema, timeout)

    async def _abort_record_schema_refused_transaction(self, txn_id: str) -> None:
        self.aborted.append(txn_id)
        assert self.record_guard is not None
        self.record_guard.mark_aborted(txn_id)

    async def commit_transaction(self, txn_id: str) -> None:
        assert self.record_guard is not None
        self.record_guard.check_usable(txn_id)  # what the real commit checks before it is sent
        self.committed.append(txn_id)


@_record_schema_guarded
async def _write(self: _Client, query: str, bind_vars: dict | None = None, txn_id: str | None = None) -> list[Any]:
    """A guarded write (as ``execute_aql`` is) whose answer is scripted."""
    self.sent.append((query, txn_id))
    reply = self.replies.pop(0)
    if isinstance(reply, Exception):
        raise reply
    return reply


def _wide_server() -> Server:
    return Server(records={"rule": {"$comment": f"gen={RECORD_SCHEMA_GENERATION}"}}, **{MAILS: mail_record_schema})


def _narrowed_server() -> Server:
    return Server(records={"rule": {"$comment": f"gen={RECORD_SCHEMA_GENERATION}"}}, **{MAILS: NARROW_MAIL})


class TestTheRefusalIsTheMailSchemas:
    def test_only_the_mail_schema_message_is_the_mail_guards(self) -> None:
        guard = _mail_guard(Server())
        assert guard.refused_by(MAIL_REFUSAL)
        assert not guard.refused_by(RECORD_REFUSAL)
        assert not guard.refused_by('{"errorNum":1620,"errorMessage":"Document does not match the message record schema."}')
        assert not guard.refused_by('{"errorNum":1200,"errorMessage":"Document does not match the mail record schema."}')

    def test_a_mail_refusal_is_not_read_as_the_records_schemas(self) -> None:
        assert not guard_module.is_record_schema_error(MAIL_REFUSAL)


class TestAMailRefusedInsideTheRecordsTransaction:
    async def test_aborts_it_so_the_record_is_not_committed_without_its_mail(self) -> None:
        client = _Client(_narrowed_server(), [[{"_key": "r1"}], Exception(f"Query failed (status=400): {MAIL_REFUSAL}")])

        await _write(client, "UPSERT record", None, "txn-1")
        with pytest.raises(RecordSchemaNarrowError) as raised:
            await _write(client, "UPSERT mail", None, "txn-1")
        assert "1620" in str(raised.value.__cause__)
        assert client.aborted == ["txn-1"]

        with pytest.raises(RecordSchemaNarrowError):
            await client.commit_transaction("txn-1")  # a caller that logged the error and went on
        assert client.committed == []

    async def test_widens_the_mail_schema_and_the_rerun_of_the_same_update_succeeds(self) -> None:
        server = _narrowed_server()
        client = _Client(server, [Exception(MAIL_REFUSAL), [{"_key": "r1"}], [{"_key": "m1"}]])

        with pytest.raises(RecordSchemaNarrowError):
            await _write(client, "UPSERT mail", None, "txn-1")
        mail_guard = client.typed_guards[MAILS]
        assert mail_guard.narrowed
        assert await mail_guard.wait_wide(2.0) is True
        assert generation_of_schema(server.live[MAILS]) == MAIL_SCHEMA_GENERATION
        assert server.puts == [MAILS], "only the mail schema is written"

        await _write(client, "UPSERT record", None, "txn-2")
        await _write(client, "UPSERT mail", None, "txn-2")
        await client.commit_transaction("txn-2")
        assert client.committed == ["txn-2"]


class TestAMailRefusedOutsideATransaction:
    async def test_widens_the_mail_schema_and_sends_the_write_once_more(self) -> None:
        server = _narrowed_server()
        client = _Client(server, [Exception(MAIL_REFUSAL), [1]])

        assert await _write(client, "UPDATE mail") == [1]
        assert len(client.sent) == 2
        assert generation_of_schema(server.live[MAILS]) == MAIL_SCHEMA_GENERATION

    @pytest.mark.parametrize("value", ["a null address", "a 501st recipient"])
    async def test_a_bad_value_under_the_wide_schema_still_fails_for_good(self, value: str) -> None:
        client = _Client(_wide_server(), [Exception(MAIL_REFUSAL), Exception(MAIL_REFUSAL)])

        with pytest.raises(Exception, match="mail record schema") as raised:
            await _write(client, f"UPDATE mail with {value}")
        assert not isinstance(raised.value, RecordSchemaNarrowError)
        assert len(client.sent) == 2


class TestTheMailRuleRefusesBadValues:
    """The wide rule itself: the refusals the test above scripts are the ones ArangoDB would give."""

    @pytest.mark.parametrize(
        "fields",
        [
            {"fromAddress": None},
            {"toAddresses": [f"u{i}@x.com" for i in range(501)]},
        ],
        ids=["null", "501st-recipient"],
    )
    def test_refused(self, fields: dict[str, Any]) -> None:
        from jsonschema import Draft4Validator

        from app.schema.node_schema_registry import adapt_schema

        validator = Draft4Validator(adapt_schema(mail_record_schema))
        assert not validator.is_valid({"threadId": "t", "isParent": False, **fields})


class TestAnOlderStartNarrowsTheMailSchema:
    async def test_the_poll_puts_generation_one_back(self) -> None:
        server = _wide_server()
        guard = _mail_guard(server)
        server.live[MAILS] = NARROW_MAIL  # an older image's start writes its rule over ours

        guard.start(0.01)
        try:
            assert await until(lambda: generation_of_schema(server.live[MAILS]) == MAIL_SCHEMA_GENERATION)
        finally:
            await guard.stop()
        assert server.live[MAILS] is mail_record_schema


class TestTheProviderTable:
    async def _ensure(self, monkeypatch: pytest.MonkeyPatch, live_mails: dict[str, Any] | None) -> tuple[Any, Server, list[RecordSchemaGuard]]:
        from app.services.graph_db.arango import arango_http_provider as module

        server = Server(**{MAILS: live_mails})
        client = AsyncMock()
        client.connect.return_value = True
        client.database_exists.return_value = True
        client.has_collection.return_value = True
        client.has_graph.return_value = True
        client.list_running_transactions.return_value = []
        client.get_collection_schema.side_effect = lambda name: server.live.get(name) if name == MAILS else {"rule": {"$comment": "gen=999"}}
        client.update_collection_schema.side_effect = server.update_collection_schema
        monkeypatch.setattr(module, "ArangoHTTPClient", lambda **_: client)
        monkeypatch.setattr(guard_module, "ArangoLock", lambda *_, **__: FreeLock())
        config = MagicMock()
        config.get_config = AsyncMock(return_value={"url": "http://x", "username": "u", "password": "p", "db": "d"})
        provider = module.ArangoHTTPProvider(logger=logging.getLogger("test"), config_service=config)
        assert await provider.connect()
        try:
            with patch.object(provider, "_ensure_departments_seed", new_callable=AsyncMock):
                await provider.ensure_schema()
            guards = provider._schema_guards()
        finally:
            await provider.disconnect()
        return client, server, guards

    def test_mails_is_a_row(self) -> None:
        from app.services.graph_db.arango.arango_http_provider import (
            TYPED_SCHEMA_GUARDS,
        )

        assert (MAILS, mail_record_schema, MAIL_SCHEMA_GENERATION) in TYPED_SCHEMA_GUARDS

    async def test_a_newer_start_widens_a_narrow_mail_schema_and_the_client_handles_its_refusals(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.services.graph_db.arango.arango_http_provider import (
            TYPED_SCHEMA_GUARDS,
        )

        client, server, guards = await self._ensure(monkeypatch, NARROW_MAIL)

        assert generation_of_schema(server.live[MAILS]) == MAIL_SCHEMA_GENERATION
        # The client holds a guard for every typed collection, not only for mails.
        assert set(client.typed_guards) == {name for name, _, _ in TYPED_SCHEMA_GUARDS}
        assert client.typed_guards[MAILS] in guards, "the poll covers the mail guard"

    async def test_an_older_start_leaves_a_newer_mail_schema_in_place(self, monkeypatch: pytest.MonkeyPatch) -> None:
        newer = {"rule": {"$comment": f"pipeshub-mail-schema gen={MAIL_SCHEMA_GENERATION + 1}"}}
        _, server, _ = await self._ensure(monkeypatch, newer)

        assert server.live[MAILS] is newer and MAILS not in server.puts
