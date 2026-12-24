"""A connector stores its declaration at setup and at each sync start, and a failure there never stops either."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

from app.connectors.core.base.connector import connector_service
from app.connectors.core.base.connector.connector_service import (
    BaseConnector,
    init_connector,
    publish_connector_declaration,
)
from app.connectors.core.interfaces.connector.declaration import (
    ConnectorDeclaration,
    FieldDeclaration,
    Membership,
    RecordTypeDeclaration,
    RoleDeclaration,
    SourceField,
)
from app.connectors.core.sync.sync_runner import run_sync_task
from tests.support.log_capture import assert_text_free, failure_line

if TYPE_CHECKING:
    import pytest

DECLARATION = ConnectorDeclaration(version=1, record_types=(
    RecordTypeDeclaration("TICKET", roles=(RoleDeclaration("ASSIGNED_TO"),), membership=Membership.parent_child()),
))


class _Declaring(BaseConnector):
    """The smallest connector: everything but the declaration is a stub."""

    declaration: ConnectorDeclaration | None = DECLARATION

    def __init__(self, graph: AsyncMock) -> None:
        processor = MagicMock(org_id="org-1")
        super().__init__(
            app=MagicMock(), logger=logging.getLogger("declaration-test"), data_entities_processor=processor,
            data_store_provider=MagicMock(graph_provider=graph), config_service=MagicMock(), connector_id="conn-1",
            scope="team", created_by="u1",
        )
        self.inits: list[bool] = []

    def connector_declaration(self) -> ConnectorDeclaration | None:
        return self.declaration

    async def init(self) -> bool:
        return self.inits.pop(0) if self.inits else True

    def test_connection_and_access(self) -> bool:
        return True

    def get_signed_url(self, record: object) -> None:
        return None

    def stream_record(self, record: object, user_id: object = None, convertTo: object = None) -> None:
        return None

    async def run_sync(self) -> None:
        return None

    def run_incremental_sync(self) -> None:
        return None

    def handle_webhook_notification(self, notification: object) -> None:
        return None

    async def cleanup(self) -> None:
        return None

    async def reindex_records(self, record_results: object) -> None:
        return None

    @classmethod
    async def create_connector(cls, *a: object, **k: object) -> None:
        return None

    async def get_filter_options(self, *a: object, **k: object) -> None:
        raise NotImplementedError


def _graph(answer: bool | None = True) -> AsyncMock:
    graph = AsyncMock()
    graph.set_connector_declaration.return_value = answer
    return graph


class TestPublish:
    async def test_the_declaration_is_stored_on_the_connector_node_in_its_canonical_form(self) -> None:
        graph = _graph(True)
        assert await _Declaring(graph).publish_declaration() is True
        graph.set_connector_declaration.assert_awaited_once_with("org-1", "conn-1", DECLARATION.to_json())

    async def test_an_unchanged_declaration_reports_no_write(self) -> None:
        assert await _Declaring(_graph(False)).publish_declaration() is False

    async def test_a_connector_with_no_node_reports_no_write(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.WARNING):
            assert await _Declaring(_graph(None)).publish_declaration() is False
        assert "connector_declaration.no_connector" in caplog.messages

    async def test_a_connector_that_declares_nothing_writes_nothing(self) -> None:
        graph = _graph()
        connector = _Declaring(graph)
        connector.declaration = None
        assert await connector.publish_declaration() is False
        graph.set_connector_declaration.assert_not_awaited()

    async def test_an_invalid_declaration_is_logged_and_not_stored(self, caplog: pytest.LogCaptureFixture) -> None:
        graph = _graph()
        connector = _Declaring(graph)
        connector.declaration = ConnectorDeclaration(version=1, record_types=(
            RecordTypeDeclaration("TICKET", roles=(RoleDeclaration("WATCHED_BY"),)),
        ))
        assert await connector.publish_declaration() is False
        graph.set_connector_declaration.assert_not_awaited()
        assert "connector_declaration.refused" in caplog.messages

    async def test_a_declaration_that_fails_to_build_is_logged_without_its_text_and_not_stored(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        graph = _graph()
        connector = _Declaring(graph)
        site_field_name = "Customer Escalation Points"

        def broken() -> ConnectorDeclaration:
            raise KeyError(site_field_name)

        connector.connector_declaration = broken  # type: ignore[method-assign]
        assert await connector.publish_declaration() is False
        graph.set_connector_declaration.assert_not_awaited()
        failure_line(caplog.records, "connector_declaration.refused", "internal", logging.ERROR, site_field_name)
        assert_text_free(caplog.records, site_field_name)

    async def test_a_source_field_name_that_is_not_valid_unicode_is_refused_not_raised(self) -> None:
        graph = _graph()
        connector = _Declaring(graph)
        connector.declaration = ConnectorDeclaration(version=1, record_types=(
            RecordTypeDeclaration("TICKET", fields=(FieldDeclaration("points", (SourceField("cf_1", "Points \ud800"),)),)),
        ))
        assert await connector.publish_declaration() is False
        graph.set_connector_declaration.assert_not_awaited()

    async def test_a_failed_write_never_raises(self, caplog: pytest.LogCaptureFixture) -> None:
        graph = _graph()
        graph.set_connector_declaration.side_effect = ConnectionError("graph down")
        assert await _Declaring(graph).publish_declaration() is False
        failure_line(caplog.records, "connector_declaration.write_failed", "unavailable", logging.WARNING, "graph down")

    async def test_a_write_that_hangs_gives_up_at_its_timeout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import asyncio

        monkeypatch.setattr(connector_service, "DECLARATION_WRITE_TIMEOUT_S", 0.01)
        graph = _graph()

        async def hang(*_: object) -> bool:
            await asyncio.sleep(5)
            return True

        graph.set_connector_declaration.side_effect = hang
        assert await _Declaring(graph).publish_declaration() is False

    async def test_a_given_graph_is_used_over_the_connector_s_own(self) -> None:
        own, given = _graph(), _graph()
        await _Declaring(own).publish_declaration(given)
        given.set_connector_declaration.assert_awaited_once()
        own.set_connector_declaration.assert_not_awaited()

    async def test_an_object_that_is_not_a_connector_is_skipped(self) -> None:
        assert await publish_connector_declaration(MagicMock()) is False


class TestSetup:
    async def test_setup_stores_the_declaration_once_init_succeeds(self) -> None:
        graph = _graph()
        assert await init_connector(_Declaring(graph)) is True
        graph.set_connector_declaration.assert_awaited_once()

    async def test_a_failed_init_stores_nothing(self) -> None:
        graph = _graph()
        connector = _Declaring(graph)
        connector.inits = [False]
        assert await init_connector(connector) is False
        graph.set_connector_declaration.assert_not_awaited()

    async def test_a_failed_declaration_write_does_not_fail_setup(self) -> None:
        graph = _graph()
        graph.set_connector_declaration.side_effect = ConnectionError("graph down")
        assert await init_connector(_Declaring(graph)) is True


def _run_graph() -> AsyncMock:
    graph = AsyncMock()
    # The run reads the app node as a dict; a bare AsyncMock there returns coroutines it never awaits.
    graph.get_document.return_value = {"_key": "conn-1"}
    return graph


class TestSyncStart:
    async def test_each_run_stores_the_declaration_before_the_sync_reads_the_source(self) -> None:
        run_graph = _run_graph()
        run_graph.set_connector_declaration.return_value = True
        connector = _Declaring(_graph())
        seen: list[int] = []

        async def run_sync() -> None:
            seen.append(run_graph.set_connector_declaration.await_count)

        connector.run_sync = run_sync  # type: ignore[method-assign]
        await run_sync_task(connector, "conn-1", run_graph, logging.getLogger("test"))

        assert seen == [1]
        run_graph.set_connector_declaration.assert_awaited_once_with("org-1", "conn-1", DECLARATION.to_json())

    async def test_a_failed_declaration_write_does_not_stop_the_run(self) -> None:
        run_graph = _run_graph()
        run_graph.set_connector_declaration.side_effect = ConnectionError("graph down")
        connector = _Declaring(_graph())
        ran: list[bool] = []

        async def run_sync() -> None:
            ran.append(True)

        connector.run_sync = run_sync  # type: ignore[method-assign]
        await run_sync_task(connector, "conn-1", run_graph, logging.getLogger("test"))

        assert ran == [True]
