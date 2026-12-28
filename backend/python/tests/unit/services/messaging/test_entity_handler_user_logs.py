"""User events carry a person's email, names and phones; the handler may log only ids."""

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import PersonMigrationMode
from app.services.messaging.kafka.handlers.entity import EntityEventService
from tests.support.log_capture import assert_not_logged

LOGGER_NAME = "tests.entity_handler.user_logs"
PERSONAL = {
    "email": "alice@example.com",
    "fullName": "Alice Liddell",
    "firstName": "Alicia",
    "middleName": "Pleasance",
    "lastName": "Liddell",
    "designation": "Chief Curiosity Officer",
    "personalInstructions": "Always answer in limericks about rabbits.",
    "businessPhones": ["+1-555-0100"],
}
PAYLOAD = {"orgId": "org-1", "userId": "u-1", **PERSONAL}


def _service(graph_provider: AsyncMock) -> EntityEventService:
    svc = EntityEventService(
        logger=logging.getLogger(LOGGER_NAME),
        graph_provider=graph_provider,
        app_container=MagicMock(),
    )
    svc._get_or_create_knowledge_base = AsyncMock(return_value={})
    return svc


def _messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == LOGGER_NAME]


def _assert_no_personal_data(caplog: pytest.LogCaptureFixture) -> None:
    values = [v for v in PERSONAL.values() if isinstance(v, str)] + PERSONAL["businessPhones"]
    assert_not_logged([r for r in caplog.records if r.name == LOGGER_NAME], *values)


@pytest.fixture(autouse=True)
def _capture(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)


def _user_added_provider(existing_user: object = None) -> AsyncMock:
    gp = AsyncMock()
    gp.get_user_by_user_id = AsyncMock(return_value=None)
    gp.get_user_by_email = AsyncMock(return_value=existing_user)
    gp.get_document = AsyncMock(return_value={"_key": "org-1", "accountType": "enterprise"})
    gp.get_nodes_by_filters = AsyncMock(return_value=[])
    return gp


async def test_user_added_new_user_logs_ids_only(caplog: pytest.LogCaptureFixture) -> None:
    assert await _service(_user_added_provider()).process_event("userAdded", dict(PAYLOAD)) is True

    messages = _messages(caplog)
    _assert_no_personal_data(caplog)
    assert "Processing user added event for user u-1" in messages
    assert "Created or updated user u-1" in messages


async def test_user_added_existing_user_logs_ids_only(caplog: pytest.LogCaptureFixture) -> None:
    existing = MagicMock()
    existing.id = "graph-key-1"

    assert await _service(_user_added_provider(existing)).process_event("userAdded", dict(PAYLOAD)) is True

    messages = _messages(caplog)
    _assert_no_personal_data(caplog)
    assert "Created or updated user u-1" in messages


async def test_user_added_adopting_a_person_logs_the_user_key(caplog: pytest.LogCaptureFixture) -> None:
    existing = MagicMock()
    existing.id = "graph-key-1"
    gp = _user_added_provider(existing)
    gp.migrate_person_to_user = AsyncMock(return_value=PersonMigrationMode.MIGRATED)

    assert await _service(gp).process_event("userAdded", dict(PAYLOAD)) is True

    messages = _messages(caplog)
    _assert_no_personal_data(caplog)
    assert f"Adopted existing person for user graph-key-1 ({PersonMigrationMode.MIGRATED})" in messages


async def test_user_added_whose_adoption_fails_logs_the_user_key(caplog: pytest.LogCaptureFixture) -> None:
    """Adoption is best effort: the user is still created, and the error names the key."""
    existing = MagicMock()
    existing.id = "graph-key-1"
    gp = _user_added_provider(existing)
    gp.migrate_person_to_user = AsyncMock(side_effect=RuntimeError("graph down"))

    assert await _service(gp).process_event("userAdded", dict(PAYLOAD)) is True

    _assert_no_personal_data(caplog)
    errors = [r.getMessage() for r in caplog.records if r.name == LOGGER_NAME and r.levelno == logging.ERROR]
    assert errors == ["Failed to adopt existing person for user graph-key-1: RuntimeError: graph down"]


@pytest.mark.parametrize(("failures", "attempts", "logged"), [(1, 2, False), (100, 6, True)])
async def test_a_join_that_loses_a_write_conflict_is_tried_again(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, failures: int, attempts: int, logged: bool,
) -> None:
    existing = MagicMock()
    existing.id = "graph-key-1"
    gp = _user_added_provider(existing)
    gp.is_transient_error = MagicMock(return_value=True)
    refused = [RuntimeError("write-write conflict")] * failures
    gp.migrate_person_to_user = AsyncMock(side_effect=[*refused, PersonMigrationMode.MIGRATED])
    monkeypatch.setattr("asyncio.sleep", AsyncMock())

    assert await _service(gp).process_event("userAdded", dict(PAYLOAD)) is True

    assert gp.migrate_person_to_user.await_count == attempts
    failed = [r.getMessage() for r in caplog.records
              if r.name == LOGGER_NAME and r.levelno == logging.ERROR and "Failed to adopt" in r.getMessage()]
    assert bool(failed) is logged


async def test_user_added_that_fails_still_logs_no_personal_data(caplog: pytest.LogCaptureFixture) -> None:
    gp = _user_added_provider()
    gp.get_document = AsyncMock(return_value=None)

    assert await _service(gp).process_event("userAdded", dict(PAYLOAD)) is False

    messages = _messages(caplog)
    _assert_no_personal_data(caplog)
    assert "Organization not found: org-1" in messages


async def test_user_updated_logs_ids_only(caplog: pytest.LogCaptureFixture) -> None:
    gp = AsyncMock()
    gp.get_user_by_user_id = AsyncMock(return_value={"id": "graph-key-1", "isActive": True})

    assert await _service(gp).process_event("userUpdated", dict(PAYLOAD)) is True

    messages = _messages(caplog)
    _assert_no_personal_data(caplog)
    assert "Processing user updated event for user u-1" in messages
    assert "Updated user u-1" in messages


async def test_user_deleted_logs_ids_only(caplog: pytest.LogCaptureFixture) -> None:
    gp = AsyncMock()
    gp.get_user_by_user_id = AsyncMock(return_value=None)
    gp.get_user_by_email = AsyncMock(return_value=MagicMock(id="graph-key-1", user_id=None))
    svc = _service(gp)
    svc._remove_mcp_data = AsyncMock()
    svc._remove_personal_toolsets = AsyncMock()
    svc._remove_api_toolset_data = AsyncMock()
    svc._remove_personal_oauth_apps = AsyncMock()

    assert await svc.process_event("userDeleted", dict(PAYLOAD)) is True

    messages = _messages(caplog)
    _assert_no_personal_data(caplog)
    assert "Processing user deleted event for user u-1" in messages
    assert "Soft-deleted graph user graph-key-1" in messages


async def test_user_deleted_without_user_id_still_succeeds(caplog: pytest.LogCaptureFixture) -> None:
    """`userId` is optional on this event; logging it must not turn into a KeyError."""
    gp = AsyncMock()
    gp.get_user_by_email = AsyncMock(return_value=MagicMock(id="graph-key-1", user_id="u-1"))      # an event without one names no other user
    payload = {"orgId": "org-1", "email": PERSONAL["email"]}

    assert await _service(gp).process_event("userDeleted", payload) is True

    messages = _messages(caplog)
    _assert_no_personal_data(caplog)
    assert "Soft-deleted graph user graph-key-1" in messages


async def test_user_deleted_with_no_graph_user_logs_ids_only(caplog: pytest.LogCaptureFixture) -> None:
    gp = AsyncMock()
    gp.get_user_by_user_id = AsyncMock(return_value=None)
    gp.get_user_by_email = AsyncMock(return_value=None)

    assert await _service(gp).process_event("userDeleted", dict(PAYLOAD)) is False

    errors = [r.getMessage() for r in caplog.records if r.name == LOGGER_NAME and r.levelno == logging.ERROR]
    _assert_no_personal_data(caplog)
    assert errors == ["No graph user is the deleted user (user u-1)"]


async def test_a_kept_api_toolset_credential_of_a_deleted_user_is_logged_not_raised(caplog: pytest.LogCaptureFixture) -> None:
    from app.agents.openapi.models import (
        ApiToolsetCredentials,
        ApiToolsetInstance,
        AuthScheme,
        AuthType,
        CompiledOperation,
    )
    from app.agents.openapi.store import ApiToolsetStore
    from tests.support.in_memory_config import InMemoryConfigService

    class KeepsKeys(InMemoryConfigService):
        async def delete_config(self, key: str) -> bool:
            return False

    config = KeepsKeys()
    store = ApiToolsetStore(config)
    await store.save_instance(ApiToolsetInstance(
        id="i1", org_id="org-1", created_by="a", name="i1", spec_title="T", openapi_version="3.1.0", spec_hash="h",
        base_url="https://api.acme.test", timeout_seconds=10, created_at=1, updated_at=1,
        auth_scheme=AuthScheme(name="k", type=AuthType.API_KEY, location="header", param_name="K"),
        operations=[CompiledOperation(tool_name="t", method="GET", path="/t", input_schema={})],
    ))
    await store.save_credentials("i1", "u-1", ApiToolsetCredentials(api_key="k"))
    svc = _service(AsyncMock())
    svc.app_container.config_service.return_value = config
    await svc._remove_api_toolset_data("org-1", "u-1")
    failed = [r for r in caplog.records if r.name == LOGGER_NAME and r.getMessage() == "entity_event.step_failed"]
    assert len(failed) == 1 and failed[0].error_class == "unavailable" and failed[0].step == "remove_api_toolset_data"


async def test_a_step_whose_failure_redelivers_the_event_is_a_warning(caplog: pytest.LogCaptureFixture, monkeypatch) -> None:
    # The consumer's dead-letter line is the ERROR; each attempt before it is not a page.
    import app.edition_config
    import app.utils.oauth_config

    monkeypatch.setattr(app.edition_config, "resolve_config_service", lambda *_a: MagicMock())
    monkeypatch.setattr(app.utils.oauth_config, "remove_personal_oauth_apps", AsyncMock(side_effect=RuntimeError("bug")))
    svc = _service(AsyncMock())
    with pytest.raises(RuntimeError):
        await svc._remove_personal_oauth_apps("org-1", "u-1")

    failed = [r for r in caplog.records if r.name == LOGGER_NAME and r.getMessage() == "entity_event.step_failed"]
    assert [(r.step, r.error_class, r.levelno) for r in failed] == [
        ("remove_personal_oauth_apps", "internal", logging.WARNING),
    ]


async def test_a_sync_start_the_app_enabled_event_gets_past_keeps_its_class_level(caplog: pytest.LogCaptureFixture) -> None:
    # appEnabled acknowledges the event whether the start went out or not: nothing later records the failure.
    svc = _service(AsyncMock())
    svc.app_container.messaging_producer.send_message = AsyncMock(side_effect=RuntimeError("bug"))
    assert await svc._handle_sync_event("drive.start", {"connectorId": "c-1"}) is False

    (failed,) = [r for r in caplog.records if r.name == LOGGER_NAME and r.getMessage() == "entity_event.step_failed"]
    assert (failed.step, failed.error_class, failed.levelno) == ("send_sync_event", "internal", logging.ERROR)
