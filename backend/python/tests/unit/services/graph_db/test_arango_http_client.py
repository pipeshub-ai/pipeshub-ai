"""
Unit tests for ArangoHTTPClient (app/services/graph_db/arango/arango_http_client.py).

Tests cover:
- __init__: attribute initialization, URL normalization
- _get_session: event loop detection, session recreation on loop change, reuse
- connect: success, failure
- disconnect: with session, without session
- _check_response_for_errors: dict error, list with errors, no errors
- database_exists: found, not found (asked through the database itself, never _system)
- create_database: success, conflict, failure
- get_document: found, not found, error
- create_document: success, conflict, error
- update_document: success, error
- delete_document: success, error
- execute_aql: success, cursor pagination, query error
- batch_insert_documents: success with overwrite, without overwrite, error
- batch_delete_documents: success, partial not-found, real errors, empty
- create_edge / delete_edge
- collection_exists / create_collection
- begin_transaction / commit_transaction / abort_transaction
- ensure_persistent_index
- update_collection_schema: success, already configured, failure
- has_collection / has_graph
- _handle_response helper
"""

import asyncio
import logging
import threading
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from yarl import URL

from app.services.graph_db.arango.arango_http_client import (
    ARANGO_ERROR_DOCUMENT_NOT_FOUND,
    ARANGO_ERROR_SCHEMA_DUPLICATE,
    DEFAULT_POOL_LIMIT,
    ArangoHTTPClient,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_logger():
    return MagicMock(spec=logging.Logger)


@pytest.fixture
def client(mock_logger):
    return ArangoHTTPClient(
        base_url="http://localhost:8529",
        username="root",
        password="secret",
        database="test_db",
        logger=mock_logger,
    )


class MockResponse:
    """Async context manager mock for aiohttp response."""

    def __init__(self, status, json_data=None, text_data=""):
        self.status = status
        self._json = json_data
        self._text = text_data

    async def json(self):
        return self._json

    async def text(self):
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass


# ---------------------------------------------------------------------------
# __init__
# ---------------------------------------------------------------------------


class TestInit:
    def test_attributes(self, client):
        assert client.base_url == "http://localhost:8529"
        assert client.database == "test_db"
        assert client.username == "root"
        assert client.password == "secret"
        assert client._sessions == {}

    def test_url_trailing_slash_stripped(self, mock_logger):
        c = ArangoHTTPClient(
            base_url="http://localhost:8529/",
            username="root",
            password="pass",
            database="db",
            logger=mock_logger,
        )
        assert c.base_url == "http://localhost:8529"


# ---------------------------------------------------------------------------
# _get_session
# ---------------------------------------------------------------------------


class TestGetSession:
    @pytest.mark.asyncio
    async def test_creates_new_session(self, client) -> None:
        with patch("app.services.graph_db.arango.arango_http_client.aiohttp.ClientSession") as mock_cls:
            mock_cls.return_value = MagicMock(closed=False)
            session = await client._get_session()
            assert session is mock_cls.return_value
            assert client._sessions[asyncio.get_running_loop()] is session

    @pytest.mark.asyncio
    async def test_reuses_existing_session(self, client) -> None:
        with patch("app.services.graph_db.arango.arango_http_client.aiohttp.ClientSession") as mock_cls:
            mock_cls.return_value = MagicMock(closed=False)
            s1 = await client._get_session()
            s2 = await client._get_session()
            assert s1 is s2
            assert mock_cls.call_count == 1

    @pytest.mark.asyncio
    async def test_recreates_closed_session(self, client):
        """A session that was closed is replaced on the same loop."""
        mock_old_session = AsyncMock(closed=True)
        client._sessions[asyncio.get_running_loop()] = mock_old_session

        with patch("app.services.graph_db.arango.arango_http_client.aiohttp.ClientSession") as mock_cls:
            mock_new_session = MagicMock()
            mock_cls.return_value = mock_new_session
            session = await client._get_session()
            assert session is mock_new_session

    @pytest.mark.asyncio
    async def test_keeps_other_loops_session_open(self, client):
        """A call from a new loop must not close the session of another live loop."""
        other_loop = MagicMock()
        other_loop.is_closed.return_value = False
        mock_other_session = AsyncMock()
        client._sessions[other_loop] = mock_other_session

        with patch("app.services.graph_db.arango.arango_http_client.aiohttp.ClientSession") as mock_cls:
            mock_new_session = MagicMock()
            mock_cls.return_value = mock_new_session
            session = await client._get_session()
            assert session is mock_new_session
            mock_other_session.close.assert_not_awaited()
            assert client._sessions[other_loop] is mock_other_session

    @pytest.mark.asyncio
    async def test_session_pool_capped_at_default(self, client):
        session = await client._get_session()
        try:
            assert session.connector.limit == DEFAULT_POOL_LIMIT == 100
        finally:
            await client.disconnect()

    @pytest.mark.asyncio
    async def test_session_pool_capped_at_custom_limit(self, mock_logger):
        c = ArangoHTTPClient(
            base_url="http://localhost:8529",
            username="root",
            password="secret",
            database="test_db",
            logger=mock_logger,
            pool_limit=7,
        )
        session = await c._get_session()
        try:
            assert session.connector.limit == 7
        finally:
            await c.disconnect()

    @pytest.mark.asyncio
    async def test_forgets_sessions_of_closed_loops(self, client):
        dead_loop = MagicMock()
        dead_loop.is_closed.return_value = True
        client._sessions[dead_loop] = AsyncMock()

        with patch("app.services.graph_db.arango.arango_http_client.aiohttp.ClientSession"):
            await client._get_session()
            assert dead_loop not in client._sessions

    @pytest.mark.asyncio
    async def test_a_closed_session_is_replaced(self, client) -> None:
        first, second = MagicMock(closed=False), MagicMock(closed=False)
        with patch("app.services.graph_db.arango.arango_http_client.aiohttp.ClientSession", side_effect=[first, second]):
            assert await client._get_session() is first
            first.closed = True
            assert await client._get_session() is second

    def test_each_event_loop_keeps_its_own_session_open(self, client) -> None:
        """Two worker loops taking turns must never close each other's session."""
        with patch("app.services.graph_db.arango.arango_http_client.aiohttp.ClientSession", side_effect=lambda **_: MagicMock(closed=False, close=AsyncMock())):
            loop_a, loop_b = asyncio.new_event_loop(), asyncio.new_event_loop()
            try:
                a1 = loop_a.run_until_complete(client._get_session())
                b1 = loop_b.run_until_complete(client._get_session())
                a2 = loop_a.run_until_complete(client._get_session())
            finally:
                loop_a.close()
                loop_b.close()
        assert a1 is a2 and a1 is not b1
        a1.close.assert_not_called()
        b1.close.assert_not_called()


# ---------------------------------------------------------------------------
# connect
# ---------------------------------------------------------------------------


class TestConnect:
    @pytest.mark.asyncio
    async def test_connect_success(self, client):
        mock_resp = MockResponse(200, json_data={"version": "3.11.0"})
        mock_session = MagicMock()
        mock_session.get.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.connect()
            assert result is True

    @pytest.mark.asyncio
    async def test_connect_asks_through_the_database_not_system(self, client) -> None:
        mock_session = MagicMock()
        mock_session.get.return_value = MockResponse(200, json_data={"version": "3.12.4"})
        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            assert await client.connect() is True
        assert mock_session.get.call_args.args[0] == "http://localhost:8529/_db/test_db/_api/version"

    @pytest.mark.asyncio
    async def test_connect_before_the_database_exists(self, client) -> None:
        # an administrator's login on a new server: the provider creates the database next
        mock_session = MagicMock()
        mock_session.get.return_value = MockResponse(
            404, text_data='{"code":404,"error":true,"errorNum":1228,"errorMessage":"database not found"}'
        )
        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            assert await client.connect() is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("body", ["", "<html><body>404 Not Found</body></html>", '{"errorNum":1203}'])
    async def test_connect_404_not_from_arango_fails(self, client, body) -> None:
        # a reverse proxy's 404, or any other ArangoDB error, is not "the database does not exist yet"
        mock_session = MagicMock()
        mock_session.get.return_value = MockResponse(404, text_data=body)
        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            assert await client.connect() is False

    @pytest.mark.asyncio
    async def test_connect_failure(self, client):
        mock_resp = MockResponse(401)
        mock_session = MagicMock()
        mock_session.get.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.connect()
            assert result is False

    @pytest.mark.asyncio
    async def test_connect_exception(self, client):
        mock_session = MagicMock()
        mock_session.get.side_effect = Exception("network error")

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.connect()
            assert result is False


# ---------------------------------------------------------------------------
# disconnect
# ---------------------------------------------------------------------------


class TestDisconnect:
    @pytest.mark.asyncio
    async def test_disconnect_with_session(self, client):
        mock_session = AsyncMock()
        client._sessions[asyncio.get_running_loop()] = mock_session

        await client.disconnect()

        assert client._sessions == {}
        mock_session.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_disconnect_closes_a_session_it_created(self, client) -> None:
        with patch("app.services.graph_db.arango.arango_http_client.aiohttp.ClientSession", return_value=MagicMock(closed=False, close=AsyncMock())):
            session = await client._get_session()
        await client.disconnect()
        session.close.assert_awaited_once()
        assert len(client._sessions) == 0

    @pytest.mark.asyncio
    async def test_disconnect_without_session(self, client) -> None:
        await client.disconnect()
        assert client._sessions == {}

    @pytest.mark.asyncio
    async def test_disconnect_close_error_ignored(self, client):
        mock_session = AsyncMock()
        mock_session.close.side_effect = Exception("error")
        client._sessions[asyncio.get_running_loop()] = mock_session

        await client.disconnect()
        assert client._sessions == {}

    @pytest.mark.asyncio
    async def test_disconnect_close_error_is_logged_not_raised(self, client, mock_logger) -> None:
        with patch("app.services.graph_db.arango.arango_http_client.aiohttp.ClientSession", return_value=MagicMock(closed=False, close=AsyncMock(side_effect=Exception("error")))):
            await client._get_session()
        await client.disconnect()
        assert len(client._sessions) == 0
        mock_logger.warning.assert_called()

    def test_disconnect_closes_each_session_on_the_loop_that_owns_it(self, client) -> None:
        closed_on = []

        async def close() -> None:
            closed_on.append(asyncio.get_running_loop())

        owner = asyncio.new_event_loop()
        thread = threading.Thread(target=owner.run_forever, daemon=True)
        thread.start()
        try:
            with patch("app.services.graph_db.arango.arango_http_client.aiohttp.ClientSession", return_value=MagicMock(closed=False, close=close)):
                asyncio.run_coroutine_threadsafe(client._get_session(), owner).result(timeout=5)
            asyncio.run(client.disconnect())
        finally:
            owner.call_soon_threadsafe(owner.stop)
            thread.join(timeout=5)
            owner.close()
        assert closed_on == [owner]


# ---------------------------------------------------------------------------
# _check_response_for_errors
# ---------------------------------------------------------------------------


class TestCheckResponseForErrors:
    def test_dict_with_no_error(self, client):
        # Should not raise
        client._check_response_for_errors({"result": "ok"}, "test op")

    def test_dict_with_error(self, client):
        data = {"error": True, "errorMessage": "bad request", "errorNum": 1234}
        with pytest.raises(Exception, match="test op failed"):
            client._check_response_for_errors(data, "test op")

    def test_list_with_no_errors(self, client):
        data = [{"_key": "a"}, {"_key": "b"}]
        client._check_response_for_errors(data, "test op")

    def test_list_with_errors(self, client):
        data = [
            {"_key": "a"},
            {"error": True, "errorMessage": "conflict", "errorNum": 1210},
        ]
        with pytest.raises(Exception, match="1 error"):
            client._check_response_for_errors(data, "test op")

    def test_list_multiple_errors(self, client):
        data = [
            {"error": True, "errorMessage": "e1", "errorNum": 1},
            {"error": True, "errorMessage": "e2", "errorNum": 2},
        ]
        with pytest.raises(Exception, match="2 error"):
            client._check_response_for_errors(data, "test op")

    def test_non_dict_non_list_is_noop(self, client):
        # Should not raise for string/int/None etc.
        client._check_response_for_errors("plain text", "op")
        client._check_response_for_errors(42, "op")


# ---------------------------------------------------------------------------
# database_exists
# ---------------------------------------------------------------------------


class TestDatabaseExists:
    """Asked through the database itself: the application's own login has no access to _system, where the list lives."""

    @staticmethod
    def _session(status: int) -> MagicMock:
        mock_session = MagicMock()
        mock_session.get.return_value = MockResponse(status, json_data={"result": {"name": "test_db"}})
        return mock_session

    @pytest.mark.asyncio
    async def test_database_exists_true(self, client) -> None:
        session = self._session(200)
        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=session):
            assert await client.database_exists("test_db") is True
        assert session.get.call_args.args[0] == "http://localhost:8529/_db/test_db/_api/database/current"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [404, 401, 500])
    async def test_database_missing_or_refused(self, client, status) -> None:
        # 404: absent (as an administrator sees it); 401: absent or not this login's (ArangoDB does not say which)
        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=self._session(status)):
            assert await client.database_exists("test_db") is False


# ---------------------------------------------------------------------------
# create_database
# ---------------------------------------------------------------------------


class TestCreateDatabase:
    @pytest.mark.asyncio
    async def test_create_database_success(self, client):
        mock_resp = MockResponse(201)
        mock_session = MagicMock()
        mock_session.post.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            assert await client.create_database("new_db") is True

    @pytest.mark.asyncio
    async def test_create_database_already_exists(self, client):
        mock_resp = MockResponse(409)
        mock_session = MagicMock()
        mock_session.post.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            assert await client.create_database("existing_db") is True

    @pytest.mark.asyncio
    async def test_create_database_failure(self, client):
        mock_resp = MockResponse(500, text_data="server error")
        mock_session = MagicMock()
        mock_session.post.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            assert await client.create_database("fail_db") is False


# ---------------------------------------------------------------------------
# Document operations
# ---------------------------------------------------------------------------


class TestADocumentsAddress:
    @pytest.mark.parametrize("key", ["../users/abc", "abc?x=1", "abc#x", "a/b", "..", ".", "a b", "k" * 255, "clé"])
    async def test_a_key_that_is_none_reaches_no_other_document(self, client: ArangoHTTPClient, key: str) -> None:
        session = MagicMock()
        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=session):
            assert await client.get_document("records", key, raise_on_error=True) is None
            for write in (
                client.update_document("records", key, {}), client.delete_document("records", key),
                client.patch_document_if_match("records", key, {}, "rev"),
            ):
                with pytest.raises(ValueError, match="not a document key"):
                    await write
        assert session.mock_calls == []

    @pytest.mark.parametrize(("key", "path"), [
        ("6b2f-08cf_9a", "6b2f-08cf_9a"), ("a:b@c.d+e=f", "a:b@c.d+e=f"), ("50%2Foff", "50%252Foff")])
    async def test_a_key_is_addressed_as_it_is(self, client: ArangoHTTPClient, key: str, path: str) -> None:
        session = MagicMock()
        session.get.return_value = MockResponse(200, json_data={"_key": key})
        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=session):
            assert await client.get_document("records", key) == {"_key": key}
        assert URL(session.get.call_args.args[0]).raw_path.endswith(f"/_api/document/records/{path}")


class TestGetDocument:
    @pytest.mark.asyncio
    async def test_get_document_found(self, client):
        doc = {"_key": "doc1", "name": "test"}
        mock_resp = MockResponse(200, json_data=doc)
        mock_session = MagicMock()
        mock_session.get.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.get_document("col", "doc1")
            assert result == doc

    @pytest.mark.asyncio
    async def test_get_document_not_found(self, client):
        mock_resp = MockResponse(404)
        mock_session = MagicMock()
        mock_session.get.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.get_document("col", "missing")
            assert result is None

    @pytest.mark.asyncio
    async def test_get_document_with_txn(self, client):
        doc = {"_key": "doc1"}
        mock_resp = MockResponse(200, json_data=doc)
        mock_session = MagicMock()
        mock_session.get.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.get_document("col", "doc1", txn_id="txn123")
            assert result == doc

    @pytest.mark.asyncio
    async def test_get_document_error_status(self, client):
        mock_resp = MockResponse(500, text_data="error")
        mock_session = MagicMock()
        mock_session.get.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.get_document("col", "doc1")
            assert result is None

    @pytest.mark.asyncio
    async def test_get_document_exception(self, client):
        mock_session = MagicMock()
        mock_session.get.side_effect = Exception("network")

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.get_document("col", "doc1")
            assert result is None

    @pytest.mark.asyncio
    async def test_a_server_that_could_not_answer_raises_when_asked(self, client):
        """503 is the shape of a restart, and it must not read as a deletion."""
        from app.exceptions.graph_db_exceptions import GraphQueryError

        mock_session = MagicMock()
        mock_session.get.return_value = MockResponse(503, text_data="unavailable")

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            with pytest.raises(GraphQueryError, match="503"):
                await client.get_document("col", "doc1", raise_on_error=True)

    @pytest.mark.asyncio
    async def test_a_connection_that_never_landed_raises_when_asked(self, client):
        mock_session = MagicMock()
        network = Exception("network")
        mock_session.get.side_effect = network

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            with pytest.raises(Exception) as caught:
                await client.get_document("col", "doc1", raise_on_error=True)
        assert caught.value is network

    @pytest.mark.asyncio
    async def test_a_missing_document_is_still_none_when_raising(self, client):
        """404 is the one status that means the document is genuinely absent."""
        mock_session = MagicMock()
        mock_session.get.return_value = MockResponse(404)

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            assert await client.get_document("col", "missing", raise_on_error=True) is None


class TestCreateDocument:
    @pytest.mark.asyncio
    async def test_create_document_success(self, client):
        result_data = {"_key": "doc1", "_id": "col/doc1", "_rev": "_abc123"}
        mock_resp = MockResponse(201, json_data=result_data)
        mock_session = MagicMock()
        mock_session.post.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.create_document("col", {"_key": "doc1", "name": "test"})
            assert result == result_data

    @pytest.mark.asyncio
    async def test_create_document_conflict(self, client):
        mock_resp = MockResponse(409)
        mock_session = MagicMock()
        mock_session.post.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.create_document("col", {"_key": "doc1"})
            assert result == {"_key": "doc1"}

    @pytest.mark.asyncio
    async def test_create_document_error(self, client):
        mock_resp = MockResponse(500, text_data="server error")
        mock_session = MagicMock()
        mock_session.post.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            with pytest.raises(Exception, match="Failed to create document"):
                await client.create_document("col", {"_key": "doc1"})

    @pytest.mark.asyncio
    async def test_create_document_with_response_error(self, client):
        """Test that _check_response_for_errors is called on successful status."""
        error_data = {"error": True, "errorMessage": "bad", "errorNum": 123}
        mock_resp = MockResponse(201, json_data=error_data)
        mock_session = MagicMock()
        mock_session.post.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            with pytest.raises(Exception):
                await client.create_document("col", {"_key": "doc1"})


class TestUpdateDocument:
    @pytest.mark.asyncio
    async def test_update_document_success(self, client):
        result_data = {"_key": "doc1", "_rev": "_new_rev"}
        mock_resp = MockResponse(200, json_data=result_data)
        mock_session = MagicMock()
        mock_session.patch.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.update_document("col", "doc1", {"name": "updated"})
            assert result == result_data

    @pytest.mark.asyncio
    async def test_update_document_error(self, client):
        mock_resp = MockResponse(404, text_data="not found")
        mock_session = MagicMock()
        mock_session.patch.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            with pytest.raises(Exception, match="Failed to update document"):
                await client.update_document("col", "doc1", {"name": "x"})


class TestDeleteDocumentHTTP:
    @pytest.mark.asyncio
    async def test_delete_document_success(self, client):
        mock_resp = MockResponse(200, json_data={"_key": "doc1"})
        mock_session = MagicMock()
        mock_session.delete.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.delete_document("col", "doc1")
            assert result is True

    @pytest.mark.asyncio
    async def test_delete_document_no_content(self, client):
        """204 No Content response (empty body) should succeed."""
        mock_resp = MockResponse(204)
        # Override json to raise ValueError like real empty response
        async def raise_content_type():
            raise ValueError("No content")
        mock_resp.json = raise_content_type
        mock_session = MagicMock()
        mock_session.delete.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.delete_document("col", "doc1")
            assert result is True

    @pytest.mark.asyncio
    async def test_delete_document_error_status(self, client):
        mock_resp = MockResponse(404, text_data="not found")
        mock_session = MagicMock()
        mock_session.delete.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            with pytest.raises(Exception, match="Failed to delete document"):
                await client.delete_document("col", "doc1")


# ---------------------------------------------------------------------------
# execute_aql
# ---------------------------------------------------------------------------


class TestExecuteAql:
    @pytest.mark.asyncio
    async def test_simple_query(self, client):
        result_data = {"result": [{"name": "a"}, {"name": "b"}], "hasMore": False}
        mock_resp = MockResponse(201, json_data=result_data)
        mock_session = MagicMock()
        mock_session.post.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            results = await client.execute_aql("FOR d IN col RETURN d")
            assert results == [{"name": "a"}, {"name": "b"}]

    @pytest.mark.asyncio
    async def test_cursor_pagination(self, client):
        """Test that cursor follows hasMore pages."""
        page1 = {"result": [{"n": 1}], "hasMore": True, "id": "cursor123"}
        page2 = {"result": [{"n": 2}], "hasMore": False}

        mock_post_resp = MockResponse(201, json_data=page1)
        mock_cursor_resp = MockResponse(200, json_data=page2)

        mock_session = MagicMock()
        mock_session.post.return_value = mock_post_resp
        mock_session.put.return_value = mock_cursor_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            results = await client.execute_aql("FOR d IN col RETURN d")
            assert results == [{"n": 1}, {"n": 2}]

    @pytest.mark.asyncio
    async def test_query_error(self, client):
        mock_resp = MockResponse(400, text_data="syntax error")
        mock_session = MagicMock()
        mock_session.post.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            with pytest.raises(Exception, match="Query failed"):
                await client.execute_aql("BAD QUERY")

    @pytest.mark.asyncio
    async def test_query_with_bind_vars_and_txn(self, client):
        result_data = {"result": [{"_key": "x"}], "hasMore": False}
        mock_resp = MockResponse(201, json_data=result_data)
        mock_session = MagicMock()
        mock_session.post.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            results = await client.execute_aql(
                "RETURN @val",
                bind_vars={"val": 42},
                txn_id="txn999",
            )
            assert results == [{"_key": "x"}]

    @pytest.mark.asyncio
    async def test_cursor_options_are_sent_only_when_given(self, client) -> None:
        """The v2 knowledge-hub queries switch off one optimizer rule through
        ``options``; every other caller must keep sending no options at all."""
        mock_session = MagicMock()
        mock_session.post.side_effect = [
            MockResponse(201, json_data={"result": [], "hasMore": False}),
            MockResponse(201, json_data={"result": [], "hasMore": False}),
        ]
        options = {"optimizer": {"rules": ["-move-calculations-down"]}}

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            await client.execute_aql("RETURN 1", options=options)
            await client.execute_aql("RETURN 1")

        with_options = mock_session.post.call_args_list[0].kwargs["json"]
        without_options = mock_session.post.call_args_list[1].kwargs["json"]
        assert with_options["options"] == options
        assert "options" not in without_options

    @pytest.mark.asyncio
    async def test_query_response_with_error(self, client):
        """Test error detected in response body despite 201 status."""
        error_data = {
            "error": True,
            "errorMessage": "collection not found",
            "errorNum": 1203,
            "result": [],
            "hasMore": False,
        }
        mock_resp = MockResponse(201, json_data=error_data)
        mock_session = MagicMock()
        mock_session.post.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            with pytest.raises(Exception):
                await client.execute_aql("FOR d IN missing RETURN d")


# ---------------------------------------------------------------------------
# batch_insert_documents
# ---------------------------------------------------------------------------


class TestBatchInsertDocuments:
    @pytest.mark.asyncio
    async def test_empty_documents(self, client):
        result = await client.batch_insert_documents("col", [])
        assert result == {"created": 0, "updated": 0, "errors": 0}

    @pytest.mark.asyncio
    async def test_batch_insert_new_docs(self, client):
        result_data = [{"_key": "a", "_rev": "_r1"}, {"_key": "b", "_rev": "_r2"}]
        mock_resp = MockResponse(201, json_data=result_data)
        mock_session = MagicMock()
        mock_session.post.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.batch_insert_documents(
                "col", [{"_key": "a"}, {"_key": "b"}]
            )
            assert result["created"] == 2
            assert result["updated"] == 0
            assert result["errors"] == 0

    @pytest.mark.asyncio
    async def test_batch_insert_updated_docs(self, client):
        result_data = [{"_key": "a", "_oldRev": "_old", "_rev": "_new"}]
        mock_resp = MockResponse(202, json_data=result_data)
        mock_session = MagicMock()
        mock_session.post.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.batch_insert_documents("col", [{"_key": "a"}])
            assert result["updated"] == 1
            assert result["created"] == 0

    @pytest.mark.asyncio
    async def test_batch_insert_without_overwrite(self, client):
        result_data = [{"_key": "a", "_rev": "_r1"}]
        mock_resp = MockResponse(201, json_data=result_data)
        mock_session = MagicMock()
        mock_session.post.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.batch_insert_documents(
                "col", [{"_key": "a"}], overwrite=False
            )
            assert result["created"] == 1

    @pytest.mark.asyncio
    async def test_batch_insert_error_status(self, client):
        mock_resp = MockResponse(500, text_data="error")
        mock_session = MagicMock()
        mock_session.post.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            with pytest.raises(Exception, match="Batch insert failed"):
                await client.batch_insert_documents("col", [{"_key": "a"}])

    @pytest.mark.asyncio
    async def test_batch_insert_single_doc_response(self, client):
        """When response is a single dict instead of list."""
        result_data = {"_key": "a", "_rev": "_r1"}
        mock_resp = MockResponse(201, json_data=result_data)
        mock_session = MagicMock()
        mock_session.post.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.batch_insert_documents("col", [{"_key": "a"}])
            assert result["created"] == 1


# ---------------------------------------------------------------------------
# batch_delete_documents
# ---------------------------------------------------------------------------


class TestBatchDeleteDocuments:
    @pytest.mark.asyncio
    async def test_empty_keys(self, client):
        result = await client.batch_delete_documents("col", [])
        assert result == 0

    @pytest.mark.asyncio
    async def test_batch_delete_success(self, client):
        result_data = [{"_key": "a"}, {"_key": "b"}]
        mock_resp = MockResponse(200, json_data=result_data)
        mock_session = MagicMock()
        mock_session.delete.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.batch_delete_documents("col", ["a", "b"])
            assert result == 2

    @pytest.mark.asyncio
    async def test_batch_delete_with_not_found(self, client):
        """Documents not found (1202) should count as deleted."""
        result_data = [
            {"_key": "a"},
            {"error": True, "errorNum": ARANGO_ERROR_DOCUMENT_NOT_FOUND, "errorMessage": "not found"},
        ]
        mock_resp = MockResponse(200, json_data=result_data)
        mock_session = MagicMock()
        mock_session.delete.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.batch_delete_documents("col", ["a", "b"])
            assert result == 2

    @pytest.mark.asyncio
    async def test_batch_delete_with_real_errors(self, client):
        result_data = [
            {"error": True, "errorNum": 999, "errorMessage": "real error"},
        ]
        mock_resp = MockResponse(200, json_data=result_data)
        mock_session = MagicMock()
        mock_session.delete.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            with pytest.raises(Exception, match="1 error"):
                await client.batch_delete_documents("col", ["a"])

    @pytest.mark.asyncio
    async def test_batch_delete_error_status(self, client):
        mock_resp = MockResponse(500, text_data="server error")
        mock_session = MagicMock()
        mock_session.delete.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            with pytest.raises(Exception, match="Batch delete failed"):
                await client.batch_delete_documents("col", ["a"])


# ---------------------------------------------------------------------------
# Edge operations
# ---------------------------------------------------------------------------


class TestEdgeOperations:
    @pytest.mark.asyncio
    async def test_create_edge_success(self, client):
        result_data = {"_key": "edge1", "_id": "edges/edge1", "_rev": "_r1"}
        mock_resp = MockResponse(201, json_data=result_data)
        mock_session = MagicMock()
        mock_session.post.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.create_edge("edges", "users/u1", "records/r1")
            assert result == result_data

    @pytest.mark.asyncio
    async def test_create_edge_with_data(self, client):
        result_data = {"_key": "e1"}
        mock_resp = MockResponse(201, json_data=result_data)
        mock_session = MagicMock()
        mock_session.post.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.create_edge(
                "edges", "users/u1", "records/r1",
                edge_data={"role": "READER"},
            )
            assert result is not None

    @pytest.mark.asyncio
    async def test_create_edge_conflict(self, client):
        mock_resp = MockResponse(409)
        mock_session = MagicMock()
        mock_session.post.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.create_edge(
                "edges", "u/1", "r/2", edge_data={"_key": "e1"}
            )
            assert result == {"_key": "e1"}

    @pytest.mark.asyncio
    async def test_delete_edge_found(self, client):
        # First query returns edge keys
        with patch.object(client, "execute_aql", new_callable=AsyncMock, return_value=["edge_key_1"]):
            mock_resp = MockResponse(200)
            mock_session = MagicMock()
            mock_session.delete.return_value = mock_resp

            with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
                result = await client.delete_edge("edges", "u/1", "r/2")
                assert result is True

    @pytest.mark.asyncio
    async def test_delete_edge_not_found(self, client):
        with patch.object(client, "execute_aql", new_callable=AsyncMock, return_value=[]):
            result = await client.delete_edge("edges", "u/1", "r/2")
            assert result is False


# ---------------------------------------------------------------------------
# Collection operations
# ---------------------------------------------------------------------------


class TestCollectionOperations:
    @pytest.mark.asyncio
    async def test_collection_exists_true(self, client):
        mock_resp = MockResponse(200)
        mock_session = MagicMock()
        mock_session.get.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            assert await client.collection_exists("users") is True

    @pytest.mark.asyncio
    async def test_collection_exists_false(self, client):
        mock_resp = MockResponse(404)
        mock_session = MagicMock()
        mock_session.get.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            assert await client.collection_exists("missing") is False

    @pytest.mark.asyncio
    async def test_collection_exists_exception(self, client):
        mock_session = MagicMock()
        mock_session.get.side_effect = Exception("error")

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            assert await client.collection_exists("col") is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("status", "exists"), [(200, True), (404, False)])
    async def test_collection_exists_raising_answers_found_and_missing(self, client, status, exists) -> None:
        mock_session = MagicMock()
        mock_session.get.return_value = MockResponse(status)

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            assert await client.has_collection("col", raise_on_error=True) is exists

    @pytest.mark.asyncio
    async def test_collection_exists_raising_raises_on_another_status_and_a_transport_error(self, client) -> None:
        """A failed check is no missing collection: a caller that leaves a missing one out must not leave out one it
        could not check."""
        mock_session = MagicMock()
        mock_session.get.return_value = MockResponse(503)
        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            with pytest.raises(RuntimeError, match="HTTP 503"):
                await client.collection_exists("col", raise_on_error=True)
            assert await client.collection_exists("col") is False   # without it, as before
        mock_session.get.side_effect = ConnectionError("reset")
        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            with pytest.raises(ConnectionError):
                await client.collection_exists("col", raise_on_error=True)

    @pytest.mark.asyncio
    async def test_create_collection_success(self, client):
        mock_resp = MockResponse(200)
        mock_session = MagicMock()
        mock_session.post.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.create_collection("users")
            assert result is True

    @pytest.mark.asyncio
    async def test_create_collection_edge(self, client):
        mock_resp = MockResponse(200)
        mock_session = MagicMock()
        mock_session.post.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.create_collection("edges", edge=True)
            assert result is True

    @pytest.mark.asyncio
    async def test_create_collection_conflict(self, client):
        mock_resp = MockResponse(409)
        mock_session = MagicMock()
        mock_session.post.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.create_collection("existing")
            assert result is True

    @pytest.mark.asyncio
    async def test_create_collection_failure(self, client):
        mock_resp = MockResponse(500, text_data="error")
        mock_session = MagicMock()
        mock_session.post.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.create_collection("fail")
            assert result is False

    @pytest.mark.asyncio
    async def test_has_collection_delegates(self, client):
        with patch.object(client, "collection_exists", new_callable=AsyncMock, return_value=True):
            result = await client.has_collection("users")
            assert result is True


# ---------------------------------------------------------------------------
# Transaction operations
# ---------------------------------------------------------------------------


class TestTransactionOperations:
    @pytest.mark.asyncio
    async def test_begin_transaction(self, client):
        result_data = {"result": {"id": "txn123"}}
        mock_resp = MockResponse(201, json_data=result_data)
        mock_session = MagicMock()
        mock_session.post.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            txn_id = await client.begin_transaction(["col1"], ["col2"])
            assert txn_id == "txn123"

    @pytest.mark.asyncio
    async def test_begin_transaction_failure(self, client):
        mock_resp = MockResponse(400, text_data="bad request")
        mock_session = MagicMock()
        mock_session.post.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            with pytest.raises(Exception, match="Failed to begin transaction"):
                await client.begin_transaction(["col1"], ["col2"])

    @pytest.mark.asyncio
    async def test_commit_transaction(self, client):
        mock_resp = MockResponse(200)
        mock_session = MagicMock()
        mock_session.put.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            await client.commit_transaction("txn123")

    @pytest.mark.asyncio
    async def test_commit_transaction_failure(self, client):
        mock_resp = MockResponse(400, text_data="bad")
        mock_session = MagicMock()
        mock_session.put.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            with pytest.raises(Exception, match="Failed to commit transaction"):
                await client.commit_transaction("txn123")

    @pytest.mark.asyncio
    async def test_abort_transaction(self, client):
        mock_resp = MockResponse(200)
        mock_session = MagicMock()
        mock_session.delete.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            await client.abort_transaction("txn123")

    @pytest.mark.asyncio
    async def test_abort_transaction_failure(self, client):
        mock_resp = MockResponse(400, text_data="bad")
        mock_session = MagicMock()
        mock_session.delete.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            with pytest.raises(Exception, match="Failed to abort transaction"):
                await client.abort_transaction("txn123")

    @pytest.mark.asyncio
    async def test_an_open_transaction_reports_what_it_may_write_until_it_ends(self, client: ArangoHTTPClient) -> None:
        session = MagicMock()
        session.post.side_effect = [MockResponse(201, json_data={"result": {"id": f"t{n}"}}) for n in (1, 2)]
        session.put.return_value = MockResponse(200)
        session.delete.return_value = MockResponse(200)
        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=session):
            await client.begin_transaction(["r"], ["entityRelations"], exclusive=["records"])
            await client.begin_transaction([], ["apps"])
            assert client.transaction_writes("t1") == {"entityRelations", "records"}
            assert client.transaction_writes("t2") == {"apps"}
            await client.commit_transaction("t1")
            await client.abort_transaction("t2")
        assert client.transaction_writes("t1") is None and client.transaction_writes("t2") is None
        assert client.transaction_writes("begun-elsewhere") is None


# ---------------------------------------------------------------------------
# ensure_persistent_index
# ---------------------------------------------------------------------------


class TestEnsurePersistentIndex:
    @pytest.mark.asyncio
    async def test_ensure_index_success(self, client):
        mock_resp = MockResponse(200)
        mock_session = MagicMock()
        mock_session.post.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.ensure_persistent_index("col", ["field1"])
            assert result is True

    @pytest.mark.asyncio
    async def test_ensure_index_failure(self, client):
        mock_resp = MockResponse(500, text_data="error")
        mock_session = MagicMock()
        mock_session.post.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.ensure_persistent_index("col", ["field1"])
            assert result is False

    @pytest.mark.asyncio
    async def test_ensure_index_exception(self, client):
        mock_session = MagicMock()
        mock_session.post.side_effect = Exception("error")

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.ensure_persistent_index("col", ["field1"])
            assert result is False

    @pytest.mark.asyncio
    async def test_unique_still_works_as_the_third_positional_argument(self, client) -> None:
        mock_session = MagicMock()
        mock_session.post.return_value = MockResponse(200)

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            assert await client.ensure_persistent_index("col", ["field1"], True) is True

        payload = mock_session.post.call_args.kwargs["json"]
        assert payload["unique"] is True and "sparse" not in payload


# ---------------------------------------------------------------------------
# update_collection_schema
# ---------------------------------------------------------------------------


class TestUpdateCollectionSchema:
    @pytest.mark.asyncio
    async def test_no_schema_returns_true(self, client):
        result = await client.update_collection_schema("col", schema=None)
        assert result is True

    @pytest.mark.asyncio
    async def test_update_schema_success(self, client):
        mock_resp = MockResponse(200)
        mock_session = MagicMock()
        mock_session.put.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.update_collection_schema("col", schema={"type": "object"})
            assert result is True

    @pytest.mark.asyncio
    async def test_update_schema_duplicate(self, client):
        error_data = {"errorMessage": "duplicate", "errorNum": ARANGO_ERROR_SCHEMA_DUPLICATE}
        mock_resp = MockResponse(400, json_data=error_data)
        mock_session = MagicMock()
        mock_session.put.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.update_collection_schema("col", schema={"type": "object"})
            assert result is True

    @pytest.mark.asyncio
    async def test_update_schema_failure(self, client):
        error_data = {"errorMessage": "other error", "errorNum": 9999}
        mock_resp = MockResponse(400, json_data=error_data)
        mock_session = MagicMock()
        mock_session.put.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.update_collection_schema("col", schema={"type": "object"})
            assert result is False

    @pytest.mark.asyncio
    async def test_update_schema_exception_with_duplicate(self, client):
        mock_session = MagicMock()
        mock_session.put.side_effect = Exception(f"error {ARANGO_ERROR_SCHEMA_DUPLICATE}")

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.update_collection_schema("col", schema={"type": "object"})
            assert result is True


# ---------------------------------------------------------------------------
# Graph operations
# ---------------------------------------------------------------------------


class TestGraphOperations:
    @pytest.mark.asyncio
    async def test_get_graph_found(self, client):
        graph_data = {"graph": {"name": "kg"}}
        mock_resp = MockResponse(200, json_data=graph_data)
        mock_session = MagicMock()
        mock_session.get.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.get_graph("kg")
            assert result == graph_data

    @pytest.mark.asyncio
    async def test_get_graph_not_found(self, client):
        mock_resp = MockResponse(404)
        mock_session = MagicMock()
        mock_session.get.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.get_graph("missing")
            assert result is None

    @pytest.mark.asyncio
    async def test_has_graph_true(self, client):
        with patch.object(client, "get_graph", new_callable=AsyncMock, return_value={"name": "kg"}):
            assert await client.has_graph("kg") is True

    @pytest.mark.asyncio
    async def test_has_graph_false(self, client):
        with patch.object(client, "get_graph", new_callable=AsyncMock, return_value=None):
            assert await client.has_graph("missing") is False


# ---------------------------------------------------------------------------
# _handle_response helper
# ---------------------------------------------------------------------------


class TestHandleResponse:
    @pytest.mark.asyncio
    async def test_success_response(self, client):
        resp = MockResponse(200, json_data={"data": "ok"})
        async with resp as r:
            result = await client._handle_response(r, "test")
            assert result == {"data": "ok"}

    @pytest.mark.asyncio
    async def test_not_found_response(self, client):
        resp = MockResponse(404)
        async with resp as r:
            result = await client._handle_response(r, "test")
            assert result is None

    @pytest.mark.asyncio
    async def test_error_response(self, client):
        resp = MockResponse(500, text_data="server error")
        async with resp as r:
            result = await client._handle_response(r, "test")
            assert result is None


# ---------------------------------------------------------------------------
# Additional coverage: _check_response_for_errors — edge cases
# ---------------------------------------------------------------------------


class TestCheckResponseForErrorsAdditional:
    def test_dict_with_error_false_no_raise(self, client):
        """Dict with error=False should not raise."""
        client._check_response_for_errors({"error": False, "result": "ok"}, "op")

    def test_list_item_non_dict_ignored(self, client):
        """Non-dict items in a list are ignored (no error check)."""
        data = ["plain_string", 42, None, {"_key": "a"}]
        client._check_response_for_errors(data, "test op")

    def test_dict_error_defaults_for_missing_fields(self, client):
        """When errorMessage and errorNum are missing, defaults are used."""
        data = {"error": True}
        with pytest.raises(Exception, match="Unknown error"):
            client._check_response_for_errors(data, "test op")

    def test_list_error_defaults_for_missing_fields(self, client):
        """List item with error=True but no errorMessage/errorNum uses defaults."""
        data = [{"error": True}]
        with pytest.raises(Exception, match="Unknown"):
            client._check_response_for_errors(data, "test op")

    def test_none_input_is_noop(self, client):
        """None input should not raise."""
        client._check_response_for_errors(None, "op")


# ---------------------------------------------------------------------------
# Additional coverage: create_document — accepted (202) status
# ---------------------------------------------------------------------------


class TestCreateDocumentAccepted:
    @pytest.mark.asyncio
    async def test_create_document_accepted_status(self, client):
        """Status 202 (ACCEPTED) is a success path for document creation."""
        result_data = {"_key": "doc1", "_id": "col/doc1"}
        mock_resp = MockResponse(202, json_data=result_data)
        mock_session = MagicMock()
        mock_session.post.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.create_document("col", {"_key": "doc1"})
            assert result == result_data


# ---------------------------------------------------------------------------
# Additional coverage: update_document — 201 and 202 statuses, txn_id
# ---------------------------------------------------------------------------


class TestUpdateDocumentAdditional:
    @pytest.mark.asyncio
    async def test_update_document_created_status(self, client):
        """Status 201 is also accepted for update."""
        result_data = {"_key": "doc1", "_rev": "_new"}
        mock_resp = MockResponse(201, json_data=result_data)
        mock_session = MagicMock()
        mock_session.patch.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.update_document("col", "doc1", {"field": "val"})
            assert result == result_data

    @pytest.mark.asyncio
    async def test_update_document_accepted_status(self, client):
        """Status 202 is also accepted for update."""
        result_data = {"_key": "doc1"}
        mock_resp = MockResponse(202, json_data=result_data)
        mock_session = MagicMock()
        mock_session.patch.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.update_document("col", "doc1", {"f": "v"})
            assert result == result_data

    @pytest.mark.asyncio
    async def test_update_document_with_txn(self, client):
        """Transaction ID is passed as header."""
        result_data = {"_key": "doc1"}
        mock_resp = MockResponse(200, json_data=result_data)
        mock_session = MagicMock()
        mock_session.patch.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.update_document("col", "doc1", {"f": "v"}, txn_id="txn99")
            assert result == result_data

    @pytest.mark.asyncio
    async def test_update_document_with_response_error(self, client):
        """Error in response body is caught even with 200 status."""
        error_data = {"error": True, "errorMessage": "bad", "errorNum": 999}
        mock_resp = MockResponse(200, json_data=error_data)
        mock_session = MagicMock()
        mock_session.patch.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            with pytest.raises(Exception):
                await client.update_document("col", "doc1", {"f": "v"})

    @pytest.mark.asyncio
    async def test_update_document_exception(self, client):
        """Network exception propagates."""
        mock_session = MagicMock()
        mock_session.patch.side_effect = Exception("network error")

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            with pytest.raises(Exception, match="network error"):
                await client.update_document("col", "doc1", {"f": "v"})


# ---------------------------------------------------------------------------
# Additional coverage: delete_document — accepted status, txn_id, response error
# ---------------------------------------------------------------------------


class TestDeleteDocumentAdditional:
    @pytest.mark.asyncio
    async def test_delete_document_accepted_status(self, client):
        """Status 202 (ACCEPTED) is a success for deletion."""
        mock_resp = MockResponse(202, json_data={"_key": "doc1"})
        mock_session = MagicMock()
        mock_session.delete.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.delete_document("col", "doc1")
            assert result is True

    @pytest.mark.asyncio
    async def test_delete_document_with_txn(self, client):
        """Transaction ID is passed as header for deletion."""
        mock_resp = MockResponse(200, json_data={"_key": "doc1"})
        mock_session = MagicMock()
        mock_session.delete.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.delete_document("col", "doc1", txn_id="txn55")
            assert result is True

    @pytest.mark.asyncio
    async def test_delete_document_response_error_in_body(self, client):
        """Error in delete response body is detected and raises."""
        error_data = {"error": True, "errorMessage": "fail", "errorNum": 1}
        mock_resp = MockResponse(200, json_data=error_data)
        mock_session = MagicMock()
        mock_session.delete.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            with pytest.raises(Exception):
                await client.delete_document("col", "doc1")

    @pytest.mark.asyncio
    async def test_delete_document_content_type_error(self, client):
        """ContentTypeError when parsing JSON body is silently handled."""
        import aiohttp
        mock_resp = MockResponse(200)
        async def raise_content_type_error():
            raise aiohttp.ContentTypeError(MagicMock(), MagicMock())
        mock_resp.json = raise_content_type_error
        mock_session = MagicMock()
        mock_session.delete.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.delete_document("col", "doc1")
            assert result is True


# ---------------------------------------------------------------------------
# Additional coverage: execute_aql — cursor fetch error
# ---------------------------------------------------------------------------


class TestExecuteAqlAdditional:
    @pytest.mark.asyncio
    async def test_cursor_fetch_failure(self, client):
        """Error during cursor pagination raises."""
        page1 = {"result": [{"n": 1}], "hasMore": True, "id": "cursor123"}
        mock_post_resp = MockResponse(201, json_data=page1)
        mock_cursor_resp = MockResponse(500, text_data="cursor error")

        mock_session = MagicMock()
        mock_session.post.return_value = mock_post_resp
        mock_session.put.return_value = mock_cursor_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            with pytest.raises(Exception, match="Cursor fetch failed"):
                await client.execute_aql("FOR d IN col RETURN d")

    @pytest.mark.asyncio
    async def test_cursor_response_body_error(self, client):
        """Error detected in cursor response body raises."""
        page1 = {"result": [{"n": 1}], "hasMore": True, "id": "cursor123"}
        page2_error = {"error": True, "errorMessage": "cursor expired", "errorNum": 1600, "result": [], "hasMore": False}
        mock_post_resp = MockResponse(201, json_data=page1)
        mock_cursor_resp = MockResponse(200, json_data=page2_error)

        mock_session = MagicMock()
        mock_session.post.return_value = mock_post_resp
        mock_session.put.return_value = mock_cursor_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            with pytest.raises(Exception):
                await client.execute_aql("FOR d IN col RETURN d")

    @pytest.mark.asyncio
    async def test_execute_aql_network_exception(self, client):
        """Network exception during query propagates."""
        mock_session = MagicMock()
        mock_session.post.side_effect = Exception("network down")

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            with pytest.raises(Exception, match="network down"):
                await client.execute_aql("RETURN 1")


# ---------------------------------------------------------------------------
# Additional coverage: batch_insert — error items in response, overwrite_mode
# ---------------------------------------------------------------------------


class TestBatchInsertAdditional:
    @pytest.mark.asyncio
    async def test_batch_insert_with_error_items(self, client):
        """Items with error=True in batch response are counted as errors."""
        result_data = [
            {"_key": "a", "_rev": "_r1"},
            {"error": True, "errorMessage": "e", "errorNum": 1},
        ]
        mock_resp = MockResponse(201, json_data=result_data)
        mock_session = MagicMock()
        mock_session.post.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            # _check_response_for_errors will raise because there's an error
            with pytest.raises(Exception, match="1 error"):
                await client.batch_insert_documents("col", [{"_key": "a"}, {"_key": "b"}])

    @pytest.mark.asyncio
    async def test_batch_insert_with_txn(self, client):
        """Transaction ID is passed for batch inserts."""
        result_data = [{"_key": "a", "_rev": "_r1"}]
        mock_resp = MockResponse(201, json_data=result_data)
        mock_session = MagicMock()
        mock_session.post.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.batch_insert_documents("col", [{"_key": "a"}], txn_id="txn99")
            assert result["created"] == 1

    @pytest.mark.asyncio
    async def test_batch_insert_network_exception(self, client):
        """Network exception during batch insert propagates."""
        mock_session = MagicMock()
        mock_session.post.side_effect = Exception("connection reset")

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            with pytest.raises(Exception, match="connection reset"):
                await client.batch_insert_documents("col", [{"_key": "a"}])


# ---------------------------------------------------------------------------
# Additional coverage: batch_delete — txn_id, network exception
# ---------------------------------------------------------------------------


class TestBatchDeleteAdditional:
    @pytest.mark.asyncio
    async def test_batch_delete_with_txn(self, client):
        """Transaction ID is passed for batch deletes."""
        result_data = [{"_key": "a"}]
        mock_resp = MockResponse(200, json_data=result_data)
        mock_session = MagicMock()
        mock_session.delete.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.batch_delete_documents("col", ["a"], txn_id="txn42")
            assert result == 1

    @pytest.mark.asyncio
    async def test_batch_delete_network_exception(self, client):
        """Network exception during batch delete propagates."""
        mock_session = MagicMock()
        mock_session.delete.side_effect = Exception("timeout")

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            with pytest.raises(Exception, match="timeout"):
                await client.batch_delete_documents("col", ["a"])


# ---------------------------------------------------------------------------
# Additional coverage: create_edge — error status, network exception
# ---------------------------------------------------------------------------


class TestCreateEdgeAdditional:
    @pytest.mark.asyncio
    async def test_create_edge_error_status(self, client):
        """Non-success status for edge creation raises."""
        mock_resp = MockResponse(500, text_data="server error")
        mock_session = MagicMock()
        mock_session.post.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            with pytest.raises(Exception, match="Failed to create edge"):
                await client.create_edge("edges", "u/1", "r/2")

    @pytest.mark.asyncio
    async def test_create_edge_network_exception(self, client):
        """Network exception during edge creation propagates."""
        mock_session = MagicMock()
        mock_session.post.side_effect = Exception("network")

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            with pytest.raises(Exception, match="network"):
                await client.create_edge("edges", "u/1", "r/2")

    @pytest.mark.asyncio
    async def test_create_edge_with_txn(self, client):
        """Transaction ID is passed for edge creation."""
        result_data = {"_key": "e1"}
        mock_resp = MockResponse(201, json_data=result_data)
        mock_session = MagicMock()
        mock_session.post.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.create_edge("edges", "u/1", "r/2", txn_id="txn7")
            assert result == result_data


# ---------------------------------------------------------------------------
# Additional coverage: delete_edge — exception branch
# ---------------------------------------------------------------------------


class TestDeleteEdgeAdditional:
    @pytest.mark.asyncio
    async def test_delete_edge_exception(self, client):
        """Exception during edge deletion returns False."""
        with patch.object(client, "execute_aql", new_callable=AsyncMock, side_effect=Exception("query failed")):
            result = await client.delete_edge("edges", "u/1", "r/2")
            assert result is False

    @pytest.mark.asyncio
    async def test_delete_edge_with_txn(self, client):
        """Transaction ID is passed through edge deletion."""
        with patch.object(client, "execute_aql", new_callable=AsyncMock, return_value=["edge_key_1"]):
            mock_resp = MockResponse(200)
            mock_session = MagicMock()
            mock_session.delete.return_value = mock_resp

            with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
                result = await client.delete_edge("edges", "u/1", "r/2", txn_id="txn5")
                assert result is True

    @pytest.mark.asyncio
    async def test_delete_edge_non_success_status(self, client):
        """Non-success HTTP status returns False for edge deletion."""
        with patch.object(client, "execute_aql", new_callable=AsyncMock, return_value=["edge_key_1"]):
            mock_resp = MockResponse(500)
            mock_session = MagicMock()
            mock_session.delete.return_value = mock_resp

            with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
                result = await client.delete_edge("edges", "u/1", "r/2")
                assert result is False


# ---------------------------------------------------------------------------
# Additional coverage: create_collection — exception branch
# ---------------------------------------------------------------------------


class TestCreateCollectionAdditional:
    @pytest.mark.asyncio
    async def test_create_collection_exception(self, client):
        """Network exception during collection creation returns False."""
        mock_session = MagicMock()
        mock_session.post.side_effect = Exception("error")

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.create_collection("fail")
            assert result is False


# ---------------------------------------------------------------------------
# Additional coverage: get_graph — error status, exception
# ---------------------------------------------------------------------------


class TestGetGraphAdditional:
    @pytest.mark.asyncio
    async def test_get_graph_error_status(self, client):
        """Non-200 non-404 status returns None."""
        mock_resp = MockResponse(500, text_data="server error")
        mock_session = MagicMock()
        mock_session.get.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.get_graph("graph1")
            assert result is None

    @pytest.mark.asyncio
    async def test_get_graph_exception(self, client):
        """Network exception returns None."""
        mock_session = MagicMock()
        mock_session.get.side_effect = Exception("network")

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.get_graph("graph1")
            assert result is None


# ---------------------------------------------------------------------------
# Additional coverage: transaction — exception branches, 204 status
# ---------------------------------------------------------------------------


class TestTransactionAdditional:
    @pytest.mark.asyncio
    async def test_begin_transaction_network_exception(self, client):
        """Network exception during begin_transaction propagates."""
        mock_session = MagicMock()
        mock_session.post.side_effect = Exception("network")

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            with pytest.raises(Exception, match="network"):
                await client.begin_transaction(["col1"], ["col2"])

    @pytest.mark.asyncio
    async def test_commit_transaction_204_success(self, client):
        """204 No Content is a valid success status for commit."""
        mock_resp = MockResponse(204)
        mock_session = MagicMock()
        mock_session.put.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            await client.commit_transaction("txn123")

    @pytest.mark.asyncio
    async def test_commit_transaction_network_exception(self, client):
        """Network exception during commit propagates."""
        mock_session = MagicMock()
        mock_session.put.side_effect = Exception("network")

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            with pytest.raises(Exception, match="network"):
                await client.commit_transaction("txn123")

    @pytest.mark.asyncio
    async def test_abort_transaction_204_success(self, client):
        """204 No Content is a valid success status for abort."""
        mock_resp = MockResponse(204)
        mock_session = MagicMock()
        mock_session.delete.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            await client.abort_transaction("txn123")

    @pytest.mark.asyncio
    async def test_abort_transaction_network_exception(self, client):
        """Network exception during abort propagates."""
        mock_session = MagicMock()
        mock_session.delete.side_effect = Exception("network")

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            with pytest.raises(Exception, match="network"):
                await client.abort_transaction("txn123")


# ---------------------------------------------------------------------------
# Additional coverage: update_collection_schema — exception with "duplicate" text
# ---------------------------------------------------------------------------


class TestUpdateCollectionSchemaAdditional:
    @pytest.mark.asyncio
    async def test_update_schema_exception_with_duplicate_text(self, client):
        """Exception message containing 'duplicate' returns True."""
        mock_session = MagicMock()
        mock_session.put.side_effect = Exception("schema duplicate detected")

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.update_collection_schema("col", schema={"type": "object"})
            assert result is True

    @pytest.mark.asyncio
    async def test_update_schema_generic_exception(self, client):
        """Generic exception returns False."""
        mock_session = MagicMock()
        mock_session.put.side_effect = Exception("something else entirely")

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            result = await client.update_collection_schema("col", schema={"type": "object"})
            assert result is False

    @pytest.mark.asyncio
    async def test_update_schema_empty_dict(self, client):
        """Empty dict schema (falsy) returns True without making a request."""
        result = await client.update_collection_schema("col", schema={})
        assert result is True


# ---------------------------------------------------------------------------
# Additional coverage: _handle_response — 201 and 202 statuses
# ---------------------------------------------------------------------------


class TestHandleResponseAdditional:
    @pytest.mark.asyncio
    async def test_created_response(self, client):
        resp = MockResponse(201, json_data={"created": True})
        async with resp as r:
            result = await client._handle_response(r, "test")
            assert result == {"created": True}

    @pytest.mark.asyncio
    async def test_accepted_response(self, client):
        resp = MockResponse(202, json_data={"accepted": True})
        async with resp as r:
            result = await client._handle_response(r, "test")
            assert result == {"accepted": True}


# ---------------------------------------------------------------------------
# Additional coverage: create_database — 200 OK
# ---------------------------------------------------------------------------


class TestCreateDatabaseAdditional:
    @pytest.mark.asyncio
    async def test_create_database_200_ok(self, client):
        """200 OK is also a success for database creation."""
        mock_resp = MockResponse(200)
        mock_session = MagicMock()
        mock_session.post.return_value = mock_resp

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            assert await client.create_database("new_db") is True


class TestExecuteAqlMaxRuntime:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(("max_runtime", "options"), [(2.5, {"maxRuntime": 2.5}), (None, None)])
    async def test_max_runtime_becomes_a_cursor_option(
        self, client: ArangoHTTPClient, max_runtime: float | None, options: dict | None,
    ) -> None:
        mock_session = MagicMock()
        mock_session.post.return_value = MockResponse(201, json_data={"result": [1], "hasMore": False})

        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=mock_session):
            await client.execute_aql("RETURN 1", max_runtime=max_runtime)

        assert mock_session.post.call_args.kwargs["json"].get("options") == options


class TestUpdateCollectionSchemaSkipsUnchanged:
    """A properties change takes the collection's exclusive lock (it queues every new transaction that declares the collection),
    so a start that finds the rule in place must not send it."""

    RULE = {"rule": {"type": "object", "properties": {"a": {"type": "string"}}}, "level": "strict", "message": "no"}

    @pytest.mark.asyncio
    async def test_no_put_when_the_live_schema_equals_the_wanted_one(self, client) -> None:
        session = MagicMock()
        live = {**self.RULE, "type": "json"}  # the server adds the type
        session.get.return_value = MockResponse(200, json_data={"schema": live})
        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=session):
            assert await client.update_collection_schema("col", schema=dict(self.RULE)) is True
        session.put.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_default_level_and_message_still_count_as_equal(self, client) -> None:
        session = MagicMock()
        session.get.return_value = MockResponse(200, json_data={"schema": {"rule": self.RULE["rule"], "level": "strict", "message": ""}})
        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=session):
            assert await client.update_collection_schema("col", schema={"rule": self.RULE["rule"]}) is True
        session.put.assert_not_called()

    @pytest.mark.asyncio
    async def test_put_when_the_rule_changed(self, client) -> None:
        session = MagicMock()
        session.get.return_value = MockResponse(200, json_data={"schema": {**self.RULE, "rule": {"type": "object"}}})
        session.put.return_value = MockResponse(200)
        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=session):
            assert await client.update_collection_schema("col", schema=dict(self.RULE)) is True
        session.put.assert_called_once()

    @pytest.mark.asyncio
    async def test_put_when_the_collection_has_no_schema_or_cannot_be_read(self, client) -> None:
        for get in (MockResponse(200, json_data={}), MockResponse(500, json_data={})):
            session = MagicMock()
            session.get.return_value = get
            session.put.return_value = MockResponse(200)
            with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=session):
                assert await client.update_collection_schema("col", schema=dict(self.RULE)) is True
            session.put.assert_called_once()

    @pytest.mark.asyncio
    async def test_put_when_an_enum_value_changes_from_a_number_to_a_boolean(self, client) -> None:
        wanted = {"rule": {"enum": [True, 2]}, "level": "strict", "message": "no"}
        session = MagicMock()
        session.get.return_value = MockResponse(200, json_data={"schema": {**wanted, "rule": {"enum": [1, 2]}, "type": "json"}})
        session.put.return_value = MockResponse(200)
        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=session):
            assert await client.update_collection_schema("col", schema=wanted) is True
        session.put.assert_called_once()

    @pytest.mark.asyncio
    async def test_a_read_that_outlasts_the_timeout_sends_no_put(self, client) -> None:
        # A caller's timeout bounds its whole wait (a lease may run out after it): the read counts, and no write starts late.
        class StalledRead(MockResponse):
            async def __aenter__(self) -> MockResponse:
                await asyncio.Event().wait()  # never answers
                return self

        session = MagicMock()
        session.get.return_value = StalledRead(200, json_data={"schema": None})
        session.put.return_value = MockResponse(200)
        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=session):
            assert await client.update_collection_schema("col", schema=dict(self.RULE), timeout=0.05) is False
        session.put.assert_not_called()

    @pytest.mark.asyncio
    async def test_the_put_gets_what_is_left_of_the_timeout_after_the_read(self, client, monkeypatch) -> None:
        # The loop's clock is stood in for, so the read takes exactly 0.25 s of the 1 s whatever the host's load.
        loop = asyncio.get_running_loop()
        now = [loop.time()]
        monkeypatch.setattr(loop, "time", lambda: now[0])

        class SlowRead(MockResponse):
            async def __aenter__(self) -> MockResponse:
                now[0] += 0.25
                return self

        session = MagicMock()
        session.get.return_value = SlowRead(200, json_data={})
        session.put.return_value = MockResponse(200)
        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=session):
            assert await client.update_collection_schema("col", schema=dict(self.RULE), timeout=1.0) is True
        assert session.put.call_args.kwargs["timeout"].total == pytest.approx(0.75)

    @pytest.mark.asyncio
    async def test_a_read_that_uses_the_whole_timeout_sends_no_put(self, client, monkeypatch) -> None:
        loop = asyncio.get_running_loop()
        now = [loop.time()]
        monkeypatch.setattr(loop, "time", lambda: now[0])

        class SpentRead(MockResponse):
            async def __aenter__(self) -> MockResponse:
                now[0] += 1.0
                return self

        session = MagicMock()
        session.get.return_value = SpentRead(200, json_data={})
        session.put.return_value = MockResponse(200)
        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=session):
            assert await client.update_collection_schema("col", schema=dict(self.RULE), timeout=1.0) is False
        session.put.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_read_that_times_out_with_no_caller_timeout_still_writes(self, client) -> None:
        # Without a caller's deadline, a read the session timed out is an unreadable schema, as any other failed read.
        session = MagicMock()
        session.get.side_effect = TimeoutError()
        session.put.return_value = MockResponse(200)
        with patch.object(client, "_get_session", new_callable=AsyncMock, return_value=session):
            assert await client.update_collection_schema("col", schema=dict(self.RULE)) is True
        session.put.assert_called_once()
