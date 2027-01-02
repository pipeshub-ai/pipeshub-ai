import asyncio
import contextlib
import inspect
import logging
import time
from collections.abc import AsyncIterator
from functools import partial
from typing import TYPE_CHECKING, Any
from urllib.parse import quote
from uuid import uuid4

from app import platform_events
from app.agents.agent_loop.cancellation import allow_user_runs, stop_user_runs
from app.agents.agent_loop.skills.graph_store import (
    erase_skill_author,
    transfer_skill_author,
)
from app.api.middlewares.caller_role import fetch_own_identity
from app.config.constants.arangodb import (
    AccountType,
    AppGroups,
    AppStatus,
    CollectionNames,
    Connectors,
    ConnectorScopes,
    OriginTypes,
    ProgressStatus,
)
from app.config.constants.service_accounts import is_a_service_account
from app.connectors.core.base.connector.connector_service import (
    connector_sync_lock,
    note_sync_started,
)
from app.connectors.core.base.connector.instance_lock import connector_init_lock
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    USER_LINK_MARK_TTL_MS,
)
from app.connectors.core.base.data_processor.indexing_off_deindex import (
    manual_indexing_on,
)
from app.connectors.core.base.data_processor.link_catchup import carried_stamp
from app.connectors.core.base.data_processor.storage_cleanup import StorageCleanupHelper
from app.connectors.core.base.data_store.graph_data_store import (
    GraphDataStore,
    ensure_written,
    retry_on_deadlock,
)
from app.connectors.core.base.event_service.event_service import BaseEventService
from app.connectors.core.base.user_access import delete_user_everywhere
from app.connectors.core.constants import ConnectorStateKeys
from app.connectors.core.sync.resume_claim import run_start_stamp, start_clock_fields
from app.connectors.core.sync.sync_coordinator import get_coordinator, stop_wait_sec
from app.connectors.core.sync.task_manager import reindex_task_manager
from app.connectors.services.connector_delete_request import request_connector_delete
from app.connectors.services.storage_release import release_connector_storage
from app.connectors.sources.localKB.handlers.kb_service import KnowledgeBaseService
from app.containers.connector import (
    ConnectorAppContainer,
)
from app.control_plane.directory.events import DIRECTORY_EVENT_TYPES
from app.core import org_context
from app.edition_services import get_data_entities_processor_cls, org_purge_extension
from app.exceptions.graph_db_exceptions import GraphIndexNotReady
from app.exceptions.non_retryable import NonRetryableError
from app.harness.knowledge.service import KnowledgePublications
from app.modules.citation_verifier.indexed_events import RECORD_INDEXED
from app.modules.indexing.record_diagnostics import WriteKind
from app.modules.indexing.record_diagnostics import reference as run_reference
from app.modules.indexing.record_republish import record_event
from app.schema.arango.documents import arango_graph_store
from app.schema.node_validator import SchemaValidationError
from app.services.cache.invalidation_hooks import (
    notify_connector_permissions_changed,
    notify_principals_changed,
)
from app.services.graph_db.common.record_visibility import (
    RecordVisibility,
    is_live_record,
)
from app.services.graph_db.common.utils import held_by_another_org
from app.services.graph_db.departments import (
    ensure_org_departments,
    link_org_departments,
    seed_departments,
)
from app.services.graph_db.entity_index_queries import APP_STATUS_DELETING
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from app.services.graph_db.user_email_identity import (
    is_account_node,
    released_address,
)
from app.services.graph_db.user_email_identity import (
    login_user_key as _login_user_key,
)
from app.services.messaging.config import messaging_env
from app.services.paid_cache import access as paid_cache_access
from app.services.paid_cache.repurge import schedule_org_repurge
from app.services.principal_lifecycle.org_purge import OrgPurgeDeps, purge_org
from app.services.principal_lifecycle.purge_results import write_org as write_org_result
from app.services.principal_lifecycle.user_connectors import (
    disable_personal_connectors,
    org_connector_ids,
)
from app.services.principal_lifecycle.user_handover import (
    follow_projects,
    give_back_handover,
    record_handover,
    returned_collections,
)
from app.services.principal_lifecycle.user_purge import PurgeDeps, purge_user
from app.services.principal_lifecycle.user_transfer import (
    HeirNotActiveError,
    project_owners,
    transfer_user_ownership,
)
from app.utils import error_class
from app.utils.error_class import error_text
from app.utils.logging_fields import log_fields
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from app.utils.user_errors import CONNECTOR_OFF

if TYPE_CHECKING:
    from app.connectors.core.base.data_store.data_store import TransactionStore

_REQUEUE_PAGE_SIZE = 100
# Reads of a user whose address is being written, when other writers keep changing it; then the event is redelivered.
_ADDRESS_ATTEMPTS = 3
# The walk of the parked records asks this often, and for this long, for an index that is still being built.
_PARKED_INDEX_POLL_S = 15.0
_PARKED_INDEX_WAIT_S = 3600.0
# A burst of added users is collected for this long, then linked by one pass per connector.
_LINK_DEBOUNCE_SEC = 10
# A pass waits for a running sync (it may be past its user step) for at most this many debounces.
_LINK_MAX_DEFERRALS = 360
# Parked by a turn-off, as opposed to AUTO_INDEX_OFF from the connector's own
# indexing filters, which carries no such reason.
_PARKED_WHILE_OFF = {
    "indexingStatus": ProgressStatus.AUTO_INDEX_OFF.value,
    "reason": CONNECTOR_OFF,
}


# Events that change who a person is or which apps they reach, and with it what they may read. Each moves the
# viewer-scope version (tests/unit/services/permissions/test_permission_writers_bump.py keeps this list complete).
PRINCIPAL_EVENTS = frozenset(
    {"userAdded", "userUpdated", "userDeleted", "userPurged", "appEnabled", "appDisabled", "orgDeleted"}
)
# The events of those that name one person: that person's own epoch moves too.
_USER_EVENTS = frozenset({"userAdded", "userUpdated", "userDeleted", "userPurged"})
ORG_PURGE_ACTOR = "system:orgPurge"


async def _resolved(value: Any) -> Any:  # noqa: ANN401
    """A container Resource hands back an awaitable until it is first initialised."""
    return await value if inspect.isawaitable(value) else value


def _user_email_unit(graph_provider: IGraphDBProvider, org_id: str, email: str) -> contextlib.AbstractAsyncContextManager[str | None]:
    """Neo4j's transaction holding the address (``Neo4jProvider.user_email_unit``); no transaction on the other stores."""
    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

    if isinstance(graph_provider, Neo4jProvider):
        return graph_provider.user_email_unit(org_id, email)
    return contextlib.nullcontext()


# Each one that misses means another toggle committed meanwhile; this many in a row is someone
# toggling non-stop, and the event is failed rather than looped on.
_DISABLE_WRITE_ATTEMPTS = 5


# Rounds of reading a user's default and writing one, lost each time to another writer of the same user.
_DEFAULT_KB_CLAIM_ATTEMPTS = 5


class _DefaultKnowledgeBaseNamedMeanwhile(Exception):
    """Another writer named the user's default after it was read: this transaction is rolled back."""


def _request_time(value: object) -> int | None:
    """The ``requestedAt`` of a userPurged event; None when absent (an older sender) or not a whole number."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _heir_of(payload: dict) -> str | None:
    """Who takes over a deleted user's work; only a delete names one."""
    return (payload.get("heirUserId") or None) if payload.get("reason") == "delete" else None


def _superseded_by_a_newer_toggle(payload: dict, app_doc: dict) -> bool:
    """Whether a toggle numbered after this event's turned the connector back on.

    A sync toggle numbers its event. A delete's carries the number of the last toggle, and
    putting the connector back takes the next one. An appDisabled without a number always
    disables. A newer toggle that left the connector off is not a reason to skip: disabling
    again stops what the first one should have, and writes the same value."""
    sent = payload.get(ConnectorStateKeys.TOGGLE_SEQ)
    current = app_doc.get(ConnectorStateKeys.TOGGLE_SEQ)
    if sent is None or current is None:
        return False
    return int(sent) < int(current) and bool(app_doc.get(ConnectorStateKeys.IS_ACTIVE))


def _enable_superseded_by_a_newer_toggle(payload: dict, app_doc: dict) -> bool:
    """Whether a toggle numbered after this appEnabled has been written since.

    A newer enable sends its own event, which starts the sync; a newer disable left the
    connector off, so this one must not start a sync on it. Either way this event has no
    work left. Two enables that overlap both write and send, and without this check both
    events start a sync."""
    sent = payload.get(ConnectorStateKeys.TOGGLE_SEQ)
    current = app_doc.get(ConnectorStateKeys.TOGGLE_SEQ)
    if sent is None or current is None:
        return False
    return int(sent) < int(current)


class EntityEventService(BaseEventService):
    def __init__(
        self,
        logger: logging.Logger,
        graph_provider: IGraphDBProvider,
        app_container: ConnectorAppContainer,
        *,
        publications: KnowledgePublications | None = None,
    ) -> None:
        self.logger = logger
        self.graph_provider = graph_provider
        self.graph_data_store = GraphDataStore(logger, graph_provider)
        # What retry_on_deadlock asks whether a failure is worth another attempt.
        self.data_store_provider = self.graph_data_store
        self._link_state: dict[str, dict] = {}
        self.app_container = app_container
        # Erasure never reads the publications flag (C-14 rule), so no configuration is needed here.
        self._publications = publications or KnowledgePublications(graph_provider, None)

    async def process_event(self, event_type: str, payload: dict) -> bool:
        """Handle entity-related events by calling appropriate handlers"""
        try:
            return await self._dispatch(event_type, payload)
        finally:
            if event_type in PRINCIPAL_EVENTS:
                # Success or not: a handler that failed half way may have changed edges. Nothing here widens access.
                fields = payload if isinstance(payload, dict) else {}
                person = fields.get("userId") if event_type in _USER_EVENTS else None
                await notify_principals_changed(
                    fields.get("orgId"), user_ids=[person] if isinstance(person, str) and person else [],
                )

    async def _dispatch(self, event_type: str, payload: dict) -> bool:
        try:
            if event_type == "orgCreated":
                return await self._handle_org_created(payload)
            elif event_type == "orgUpdated":
                return await self._handle_org_updated(payload)
            elif event_type == "orgDeleted":
                return await self._handle_org_deleted(payload)
            elif event_type == "orgPurged":
                return await self._handle_org_purged(payload)
            elif event_type == "userAdded":
                return await self._handle_user_added(payload)
            elif event_type == "userUpdated":
                return await self._handle_user_updated(payload)
            elif event_type == "userDeleted":
                return await self._handle_user_deleted(payload)
            elif event_type == "userPurged":
                return await self._handle_user_purged(payload)
            elif event_type == "appEnabled":
                return await self._handle_app_enabled(payload)
            elif event_type == "appDisabled":
                return await self._handle_app_disabled(payload)
            elif event_type in DIRECTORY_EVENT_TYPES or event_type == RECORD_INDEXED:
                # Node's directory caches (CPD-9) and its citation checks (MEM-V2-CIT-3b) follow these; this service
                # keeps nothing of them.
                return True
            else:
                raise NonRetryableError(f"unknown entity event type {event_type}")
        except SchemaValidationError as e:
            # Permanent: redelivering the event cannot make the payload valid. Handled, not retried.
            # The data processor marks an error it already logged and counted: report it once.
            if not getattr(e, "schema_reported", False):
                # Where and which rule, never the message: jsonschema's text quotes the rejected value.
                rule = e.original_error
                self.logger.error(
                    f"Entity event {event_type} rejected by schema validation (collection={e.collection})",
                    extra={"schema_path": getattr(rule, "json_path", None), "validator": getattr(rule, "validator", None)},
                )
                platform_events.emit("graph.write.rejected", collection=e.collection)
            return True

    async def _handle_sync_event(self,event_type: str, value: dict) -> bool:
        """Handle sync-related events by sending them to the sync-events topic"""
        try:
            # Prepare the message
            message = {
                'eventType': event_type,
                'payload': value,
                'timestamp': get_epoch_timestamp_in_ms()
            }

            # Keyed by connector like Node's sync events: an unkeyed start could
            # land on another partition than that connector's resyncs and be
            # consumed out of order with them.
            await self.app_container.messaging_producer.send_message(
                topic='sync-events',
                message=message,
                key=(value or {}).get("connectorId") or None,
            )

            self.logger.info(f"Successfully sent sync event: {event_type}")
            return True

        except Exception as e:
            # Its one caller (appEnabled) acknowledges the event anyway: this line is the only record, at its class's level.
            error_class.log_failure(self.logger, "entity_event.step_failed", e, step="send_sync_event")
            return False

    # ORG EVENTS
    async def _handle_org_created(self, payload: dict, *, bootstrap: bool = False) -> bool:
        """Handle organization creation event.

        ``bootstrap``: written for a caller's first request (ensure_user), not by the event. It only creates the org
        where there is none, so an org deleted after Node answered is not brought back.
        """

        accountType = (
            AccountType.ENTERPRISE.value
            if payload["accountType"] in [AccountType.BUSINESS.value, AccountType.ENTERPRISE.value]
            else AccountType.INDIVIDUAL.value
        )
        try:
            org_id = payload["orgId"]
            org_data = {
                "_key": org_id,
                "name": payload.get("registeredName", "Individual Account"),
                "accountType": accountType,
                "isActive": True,
                "createdAtTimestamp": get_epoch_timestamp_in_ms(),
                "updatedAtTimestamp": get_epoch_timestamp_in_ms(),
            }

            # Convert _key to id for provider
            org_data["id"] = org_data.pop("_key")

            if bootstrap:
                created = await self.graph_provider.create_node_if_absent(
                    org_id, CollectionNames.ORGS.value, {k: v for k, v in org_data.items() if k != "id"}
                )
            else:
                created = True
                await self.graph_provider.batch_upsert_nodes(
                    [org_data], CollectionNames.ORGS.value
                )
            # Before the early return, so a bootstrap retried after a failure that followed the org's write still gets them.
            try:
                await seed_departments(self.graph_provider)
                linked = await link_org_departments(self.graph_provider, payload["orgId"])
            except Exception as e:
                if not bootstrap:
                    raise  # the event is delivered again
                # A first request does not wait on departments: the orgCreated event and the start-up step write them.
                error_class.log_failure(self.logger, "entity_event.step_failed", e, step="org_departments")
                linked = 0
            if not created:
                return True  # it is there: the event, or what made it, did the rest

            if linked:
                self.logger.info(
                    f"Successfully created organization: {payload['orgId']} and relationships with departments"
                )
            else:
                self.logger.info(
                    f"Successfully created organization: {payload['orgId']}"
                )

            # Create "All" team for the org (first user will be added with OWNER in userAdded)
            await self._create_all_team_for_org(payload['orgId'], payload.get('userId'))

            return True

        except SchemaValidationError:
            raise  # permanent: _dispatch logs it once and the event is not redelivered
        except Exception as e:
            error_class.log_failure(self.logger, "entity_event.failed", e, level=logging.WARNING)  # message.end is the ERROR if dead-lettered
            raise

    async def _handle_org_updated(self, payload: dict) -> bool:
        """Handle organization update event"""
        try:
            org_data = {
                "_key": payload["orgId"],
                "name": payload["registeredName"],
                "updatedAtTimestamp": get_epoch_timestamp_in_ms(),
            }

            # Convert _key to id for provider
            org_data["id"] = org_data.pop("_key")

            # Batch upsert org
            await self.graph_provider.batch_upsert_nodes(
                [org_data], CollectionNames.ORGS.value
            )
            self.logger.info(
                f"Successfully updated organization: {payload['orgId']}"
            )
            return True

        except SchemaValidationError:
            raise  # permanent: _dispatch logs it once and the event is not redelivered
        except Exception as e:
            error_class.log_failure(self.logger, "entity_event.failed", e, level=logging.WARNING)  # message.end is the ERROR if dead-lettered
            raise

    async def _handle_org_deleted(self, payload: dict) -> bool:
        """Handle organization deletion event"""
        try:
            org_id = payload["orgId"]
            # Before the org is marked inactive: a failed erasure leaves the org active and reaches the consumer's
            # classifier like any other failure of this event (logged once below, retried only when transient).
            await self._publications.erase_org(org_id)
            org_data = {
                "_key": org_id,
                "isActive": False,
                "updatedAtTimestamp": get_epoch_timestamp_in_ms(),
            }

            # Convert _key to id for provider
            org_data["id"] = org_data.pop("_key")

            # Batch upsert org with isActive = False
            await self.graph_provider.batch_upsert_nodes(
                [org_data], CollectionNames.ORGS.value
            )
            await notify_principals_changed(org_id)  # before the cleanup below; see process_event
            self.logger.info(
                f"Successfully soft-deleted organization: {payload['orgId']}"
            )
            sole_org = await self._is_sole_org(org_id)
            await self._remove_mcp_data("org", payload["orgId"], sole_org=sole_org)
            await self._remove_personal_toolsets("org", payload["orgId"])
            await self._remove_api_toolset_data(payload["orgId"], sole_org=sole_org)
            # Erasure: every stored model output of the org. A storage failure raises, so the event is redelivered.
            await paid_cache_access.paid_cache_for(self.app_container.config_service(), self.logger).purge_org(org_id)
            # Redis can lose the marker while a parse that outlived the org is still running: one durable delayed
            # purge for the org removes whatever such a write left. A publish failure raises (redelivery).
            producer = self.app_container.messaging_producer
            if producer is None:
                # Nothing to publish with: the purge above already ran and the org is soft-deleted, so the event
                # completes. Redelivering cannot create a producer. Never log the payload.
                self.logger.warning("Org deleted, but no messaging producer is configured: the delayed paid-result re-purge was not scheduled")
            else:
                await schedule_org_repurge(producer, org_id)
            # Last: a connector that keeps syncing a deleted org is stopped here. A failure raises (redelivery), and
            # every step above is safe to run again.
            await self._disable_org_connectors(org_id)
            return True

        except SchemaValidationError:
            raise  # permanent: _dispatch logs it once and the event is not redelivered
        except Exception as e:
            error_class.log_failure(self.logger, "entity_event.failed", e, level=logging.WARNING)  # message.end is the ERROR if dead-lettered
            raise

    async def _disable_org_connectors(self, org_id: str) -> int:
        """One appDisabled per active connector of the org (knowledge bases have no sync), which writes isActive false,
        stops its sync and parks its queue. Returns how many were sent."""
        producer = self.app_container.messaging_producer
        if producer is None:
            self.logger.warning("Org deleted, but no messaging producer is configured: its connectors were not disabled")
            return 0
        apps = await self.graph_provider.get_org_apps(org_id, active_only=True, raise_on_error=True)
        sent = 0
        for app in apps:
            connector_id = app.get("_key") or app.get("id")
            if not connector_id or app.get("type") == Connectors.KNOWLEDGE_BASE.value:
                continue
            if await held_by_another_org(self.graph_provider, connector_id, app, org_id):
                self.logger.info(f"Connector {connector_id} of deleted org {org_id} stays on: another org links it")
                continue
            await producer.send_message(topic="entity-events", key=connector_id, message={
                "eventType": "appDisabled",
                "payload": {
                    "orgId": org_id,
                    "connectorId": connector_id,
                    "apps": [str(app.get("type", "")).replace(" ", "").lower()],
                    "appGroup": app.get("appGroup"),
                    "appGroupId": app.get("appGroupId"),
                    "scope": app.get("scope"),
                },
                "timestamp": get_epoch_timestamp_in_ms(),
            })
            sent += 1
        self.logger.info(f"Sent appDisabled for {sent} connector(s) of deleted org {org_id}")
        return sent

    async def _org_purge_deps(self, org_id: str) -> tuple[OrgPurgeDeps, Any]:
        """The org purge's stores, from this service's container; the second item is closed after the pass."""
        c = self.app_container
        config_service = c.config_service()
        helper = StorageCleanupHelper(self.logger, self.graph_provider, config_service)
        producer = c.messaging_producer

        async def release_storage(kb_id: str) -> bool | None:
            return await release_connector_storage(self.logger, helper, config_service, org_id=org_id, connector_id=kb_id)

        async def purge_paid_results(org: str) -> None:
            await paid_cache_access.paid_cache_for(config_service, self.logger).purge_org(org)
            if producer is not None:
                await schedule_org_repurge(producer, org)

        async def delete_connector(org: str, app: dict[str, Any]) -> None:
            if producer is None:
                raise RuntimeError("no messaging producer: a connector delete cannot be requested")
            connector_id = str(app.get("_key") or app.get("id") or "")
            if not connector_id:
                raise ValueError("request_connector_delete needs the connector's id")
            await request_connector_delete(self.graph_provider, producer, org, connector_id, app,
                                           config_service=config_service, actor=ORG_PURGE_ACTOR, logger=self.logger)

        async def remove_org_kv(org: str) -> None:
            sole_org = await self._is_sole_org(org)
            await self._remove_mcp_data("org", org, sole_org=sole_org)
            await self._remove_personal_toolsets("org", org)
            await self._remove_api_toolset_data(org, sole_org=sole_org)

        deps = OrgPurgeDeps(
            logger=self.logger,
            graph=self.graph_provider,
            config_service=config_service,
            kb_service=KnowledgeBaseService(self.logger, self.graph_provider, c.kafka_service(), config_service=config_service),
            release_storage=release_storage,
            registry=await _resolved(c.collection_registry()),
            vector_db=await _resolved(c.vector_db_service()),
            # Where this service has no entity index, the connector and knowledge base deletes clear the entities.
            entity_store=await _resolved(c.entity_vector_store()) if hasattr(c, "entity_vector_store") else None,
            purge_paid_results=purge_paid_results,
            request_connector_delete=delete_connector,
            remove_org_kv=remove_org_kv,
            extension=org_purge_extension(c),
        )
        return deps, helper

    async def _handle_org_purged(self, payload: dict) -> bool:
        """Node asks to erase a deleted org past its grace window: one bounded pass, its outcome written for Node to read.

        Handled once the result is stored, whatever it says: Node owns the retries. Raises only when the result cannot
        be stored, so the event is redelivered instead of Node waiting for an answer that never comes."""
        org_id = payload.get("orgId")
        if not org_id:
            raise NonRetryableError("orgPurged has no orgId")
        deps, helper = await self._org_purge_deps(org_id)
        try:
            result = await purge_org(deps, org_id, dry_run=payload.get("dryRun") is not False)
        finally:
            await helper.close()
        self.logger.info(f"Org purge of {org_id}: {result.get('state')}")
        await write_org_result(deps.config_service, org_id, result)
        return True

    # USER EVENTS
    async def ensure_user(self, org_id: str, user_id: str) -> bool:
        """Write a user of ``org_id`` into the graph when the events announcing them have not been consumed yet.

        A brand-new organisation's admin calls before its orgCreated and userAdded events reach this service. Callers
        pass only the request's own verified caller and org (app.utils.user_lookup.get_caller_user). The data is
        Node's live records of exactly that user and org: a deleted or disabled account, or a record of another org,
        writes nothing. The writes are the events' own handlers, so the events, when they arrive, find everything in
        place.
        """
        if not org_id or not user_id:
            return False
        try:
            config_service = self.app_container.config_service()
            user = await fetch_own_identity(
                config_service, org_id, user_id, f"/api/v1/users/internal/{quote(user_id, safe='')}"
            )
            if (
                not user or str(user.get("orgId")) != org_id or user.get("isDeleted") or user.get("isDisabled")
                or not user.get("email")
            ):
                return False
            if not await self.graph_provider.get_document(org_id, CollectionNames.ORGS.value, raise_on_error=True):
                org = await fetch_own_identity(config_service, org_id, user_id, "/api/v1/org/internal")
                if not org or str(org.get("_id")) != org_id:
                    return False
                org_payload = {"orgId": org_id, "accountType": org.get("accountType")}
                if org.get("registeredName"):
                    org_payload["registeredName"] = org["registeredName"]
                await self._handle_org_created(org_payload, bootstrap=True)
            else:
                # A bootstrap or event that wrote the org and then failed left it without departments: the next first request repairs them
                # (both writes are no-ops once they are there). A failure here does not stop the caller's user being written; the
                # orgCreated event and the start-up step write them too.
                try:
                    await ensure_org_departments(self.graph_provider, org_id)
                except Exception as e:
                    error_class.log_failure(self.logger, "entity_event.step_failed", e, step="ensure_user_departments")
            user_payload = {"orgId": org_id, "userId": user_id, "email": user["email"], "fullName": user.get("fullName") or ""}
            if user.get("kind"):
                user_payload["kind"] = user["kind"]
            try:
                written = bool(await self._handle_user_added(user_payload, bootstrap=True))
            finally:
                await notify_principals_changed(org_id)  # as process_event does for a userAdded
            if written:
                self.logger.info("Wrote the graph user ahead of its userAdded event", extra={"target_user_id": user_id})
            else:
                self.logger.info("Wrote no graph user ahead of its userAdded event: it exists, or was left to the event",
                                 extra={"target_user_id": user_id})
            return written
        except Exception as e:
            error_class.log_failure(self.logger, "entity_event.step_failed", e, step="ensure_user")
            return False

    async def _handle_user_added(self, payload: dict, *, bootstrap: bool = False) -> bool:
        """Handle user creation event.

        ``bootstrap``: written for the user's own first request (ensure_user), not by the event. It only creates a
        user where there is none, never touching one that exists: Node's answer is older than the write, and a user
        added and deleted meanwhile must stay deleted. Anything else is left to the events.
        """
        try:
            self.logger.debug("Processing user added event for user %s", payload.get("userId"))
            org_id = payload["orgId"]
            # The look-ups and the write hold the address a connector's user write holds, too: its user of this address is
            # adopted here, never written beside this one (two nodes would split the grants).
            async with _user_email_unit(self.graph_provider, org_id, payload["email"]) as txn:
                tx = {"transaction": txn} if txn else {}
                # The login user first, whatever its key (an address that changed must not leave it beside a new one);
                # then a connector's user of this address, which has no userId yet. raise_on_error: the providers
                # answer None to a failed read too, and "nobody" here would mint a second user for someone who is there.
                by_user_id = await self.graph_provider.get_user_by_user_id(
                    payload["userId"], org_id=org_id, raise_on_error=True, **tx
                )
                user_key = (by_user_id.get("id") or by_user_id.get("_key")) if by_user_id else None
                # A service account is found by its userId alone. Its address may have been another account's, and that one's
                # graph user, with all it was given, is never the new account's.
                if not user_key and not is_a_service_account(payload):
                    existing_user = await self.graph_provider.get_user_by_email(
                        payload["email"], raise_on_error=True, org_id=org_id, **tx
                    )
                    user_key = existing_user.id if existing_user else None
                    if user_key and not bootstrap:
                        user_key = await self._unless_another_account(
                            org_id, payload["userId"], payload["email"], user_key, **tx
                        )

                current_timestamp = get_epoch_timestamp_in_ms()
                if bootstrap and user_key:
                    return False
                existed = bool(user_key)

                if user_key:
                    user_data = {
                        "id": user_key,
                        "userId": payload["userId"],
                        "orgId": payload["orgId"],
                        "email": payload["email"],
                        "isActive": True,
                        "updatedAtTimestamp": current_timestamp,
                    }
                    if not arango_graph_store():
                        # A person's account now holds the node, so the orphan sweep must never take it.
                        user_data["connectorStub"] = False
                    # Set on the existing node too: a redelivered event arrives
                    # here rather than below. Left alone when
                    # absent, so an older producer cannot blank a value a newer
                    # one has already set. Nodes that predate the field are filled
                    # in by the backfill, not from here.
                    if payload.get("kind"):
                        user_data["kind"] = payload["kind"]
                    # From the collection that owns the answer. Left alone when absent, so a producer that says nothing cannot change it.
                    if payload.get("isDisabled") is not None:
                        user_data["isDisabled"] = bool(payload["isDisabled"])
                else:
                    user_key = _login_user_key(payload["orgId"], payload["userId"])
                    user_data = {
                        "id": user_key,
                        "userId": payload["userId"],
                        "orgId": payload["orgId"],
                        "email": payload["email"],
                        "fullName": payload.get("fullName", ""),
                        "firstName": payload.get("firstName", ""),
                        "middleName": payload.get("middleName", ""),
                        "lastName": payload.get("lastName", ""),
                        "designation": payload.get("designation", ""),
                        "businessPhones": payload.get("businessPhones", []),
                        "isActive": True,
                        # Absence means a person. Every producer of a service
                        # account sends this; nothing else needs to.
                        "kind": payload.get("kind") or "human",
                    # Absence means not disabled, so only a true value is worth
                    # storing; a person never carries this at all.
                    **(
                        {"isDisabled": True}
                        if payload.get("isDisabled") is True
                        else {}
                    ),
                        "createdAtTimestamp": current_timestamp,
                        "updatedAtTimestamp": current_timestamp,
                    }

                # Get org details to check account type
                org = await self.graph_provider.get_document(
                    org_id, CollectionNames.ORGS.value, **tx
                )
                if not org:
                    self.logger.error(f"Organization not found: {org_id}")
                    return False

                if bootstrap:
                    if org.get("isActive") is False or not await self.graph_provider.create_node_if_absent(
                        user_key, CollectionNames.USERS.value, {k: v for k, v in user_data.items() if k != "id"},
                        transaction=txn,
                    ):
                        return False
                else:
                    await self.graph_provider.batch_upsert_nodes(
                        [user_data], CollectionNames.USERS.value, **tx
                    )

            # Create edge between org and user if it doesn't exist
            edge_data = {
                "from_id": user_data["id"],
                "from_collection": CollectionNames.USERS.value,
                "to_id": payload["orgId"],
                "to_collection": CollectionNames.ORGS.value,
                "entityType": "ORGANIZATION",
                "createdAtTimestamp": current_timestamp,
            }
            await self.graph_provider.batch_create_edges(
                [edge_data],
                CollectionNames.BELONGS_TO.value,
            )

            # A restored user gets back the source accounts its address holds, as a new one gets those already synced. With its key, as
            # on an address change: a user re-added under a new address must lose the directory links of its old one.
            await self._relink_source_accounts(org_id, payload["email"], user_key=user_data["id"])

            # Adopt anything this email already accumulated as an external
            # collaborator. Never fatal: the account itself is what this event is for, and
            # letting a failed adoption bubble up would make Kafka redeliver forever while
            # the person still has no user.
            await self._adopt_existing_person(payload["email"], user_key, payload["orgId"])
            await self._open_custom_sources(org_id, payload["userId"])

            if existed and payload.get("restored") is True:
                await self._allow_answers(org_id, payload["userId"])
                # A restore inside the grace window: what the delete passed to the heir comes back first, so the
                # user's own default is found below instead of a second one being made.
                given = await give_back_handover(
                    self.graph_provider, self.app_container.config_service(), org_id, payload["userId"], user_key,
                    heir_user_id=payload.get("heirUserId"),
                    returned=returned_collections(payload),
                    projects_to_follow=payload.get("projectsToFollow") is True,
                )
                if given:
                    self.logger.info("Restored user %s: %d item(s) given back by the heir", user_key, given)

            # Get or create knowledge base for the user (creates app + all edges)
            kb_name = self._kb_name_from_user_added_payload(payload)
            await self._get_or_create_knowledge_base(user_key, payload["userId"], payload["orgId"], name=kb_name)

            # Get or create "All" team for org and add user with PERMISSION edge
            await self._get_or_create_all_team_and_add_user(payload["orgId"], user_key)

            self.logger.info("Created or updated user %s", payload["userId"])
            self._schedule_connector_link(payload["orgId"])
            return True

        except SchemaValidationError:
            raise  # permanent: _dispatch logs it once and the event is not redelivered
        except Exception as e:
            error_class.log_failure(self.logger, "entity_event.failed", e, level=logging.WARNING, target_user_id=payload.get("userId"))
            raise

    async def _unless_another_account(
        self, org_id: str, user_id: str, email: str, key: str, *, transaction: str | None = None,
    ) -> str | None:
        """``key``, the graph user that holds a new account's address, unless it is another account: then None, and the
        new account gets a node of its own. A removed one gives up the address and keeps everything else for its purge.
        In the caller's ``transaction``: an address given up must not outlive a write that failed."""
        tx = {"transaction": transaction} if transaction else {}
        users = CollectionNames.USERS.value
        for _ in range(_ADDRESS_ATTEMPTS):
            node = await self.graph_provider.get_document(key, users, raise_on_error=True, **tx)
            if not node or node.get("userId") == user_id or not await is_account_node(self.graph_provider, org_id, node, **tx):
                return key
            if node.get("isActive") is not False:
                # Its removal or its change of address is still on the way; that event settles the address.
                self.logger.warning("The address of a new account is still held by another one",
                                    extra={"target_user_id": user_id, "source_user_id": node.get("userId")})
                return None
            if await self.graph_provider.update_node_fields_if_match(
                key, users, {"email": released_address(str(node["userId"]))}, {"email": node.get("email"), "isActive": False}, **tx,
            ):
                return None
            # Restored, or given another address, since it was read: who holds this one is asked again.
            holder = await self.graph_provider.get_user_by_email(email, raise_on_error=True, org_id=org_id, **tx)
            if not holder:
                return None
            key = holder.id
        raise RuntimeError(f"graph user {key} kept changing while its address was given up")

    def _schedule_connector_link(self, org_id: str) -> None:
        """Ask the org's running connectors that link users to do so, without holding up the event.

        At most one pass per connector is in flight; adds that arrive meanwhile are folded
        into one more pass that starts after the debounce.
        """
        for connector_id, connector in list(getattr(self.app_container, "connectors_map", {}).items()):
            if not getattr(connector, "user_link_steps", ()):
                continue
            connector_org = getattr(connector.data_entities_processor, "org_id", None)
            if not connector_org or connector_org != org_id:
                continue
            state = self._link_state.setdefault(connector_id, {"dirty": False, "task": None})
            state["dirty"] = True
            if state["task"] is None:
                # Detached: later passes serve other events, not the one that started them.
                state["task"] = org_context.spawn_detached(
                    self._link_passes(connector_id, connector_org), name="connector_link"
                )

    async def _link_passes(self, connector_id: str, org_id: str) -> None:
        state = self._link_state[connector_id]
        deferrals = 0
        try:
            with org_context.for_org(org_id, job="connector_link"), log_fields(connector_id=connector_id):
                while state["dirty"]:
                    await asyncio.sleep(_LINK_DEBOUNCE_SEC)
                    state["dirty"] = False
                    if await self._link_connector(connector_id):
                        deferrals = 0
                    elif deferrals < _LINK_MAX_DEFERRALS:
                        deferrals += 1
                        state["dirty"] = True
        finally:
            state["task"] = None

    async def _link_connector(self, connector_id: str) -> bool:
        """Best effort: a user added after a connector's last user sync has no edge to it
        until the next sync, so run the connector's own user-link steps (the source alone
        decides what the user may reach). Holds connector_sync_lock for the whole pass, so a
        sync that is admitted meanwhile waits for it, and is not run while the connector syncs
        (the caller retries once it has ended) nor for a connector that is off or being
        deleted. Returns False only when deferred; never raises.
        """
        try:
            connector = getattr(self.app_container, "connectors_map", {}).get(connector_id)
            if connector is None:
                return True
            lock = connector_sync_lock(connector_id)
            if lock.locked():
                return False
            async with lock:
                coordinator = get_coordinator()
                if coordinator is not None and await coordinator.is_running(connector_id):
                    return False
                app = await self.graph_provider.get_document(connector_id, CollectionNames.APPS.value)
                if not app or not app.get("isActive", False) or app.get("status") == APP_STATUS_DELETING:
                    return True
                # A reindex sees this pass as it sees a sync (`unless_synced_since`), since the pass writes access too: it moves a
                # stand-in group's grants onto the user it stood for, which a reindex that read the source earlier would take back.
                # The start moves the start time (seen by a reindex that began before). The mark, rewritten while the pass runs, is
                # what a reindex that begins meanwhile, in any process, takes for a running sync. It is not cleared at the end: a
                # pass in another process may share it, so it goes stale instead. A pass whose mark is not written does not run on.
                # A write gets a quarter of the TTL, as does the wait between writes: the next mark lands at most 3/4 of the
                # TTL after the last one's time, before it expires. A write that misses its deadline stops the pass.
                async def mark(*keys: str) -> None:
                    now = get_epoch_timestamp_in_ms()
                    stamps = dict.fromkeys(keys, now)
                    if ConnectorStateKeys.LAST_SYNC_STARTED_AT in stamps:
                        # The boot resume reads a start time against the claim store's clock.
                        stamps[ConnectorStateKeys.LAST_SYNC_STARTED_AT] = run_start_stamp(connector_id)
                        stamps.update(start_clock_fields(connector_id, stamps[ConnectorStateKeys.LAST_SYNC_STARTED_AT]))
                        stamps.update(carried_stamp(app, stamps[ConnectorStateKeys.LAST_SYNC_STARTED_AT]))
                    ensure_written(await asyncio.wait_for(self.graph_provider.batch_upsert_nodes(
                        [{"id": connector_id, **stamps}], CollectionNames.APPS.value,
                    ), USER_LINK_MARK_TTL_MS / 4000), "the user-link pass mark")

                note_sync_started(connector_id)
                await mark(ConnectorStateKeys.LAST_SYNC_STARTED_AT, ConnectorStateKeys.USER_LINK_STARTED_AT)
                # Under the prefix that deleting the connector or turning it off already stops: a pass that ran on would
                # write groups for a connector that is gone. The lock keeps two passes apart, not the name.
                link = await reindex_task_manager.start_sync(f"reindex:{connector_id}:link-users:{uuid4().hex}", connector.link_new_users())
                try:
                    while not (await asyncio.wait({link}, timeout=USER_LINK_MARK_TTL_MS / 4000))[0]:
                        await mark(ConnectorStateKeys.USER_LINK_STARTED_AT)
                    if not link.cancelled():
                        await link
                finally:
                    if not link.done():
                        link.cancel()
                        await asyncio.gather(link, return_exceptions=True)
        except Exception as e:
            error_class.log_failure(self.logger, "entity_event.step_failed", e, step="link_users")
        return True

    async def _handle_user_updated(self, payload: dict) -> bool:
        """Handle user update event"""
        try:
            self.logger.debug("Processing user updated event for user %s", payload.get("userId"))
            # raise_on_error: the providers answer None to a failed read too, and
            # "not found" would hide the outage from the classifier.
            org_id = payload["orgId"]
            for _ in range(_ADDRESS_ATTEMPTS):
                existing_user = await self.graph_provider.get_user_by_user_id(
                    payload["userId"], org_id=org_id, raise_on_error=True
                )

                if not existing_user:
                    self.logger.error(f"User not found with userId: {payload['userId']}")
                    return False

                user_id = existing_user.get("id") or existing_user.get("_key")
                new_email = payload["email"]
                # A removed account that gave up its address keeps the one it got: an update from before, delivered late,
                # must not take the address, and the source accounts at it, back from the account that has it now. Its state is not
                # asked: the removal itself may still be on its way, and a restore writes the address with the active state.
                if existing_user.get("email") == released_address(str(payload["userId"])):
                    new_email = existing_user["email"]
                # Never in the upsert below: written only while the account is as it was read, and one that gives up its
                # address meanwhile is read again.
                if new_email == existing_user.get("email") or await self.graph_provider.update_node_fields_if_match(
                    user_id, CollectionNames.USERS.value, {"email": new_email},
                    {field: existing_user.get(field) for field in ("email", "isActive")},
                ):
                    break
            else:
                raise RuntimeError(f"graph user {user_id} kept changing while its address was written")
            user_data = {
                "id": user_id,
                "userId": payload["userId"],
                "orgId": org_id,
                "fullName": payload.get("fullName", ""),
                "firstName": payload.get("firstName", ""),
                "middleName": payload.get("middleName", ""),
                "lastName": payload.get("lastName", ""),
                "designation": payload.get("designation", ""),
                "businessPhones": payload.get("businessPhones", []),

                "updatedAtTimestamp": get_epoch_timestamp_in_ms(),
            }

            # `isActive` is deliberately absent from the fields above. Soft
            # delete writes `isActive: False` (`_handle_user_deleted`) and
            # these upserts merge, so any `True` here would overwrite it. The
            # two handlers run at the same time: delete and update are
            # separate event types on one stream, the chart runs two connector
            # replicas in the same consumer group
            # (`app/services/messaging/utils.py:239`), and each can take one.
            # A `True` decided before a delete commits would land after it and
            # put a removed user back. The field belongs to the events that
            # own it — create, delete and restore. A rename is no evidence
            # that a user still exists.

            # The only signal the graph gets that an account was switched
            # off. Written only when the event carries it, so an update that
            # says nothing about it — one from a producer that predates the
            # field — cannot switch an account back on.
            if payload.get("isDisabled") is not None:
                user_data["isDisabled"] = bool(payload["isDisabled"])
            # The person's own instructions for the assistant, sent only by the route that saves them (empty: removed).
            # Left alone when absent, so an update about anything else keeps them.
            if isinstance(payload.get("personalInstructions"), str):
                user_data["personalInstructions"] = payload["personalInstructions"]

            # Add only non-null optional fields
            optional_fields = [
                "fullName",
                "firstName",
                "middleName",
                "lastName",
            ]
            user_data.update(
                {
                    key: payload[key]
                    for key in optional_fields
                    if payload.get(key) is not None
                }
            )

            # Batch upsert user
            await self.graph_provider.batch_upsert_nodes(
                [user_data], CollectionNames.USERS.value
            )
            if new_email:
                # the source accounts at an old address are not this user's any more; the ones at this one may be. Run even when the
                # stored address already matches: a redelivery after a failed move finds it stored, and the move is idempotent.
                await self._relink_source_accounts(org_id, new_email, user_key=user_id)

            # A node written before the field existed carries no `isActive`,
            # and the permission reads filter on `isActive == true`, so such a
            # node drops out of them. Stamped here rather than merged above
            # because the condition is evaluated inside the write: a delete
            # that lands first leaves `False` in place and this does nothing.
            # Skipped outright when the read already saw the field, which is
            # every account created since.
            if existing_user.get("isActive") is None:
                await self.graph_provider.update_node_fields_if_match(
                    user_id,
                    CollectionNames.USERS.value,
                    {"isActive": True},
                    {"isActive": None},
                )

            # Only the event of an account switched off or on carries the field. Switched on again, the connectors stay
            # off until the person turns them on.
            if payload.get("isDisabled") is True:
                await self._stop_running_answers(org_id, payload["userId"])
                stopped = await disable_personal_connectors(
                    self.graph_provider, self.app_container.messaging_producer, org_id, payload["userId"],
                )
                self.logger.info("Deactivated user %s: %d personal connector(s) turned off", payload["userId"], stopped)
            elif payload.get("isDisabled") is False:
                await self._allow_answers(org_id, payload["userId"])

            self.logger.info("Updated user %s", payload["userId"])
            return True

        except SchemaValidationError:
            raise  # permanent: _dispatch logs it once and the event is not redelivered
        except Exception as e:
            error_class.log_failure(self.logger, "entity_event.failed", e, level=logging.WARNING, target_user_id=payload.get("userId"))
            raise

    async def _deleted_user_key(self, payload: dict) -> str | None:
        """The graph key of the user a userDeleted or userPurged event names, or None: no such user."""
        org_id = payload["orgId"]
        user_id = payload.get("userId")
        # The user the event names, by its userId first: the address may belong to a user added since (another userId, and
        # events of two users are not ordered). Then a user of the event's org with this address, never a group, a person,
        # another org's user or one that carries another userId. raise_on_error: a failed read must not read as "no such user".
        by_user_id = await self.graph_provider.get_user_by_user_id(user_id, org_id=org_id, raise_on_error=True) if user_id else None
        if by_user_id:      # a userId is one account, of one org (as userAdded resolves it)
            return by_user_id.get("id") or by_user_id.get("_key")
        existing_user = await self.graph_provider.get_user_by_email(payload["email"], raise_on_error=True, org_id=org_id)
        if existing_user is not None and user_id and existing_user.user_id not in (None, "", user_id):
            existing_user = None
        return existing_user.id if existing_user else None

    async def _handle_user_deleted(self, payload: dict) -> bool:
        """Handle user deletion event"""
        try:
            self.logger.debug("Processing user deleted event for user %s", payload.get("userId"))
            org_id = payload["orgId"]
            user_id = payload.get("userId")
            existing_user_id = await self._deleted_user_key(payload)
            if not existing_user_id:
                self.logger.error("No graph user is the deleted user (user %s)", user_id)
                return False

            # Without the address: it stays as it is stored, also when it is given up while this event is handled.
            user_data = {
                "id": existing_user_id,
                "orgId": org_id,
                "isActive": False,
                "updatedAtTimestamp": get_epoch_timestamp_in_ms(),
            }
            # An older release wrote accounts without the mark that tells them from a connector's stub (is_account_node):
            # whoever gets the address next must not be given what this one had.
            node = await self.graph_provider.get_document(existing_user_id, CollectionNames.USERS.value, raise_on_error=True)
            if node and node.get("userId") == user_id and not node.get("kind"):
                user_data["kind"] = "human"

            # Batch upsert user with isActive = False
            await self.graph_provider.batch_upsert_nodes(
                [user_data], CollectionNames.USERS.value
            )
            skills_failed: Exception | None = None
            closing_failed: Exception | None = None
            try:
                # At once, before any awaited cleanup: until it moves, a scope read before the delete is still served.
                await notify_principals_changed(org_id)
                if user_id:
                    await self._stop_running_answers(org_id, user_id)
                await self._unlink_source_accounts(existing_user_id)
                await notify_principals_changed(org_id)      # again, for what the unlink changed
                self.logger.info("Soft-deleted graph user %s", existing_user_id)
                # A failed skill erasure (its files' storage unreachable) must not keep the user's credentials: the
                # cleanup below runs first, and the failure is raised after it, so the event is redelivered.
                # A suspended user may come back with their skills; an heir takes them over (_pass_on).
                if payload.get("reason") != "suspend" and not _heir_of(payload):
                    try:
                        # Skills may be stamped under the graph key (REST) or the user id (run time).
                        erased, reassigned = await erase_skill_author(
                            self.graph_provider, org_id, [existing_user_id, payload.get("userId")],
                        )
                        self.logger.info(
                            "Skills of deleted graph user %s: erased=%s, passed to the org=%s",
                            existing_user_id, erased, reassigned,
                        )
                    except Exception as e:
                        error_class.log_failure(
                            # Its class's level: the skill records are gone before the files, so a redelivery finds nothing
                            # left to purge and this line is the last record of files left in storage.
                            self.logger, "entity_event.step_failed", e, step="erase_skill_author", target_user_id=user_id,
                        )
                        skills_failed = e
                if payload.get("userId"):
                    await self._remove_mcp_data("user", payload["orgId"], payload["userId"])
                    await self._remove_personal_toolsets("user", payload["orgId"], payload["userId"])
                    await self._remove_api_toolset_data(payload["orgId"], payload["userId"])
                    await self._remove_personal_oauth_apps(org_id, user_id)
                await self._after_user_deactivated(payload, existing_user_id)
            finally:
                # Last: a store that is busy must not keep what is served from a cache, or the credentials. And also when
                # one of them could not be removed. A return through this release closes the doors to custom sources
                # first; one through an older release does not. A suspension leaves them: whoever the directory brings back under the
                # same id keeps what they had.
                if user_id and payload.get("reason") != "suspend":
                    closing_failed = await self._close_custom_sources(org_id, user_id)
            await self._pass_on(payload, existing_user_id, org_id)
            for failed in (skills_failed, closing_failed):
                if failed is not None:
                    raise failed
            return True

        except SchemaValidationError:
            raise  # permanent: _dispatch logs it once and the event is not redelivered
        except Exception as e:
            error_class.log_failure(self.logger, "entity_event.failed", e, level=logging.WARNING, target_user_id=payload.get("userId"))
            raise

    async def _stop_running_answers(self, org_id: str, user_id: str) -> None:
        """The answer a person is waiting for stops with their account. A failure is only logged: the answer ends by
        itself, and the rest of the deactivation must not wait for it."""
        try:
            await stop_user_runs(org_id, user_id)
        except Exception as e:
            error_class.log_failure(
                self.logger, "entity_event.step_failed", e, step="stop_user_runs", target_user_id=user_id,
            )

    async def _allow_answers(self, org_id: str, user_id: str) -> None:
        """An account switched on again asks at once: the stop of its deactivation must not end the new answer. A failure
        is only logged: the stop mark runs out by itself within seconds."""
        try:
            await allow_user_runs(org_id, user_id)
        except Exception as e:
            error_class.log_failure(
                self.logger, "entity_event.step_failed", e, step="allow_user_runs", target_user_id=user_id,
            )

    async def _unlink_source_accounts(self, user_key: str) -> None:
        """A deleted user reads nothing through the source accounts it was linked to. The accounts stay (they are the connector's and hold
        its grants): a restore links them again (``_relink_source_accounts``). A failed delete raises, so the event is redelivered."""
        async with self.graph_data_store.transaction() as tx_store:
            await tx_store.delete_edges_between_collections(
                user_key, CollectionNames.USERS.value, CollectionNames.AUTHENTICATED_AS.value, CollectionNames.SOURCE_ACCOUNTS.value,
            )

    async def _relink_source_accounts(self, org_id: str, email: str, user_key: str | None = None) -> None:
        """Link the user with this address to the source accounts that hold it, in every connector that keeps its accounts in the graph
        (the same rule as a user sync: one live account per connector, or none). With ``user_key`` that user is the one linked, whoever
        else still holds the address, and the connectors it is linked in now are relinked too, so a link made for its old address goes.
        A connector with the setting off is not touched."""
        from app.connectors.core.base.data_processor.source_accounts import (
            SourceAccountGraph,
            graph_mode_key,
        )

        address = email.lower()
        found = await self.graph_provider.get_nodes_by_filters(
            CollectionNames.SOURCE_ACCOUNTS.value, {"email": address, "orgId": org_id}, raise_on_error=True,
        )
        connectors = {a.get("connectorId") for a in found if a.get("connectorId")}
        if user_key:
            linked = await self.graph_provider.get_edges_from_node(
                f"{CollectionNames.USERS.value}/{user_key}", CollectionNames.AUTHENTICATED_AS.value, raise_on_error=True,
            )
            connectors |= {e.get("connectorId") for e in linked if e.get("via") == "directory" and e.get("connectorId")}
        config = self.app_container.config_service()
        for connector_id in sorted(connectors):
            mode = await config.get_config(graph_mode_key(connector_id), use_cache=False)
            if not (isinstance(mode, dict) and mode.get("enabled") is True):
                continue
            async with self.graph_data_store.transaction() as tx_store:
                await SourceAccountGraph(connector_id, org_id, self.logger).relink(tx_store, [address], user_key=user_key)

    async def _after_user_deactivated(self, payload: dict, user_key: str) -> None:
        """What a delete or a suspend adds to the deactivation (``reason``; an event without one, from an older sender,
        adds nothing). Suspend: the personal connectors stop. Delete: also the user's
        per-user connections to the org's connectors go (``_pass_on`` does the rest). Each step can run
        again, and a failure raises so the event is redelivered."""
        reason = payload.get("reason")
        if reason not in ("delete", "suspend") or not payload.get("userId"):
            return
        org_id, user_id = payload["orgId"], payload["userId"]
        stopped = await disable_personal_connectors(
            self.graph_provider, self.app_container.messaging_producer, org_id, user_id,
        )
        self.logger.info("Deactivated user %s (%s): %d personal connector(s) turned off", user_key, reason, stopped)
        if reason != "delete":
            return
        removed = await delete_user_everywhere(
            self.app_container.config_service(), await org_connector_ids(self.graph_provider, org_id), user_id,
        )
        self.logger.info("Deleted user %s: %d per-user connection(s) removed", user_key, removed)

    async def _close_custom_sources(self, org_id: str, user_id: str) -> Exception | None:
        """Closes what the account could open in custom sources; ``process_event`` drops what was cached meanwhile. Answers
        the failure: what is left to do for the account goes on, and the caller raises it after that."""
        try:
            await self.graph_provider.close_push_doors(org_id, [user_id])
        except Exception as e:
            error_class.log_failure(
                self.logger, "entity_event.step_failed", e, level=logging.WARNING, step="close_push_doors", target_user_id=user_id,
            )
            return e
        return None

    async def _pass_on(self, payload: dict, user_key: str, org_id: str) -> None:
        """What a deleted user owns passes to the heir. Each step can run again, and a failure raises so the event is
        redelivered."""
        if payload.get("reason") != "delete" or not payload.get("userId"):
            return
        user_id = payload["userId"]
        heir = _heir_of(payload)
        if heir:
            heir_doc = await self.graph_provider.get_user_by_user_id(heir, org_id=org_id, raise_on_error=True) or {}
            heir_key = str(heir_doc.get("id") or heir_doc.get("_key") or "")
            config_service = self.app_container.config_service()

            async def record(items: list[dict]) -> None:
                await record_handover(
                    self.graph_provider, config_service, org_id, user_id, heir_user_id=heir, heir_key=heir_key, items=items,
                )

            # The admin chose to delete their data: only what someone else reaches moves now; the purge deletes the
            # rest (skills included), so a restore inside the grace window still finds it all.
            delete_data = payload.get("deleteData") is True
            owners = project_owners(payload)
            await follow_projects(self.graph_provider, config_service, org_id, user_id, user_key, owners)
            user = await self.graph_provider.get_document(user_key, CollectionNames.USERS.value, raise_on_error=True)
            is_service = (user or {}).get("kind") == "service"
            transfer = partial(
                transfer_user_ownership, self.graph_provider, org_id, user_key=user_key, user_id=user_id, heir_user_id=heir,
                record=record if heir_key else None, only_shared=delete_data, project_owners=owners,
            )
            passed_on = True
            try:
                moved = await transfer()
            except HeirNotActiveError:
                # Another delivery would find the same. An heir who is only switched off has the person's projects, and
                # their files belong with them; a removed one has passed them on, so the files wait. What else the person
                # owned stays theirs: a restore finds it, and the purge, which chooses an heir again, moves it. A service
                # account never comes back, so nothing waits for it.
                moved = await transfer(also_to_inactive="everything" if is_service else "project files")
                passed_on = is_service
                self.logger.warning(
                    "Deleted user %s: the heir is removed or switched off: %s passed on", user_key,
                    "everything" if is_service else f"only {moved.kbs} project collection(s)",
                )
            if passed_on:
                skills, reassigned = (0, 0) if delete_data else await transfer_skill_author(
                    self.graph_provider, org_id, [user_key, user_id], moved.heir_key, record=record,
                )
                self.logger.info(
                    "Deleted user %s: passed to %s: %d knowledge base(s), %d agent(s) (%d switched off), %d template(s), "
                    "%d skill(s), %d team(s); %d shared skill(s) passed to the org",
                    user_key, moved.heir_key, moved.kbs, moved.agents, moved.deactivated_agents, moved.templates,
                    skills, moved.teams, reassigned,
                )
            # A person comes back with what was shared with them. A service account never does: the next one of its name
            # is another account, so nothing stays shared with this one.
            if is_service:
                async with self.graph_data_store.transaction() as tx_store:
                    await tx_store.delete_edges_from(user_key, CollectionNames.USERS.value, CollectionNames.PERMISSION.value)
                await notify_principals_changed(org_id)

    async def _handle_user_purged(self, payload: dict) -> bool:
        """The purge of a deleted user (Node's ``userPurge`` janitor task). The answer goes to the key-value store,
        not to a redelivery, so this returns True once it is stored."""
        from app.modules.transformers.blob_storage import BlobStorage

        org_id, user_id = payload["orgId"], payload["userId"]
        user_key = await self._deleted_user_key(payload)
        config_service = self.app_container.config_service()

        async def erase_user_kv() -> None:
            await self._remove_mcp_data("user", org_id, user_id)
            await self._remove_personal_toolsets("user", org_id, user_id)
            await self._remove_api_toolset_data(org_id, user_id)

        deps = PurgeDeps(
            graph=self.graph_provider,
            config_service=config_service,
            producer=self.app_container.messaging_producer,
            blobs=BlobStorage(logger=self.logger, config_service=config_service, graph_provider=self.graph_provider),
            erase_user_kv=erase_user_kv,
            logger=self.logger,
            delete_kb=lambda kb_id: KnowledgeBaseService(
                self.logger, self.graph_provider, self.app_container.kafka_service(), config_service=config_service,
            ).delete_unchecked(kb_id, org_id),
        )
        result = await purge_user(
            deps, org_id, user_id, user_key, payload.get("heirUserId") or None,
            dry_run=payload.get("dryRun") is not False,
            connector_deletes=[str(c) for c in payload.get("connectorDeletes") or [] if c],
            delete_data=payload.get("deleteData") is True,
            requested_at=_request_time(payload.get("requestedAt")),
            project_owners=project_owners(payload),
            passed_on_chats=(
                [str(c) for c in payload["passedOnChats"]] if isinstance(payload.get("passedOnChats"), list) else None
            ),
        )
        if result["state"] == "done":
            await notify_principals_changed(org_id)
        return True

    async def _is_sole_org(self, org_id: str) -> bool:
        """Whether `org_id` is the only organisation there is (deleted ones count): then every org-wide record whose
        key names no org is its own. Only such keys consult it, and a store that scopes keys by org lists none. A
        failed lookup answers False, so nothing is guessed."""
        try:
            orgs = await self.graph_provider.get_all_orgs(active=False, raise_on_error=True)
        except Exception as e:
            error_class.log_failure(self.logger, "entity_event.step_failed", e, step="list_orgs")
            return False
        return [str(o.get("_key") or o.get("id")) for o in orgs or []] == [org_id]

    async def _remove_mcp_data(
        self, owner_kind: str, org_id: str, user_id: str | None = None, *, sole_org: bool = False,
    ) -> None:
        """MCP servers and credentials go with their user or org, so nothing keeps refreshing
        their tokens. The graph change is already done, so a failure here is logged, not raised."""
        from app.agents.mcp import lifecycle as mcp_lifecycle

        try:
            config_service = self.app_container.config_service()
            if owner_kind == "org":
                removed = await mcp_lifecycle.remove_org_mcp_data(config_service, org_id, sole_org=sole_org)
            else:
                removed = await mcp_lifecycle.remove_user_mcp_data(config_service, org_id, user_id or "")
            self.logger.info(f"Removed {len(removed)} MCP keys for deleted {owner_kind} {user_id or org_id}")
        except Exception as e:
            error_class.log_failure(self.logger, "entity_event.step_failed", e, step="remove_mcp_data", target_user_id=user_id)

    async def _remove_personal_toolsets(self, owner_kind: str, org_id: str, user_id: str | None = None) -> None:
        """Personal toolset instances, with their sign-ins and tool rules, go with their user or org,
        so nothing keeps refreshing their tokens. Logged, not raised, as for MCP data."""
        from app.agents import toolset_store

        try:
            config_service = self.app_container.config_service()
            if owner_kind == "org":
                removed = await toolset_store.remove_org_personal_instances(config_service, org_id)
            else:
                removed = await toolset_store.remove_user_personal_instances(config_service, org_id, user_id or "")
                # Their sign-ins to the org's instances too, so no refresh keeps them alive.
                signed_out = await toolset_store.delete_owner_credentials(config_service, user_id or "")
                self.logger.info(f"Removed {signed_out} toolset sign-in(s) of deleted user {user_id}")
            self.logger.info(f"Removed {removed} personal toolset instance(s) for deleted {owner_kind} {user_id or org_id}")
        except Exception as e:
            error_class.log_failure(self.logger, "entity_event.step_failed", e, step="remove_personal_toolsets", target_user_id=user_id)

    async def _remove_personal_oauth_apps(self, org_id: str, user_id: str) -> None:
        """A deleted user's own connector OAuth apps: no one else may use them, so their client
        secrets go. Unlike the steps above, a failure is raised: the event is redelivered and the
        client secrets do not stay behind. Every step before this one is safe to run again."""
        # The edition's own: EE keeps each org's OAuth apps under that org.
        from app.edition_config import resolve_config_service
        from app.utils.oauth_config import remove_personal_oauth_apps

        try:
            await remove_personal_oauth_apps(resolve_config_service(self.app_container, org_id), org_id, user_id)
        except Exception as e:
            error_class.log_failure(
                self.logger, "entity_event.step_failed", e, level=logging.WARNING, step="remove_personal_oauth_apps",
                target_user_id=user_id,
            )
            raise
        self.logger.info("Removed the deleted user's personal OAuth apps")

    async def _remove_api_toolset_data(self, org_id: str, user_id: str | None = None, *, sole_org: bool = False) -> None:
        """A deleted org's API toolsets, or a deleted user's credentials for them. The graph
        change is already done, so a failure here is logged, not raised."""
        from app.agents.openapi.store import ApiToolsetStore

        try:
            store = ApiToolsetStore(self.app_container.config_service())
            if user_id:
                await store.remove_owner(org_id, user_id)
            else:
                await store.remove_org(org_id, sole_org=sole_org)
        except Exception as e:
            error_class.log_failure(self.logger, "entity_event.step_failed", e, step="remove_api_toolset_data", target_user_id=user_id)

    # APP EVENTS
    async def _handle_app_enabled(self, payload: dict) -> bool:
        """Handle app enabled event"""
        try:
            org_id = payload["orgId"]
            apps = payload["apps"]
            sync_action = payload.get("syncAction", "none")
            connector_id = payload.get("connectorId", "")
            scope = payload.get("scope", ConnectorScopes.PERSONAL.value)
            full_sync = payload.get("fullSync", False)
            synced_by = payload.get("syncedBy", "")
            # Get org details to check account type
            org = await self.graph_provider.get_document(
                org_id, CollectionNames.ORGS.value
            )
            if not org:
                self.logger.error(f"Organization not found: {org_id}")
                return False

            if connector_id and payload.get(ConnectorStateKeys.TOGGLE_SEQ) is not None:
                app_doc = await self.graph_provider.get_document(
                    connector_id, CollectionNames.APPS.value
                )
                if app_doc and app_doc.get("status") == APP_STATUS_DELETING:
                    # A toggle that read the connector just before its delete was marked: nothing to start.
                    self.logger.info(f"Skipping app enabled event for connector {connector_id}: it is being deleted")
                    return True
                if app_doc and _enable_superseded_by_a_newer_toggle(payload, app_doc):
                    self.logger.info(
                        f"Skipping app enabled event for connector {connector_id}: a newer toggle "
                        f"(#{app_doc.get(ConnectorStateKeys.TOGGLE_SEQ)}) was written after this one "
                        f"(#{payload.get(ConnectorStateKeys.TOGGLE_SEQ)})"
                    )
                    return True

            for app_name in apps:
                if sync_action == "immediate":
                    # Start sync for each app (connector already initialized for standard connectors)
                    await self._handle_sync_event(
                        event_type=f"{app_name.lower()}.start",
                        value={
                            "orgId": org_id,
                            "connector": app_name,
                            "connectorId": connector_id,
                            "scope": scope,
                            "fullSync": full_sync,
                            "syncedBy": synced_by,
                            "trigger": "enable",
                        },
                    )

            if connector_id:
                await self._start_requeue_of_parked_records(connector_id)

            self.logger.info(f"Successfully enabled apps for org: {org_id}")
            return True

        except SchemaValidationError:
            raise  # permanent: _dispatch logs it once and the event is not redelivered
        except Exception as e:
            error_class.log_failure(self.logger, "entity_event.failed", e, level=logging.WARNING)  # message.end is the ERROR if dead-lettered
            raise

    async def _write_app_disabled(self, payload: dict, app_doc: dict) -> bool | None:
        """Write isActive false, unless a newer toggle turned the connector back on.

        Returns True when written, False when superseded, None when the app went away. A
        numbered event writes only while the app still has the number it was checked
        against, so an on that commits between the read and the write is seen, not
        overwritten; an event without a number writes as it always has.
        """
        connector_id = payload.get("connectorId", "")
        apps = CollectionNames.APPS.value
        disabled = {"isActive": False, "updatedAtTimestamp": get_epoch_timestamp_in_ms()}
        if payload.get(ConnectorStateKeys.TOGGLE_SEQ) is None or app_doc.get(ConnectorStateKeys.TOGGLE_SEQ) is None:
            await self.graph_provider.update_node(connector_id, apps, disabled)
            return True
        for _ in range(_DISABLE_WRITE_ATTEMPTS):
            if _superseded_by_a_newer_toggle(payload, app_doc):
                # A quick off-then-on can reach here after the on was written: disabling now
                # would turn the connector off again and skip the sync the on started.
                self.logger.info(
                    f"Skipping app disabled event for connector {connector_id}: a newer toggle "
                    f"(#{app_doc.get(ConnectorStateKeys.TOGGLE_SEQ)}) turned it back on after this one "
                    f"(#{payload.get(ConnectorStateKeys.TOGGLE_SEQ)})"
                )
                return False
            if await self.graph_provider.update_node_fields_if_match(
                connector_id, apps, disabled,
                {ConnectorStateKeys.TOGGLE_SEQ: app_doc[ConnectorStateKeys.TOGGLE_SEQ]},
            ):
                return True
            app_doc = await self.graph_provider.get_document(connector_id, apps)
            if not app_doc:
                self.logger.error(f"App not found: {connector_id}")
                return None
        raise RuntimeError(
            f"Connector {connector_id} was toggled {_DISABLE_WRITE_ATTEMPTS} times while its "
            "app disabled event was being handled"
        )

    async def _handle_app_disabled(self, payload: dict) -> bool:
        """Handle app disabled event"""
        try:
            org_id = payload["orgId"]
            apps = payload["apps"]
            connector_id = payload.get("connectorId", "")

            if not org_id or not apps:
                self.logger.error("Both orgId and apps are required to disable apps")
                return False

            # Stop sync for each app

            # Set apps as inactive
            for app_name in apps:
                app_doc = await self.graph_provider.get_document(
                    connector_id, CollectionNames.APPS.value
                )
                if not app_doc:
                    self.logger.error(f"App not found: {app_name}")
                    return False

            # Update apps in database. Only the two fields that change: rebuilding the
            # whole document from the stored one would write None for a field a legacy
            # app lacks, which the schema (rightly) rejects.
            disabled = await self._write_app_disabled(payload, app_doc)
            if disabled is None:
                return False
            if not disabled:
                return True
            await notify_principals_changed(org_id)  # before the (slow) cleanup below; see process_event
            await notify_connector_permissions_changed(connector_id, org_id)  # its epoch: repo-resolution caches drop it now, not at their TTL

            # Stop any running sync/reindex and wait for it to unwind, bounded:
            # the sweep and the cleanup below must not run while the sync is
            # still writing records (they would be left QUEUED with nothing to
            # pick them up), but this is the serial entity consumer, so an
            # unbounded wait would stall every event behind it.
            try:
                reindex_task_manager.request_stop_by_prefix(f"reindex:{connector_id}:")
                coordinator = get_coordinator()
                if coordinator is not None:
                    await coordinator.request_stop(connector_id)
                if await self._wait_for_sync_to_stop(connector_id):
                    self.logger.info(f"Stopped running sync/reindex for connector {connector_id}")
                else:
                    self.logger.warning(
                        f"Sync/reindex for connector {connector_id} still unwinding after "
                        f"{stop_wait_sec(self.logger)}s; disabling anyway"
                    )
            except Exception as cancel_err:
                error_class.log_failure(self.logger, "entity_event.step_failed", cancel_err, step="stop_sync")

            # A connector parked at the concurrency limit is owed a sync that must
            # no longer run: without this it shows QUEUED until re-enabled.
            try:
                app_doc = await self.graph_provider.get_document(
                    connector_id, CollectionNames.APPS.value
                )
                if app_doc and app_doc.get("status") == AppStatus.QUEUED.value:
                    await self.graph_provider.update_node(
                        connector_id,
                        CollectionNames.APPS.value,
                        {
                            "status": AppStatus.IDLE.value,
                            ConnectorStateKeys.PENDING_RESYNC: False,
                            "updatedAtTimestamp": get_epoch_timestamp_in_ms(),
                        },
                    )
            except Exception as queue_err:
                error_class.log_failure(self.logger, "entity_event.step_failed", queue_err, step="clear_queued_sync")

            # Drain the backlog. Records already QUEUED have no event guard to
            # catch them and no processingStartedAt, so stale recovery — which
            # only scans IN_PROGRESS — can never reach them: they would sit in
            # QUEUED for ever. Run this *after* cancelling the sync so nothing
            # re-queues behind the sweep. IN_PROGRESS is excluded deliberately;
            # those are mid-pipeline and are handled by stale recovery.
            # Only QUEUED, and stamped CONNECTOR_OFF like every other turn-off
            # path: that reason is what lets turning the connector on queue
            # them again, so it must not land on records the connector's
            # filters keep out of auto-indexing, or on FAILED/EMPTY outcomes.
            # Not on trashed ones either: the resume skips the trash, so one
            # restored afterwards would stay parked with the connector on.
            try:
                await self.graph_provider.reset_indexing_status_for_connector(
                    connector_id,
                    ProgressStatus.AUTO_INDEX_OFF.value,
                    only_statuses=[ProgressStatus.QUEUED.value],
                    reason=CONNECTOR_OFF,
                    visibility=RecordVisibility.LIVE,
                )
                self.logger.info(
                    f"Moved queued records for connector {connector_id} to manual indexing"
                )
            except Exception as sweep_err:
                error_class.log_failure(self.logger, "entity_event.step_failed", sweep_err, step="park_queued_records")

            # Imported here: the event service loads every connector, which only the connector service needs.
            from app.connectors.services.event_service import evict_cached_connector

            await evict_cached_connector(self.app_container, connector_id, self.logger)

            self.logger.info(f"Successfully disabled apps for org: {org_id}")
            return True

        except SchemaValidationError:
            raise  # permanent: _dispatch logs it once and the event is not redelivered
        except Exception as e:
            error_class.log_failure(self.logger, "entity_event.failed", e, level=logging.WARNING)  # message.end is the ERROR if dead-lettered
            raise

    async def _open_custom_sources(self, org_id: str, user_id: str) -> None:
        """Give the new account what custom sources list for its address, unless it is on hold. The janitor's pass does
        what fails here."""
        from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
        from app.connectors.sources.custom_source.doors import doors_for, has_source

        try:
            store = GraphDataStore(self.logger, self.graph_provider)
            if await has_source(store, org_id):
                await doors_for(store, self.app_container.config_service()).settle(org_id, [user_id])
        except Exception as e:
            error_class.log_failure(self.logger, "entity_event.step_failed", e, level=logging.WARNING, step="open_custom_sources")

    async def _adopt_existing_person(self, email: str, user_key: str, org_id: str) -> None:
        """Move a pre-existing Person's collaborator edges onto the new user.

        Someone shared files with this address before its owner had an account; those
        grants live on a Person node and must follow them in, or they sign up and see
        nothing. A Person that is also a Salesforce contact splits instead of merging -
        see docs/external-user-support-plan.md, D4.
        """
        try:
            mode = await self._migrate_person(email, user_key, org_id)
            if mode:
                self.logger.info("Adopted existing person for user %s (%s)", user_key, mode)
        except Exception as e:
            self.logger.error("Failed to adopt existing person for user %s: %s", user_key, error_text(e), exc_info=True)

    @retry_on_deadlock()
    async def _migrate_person(self, email: str, user_key: str, org_id: str) -> str | None:
        # A write of one of the person's grants can be going on; ArangoDB then refuses the join, and nothing else sends it again.
        return await self.graph_provider.migrate_person_to_user(email, user_key, org_id)

    async def _start_requeue_of_parked_records(self, connector_id: str) -> None:
        """Queue again, in the background, what was parked while the connector was off.

        A background task because a long backlog would hold this serial
        consumer. The ``reindex:<id>:`` key puts it under the stop that
        turning the connector off already issues for that prefix.
        """
        try:
            await reindex_task_manager.start_if_idle(
                f"reindex:{connector_id}:parked-while-off",
                self._requeue_records_parked_while_off(connector_id),
            )
        except Exception as e:
            # Never fail the enable over it; the next one tries again.
            error_class.log_failure(self.logger, "entity_event.step_failed", e, step="requeue_parked_records")

    async def _requeue_records_parked_while_off(self, connector_id: str) -> int:
        """Re-publish the connector's records parked as AUTO_INDEX_OFF / CONNECTOR_OFF.

        Every turn-off path parks queued and in-flight records that way, and
        their message tells the user turning the connector on will index them.
        A sync does not: an unchanged record is not sent again. Returns how
        many were re-published.

        Published first, then moved to QUEUED only while still parked, as
        ``_mark_queued_after_publish`` does: the indexing service may already
        have taken the record on, and that must not be overwritten.

        Pages with a key cursor, not an offset: the result set changes under
        the walk (the sync started beside this deletes records, trash purge
        removes them, a write may not take), and an offset would then skip a
        record or send one twice. The cursor visits each record at most once.
        """
        connector = await self.graph_provider.get_document(
            connector_id, CollectionNames.APPS.value, raise_on_error=True
        )
        if not connector or not connector.get("isActive", False):
            # A stale enable, or turned off again since: it would only be parked again.
            return 0
        if connector.get(ConnectorStateKeys.PENDING_FULL_SYNC) and connector.get(
            ConnectorStateKeys.INDEXING_FILTERS_CHANGED_AT
        ):
            # The indexing filters changed while it was off: the full sync owed decides per record whether to index.
            self.logger.info("Connector %s: parked records left to the full sync owed by an indexing filter change", connector_id)
            return 0
        try:
            manual = await manual_indexing_on(self.app_container.config_service(), connector_id)
        except Exception as e:
            # Unknown is not "auto": indexing what nobody asked for has a cost. The stranded-record sweep asks again
            # later; with the sweep off nothing would, so the records are re-queued as before.
            error_class.log_failure(self.logger, "entity_event.step_failed", e, step="read_manual_indexing")
            if messaging_env.stranded_record_republish_after_seconds > 0:
                return 0
            manual, unread = False, True
        else:
            unread = False
        if manual:
            released = await self._release_records_parked_while_off(connector_id)
            self.logger.info(
                "Connector %s has manual indexing on: %d parked record(s) left unindexed", connector_id, released
            )
            return 0

        producer = self.app_container.messaging_producer
        requeued = 0
        async for candidates in self._parked_record_pages(connector_id):
            now = get_epoch_timestamp_in_ms()
            messages = []
            for key, record in candidates:
                event_type, payload = record_event(
                    record, record_key=key, connector_id=connector_id
                )
                if unread:
                    # Sent as automatic because the mode could not be read: the handler indexes it rather than
                    # holding it for a manual index it reads later, which would leave it QUEUED with no event.
                    payload["indexingModeUnread"] = True
                messages.append(
                    (key, {"eventType": event_type, "timestamp": now, "payload": payload})
                )
            acked = (
                await producer.send_messages("record-events", messages)
                if messages
                else []
            )
            sent = [pair for pair, ok in zip(candidates, acked) if ok]
            if sent:
                await self.graph_provider.update_nodes_fields_if_match(
                    CollectionNames.RECORDS.value,
                    [
                        (key, self._requeued_fields(record, now), dict(_PARKED_WHILE_OFF))
                        for key, record in sent
                    ],
                )
            requeued += len(sent)

        if requeued:
            self.logger.info(
                f"Re-queued {requeued} record(s) parked while connector {connector_id} was off"
            )
        return requeued

    async def _release_records_parked_while_off(self, connector_id: str) -> int:
        """Clear the parked reason, so the records wait for a manual index like any other."""
        released = 0
        async for candidates in self._parked_record_pages(connector_id):
            await self.graph_provider.update_nodes_fields_if_match(
                CollectionNames.RECORDS.value,
                [(key, {"reason": None}, dict(_PARKED_WHILE_OFF)) for key, _ in candidates],
            )
            released += len(candidates)
        return released

    async def _parked_record_pages(self, connector_id: str) -> AsyncIterator[list[tuple[str, dict]]]:
        """Yield, page by page, the live connector records parked while the connector was off."""
        filters = {"connectorId": connector_id, **_PARKED_WHILE_OFF}
        # "" rather than None, so the first page has the key predicate too:
        # Neo4j uses the (connectorId, indexingStatus, reason, id) index only
        # when every property in it has one.
        after_key = ""
        waited = 0
        while True:
            try:
                page = await self.graph_provider.get_documents_paginated(
                    CollectionNames.RECORDS.value,
                    limit=_REQUEUE_PAGE_SIZE,
                    filters=filters,
                    sort_field="_key",
                    raise_on_error=True,
                    after_key=after_key,
                )
            except GraphIndexNotReady:
                # A start does not wait for its indexes, and nothing walks these records again while the connector stays on:
                # the same page is read once the index is online. Turning the connector off cancels this task.
                if waited >= _PARKED_INDEX_WAIT_S:
                    raise
                await asyncio.sleep(_PARKED_INDEX_POLL_S)
                waited += _PARKED_INDEX_POLL_S
                continue
            if not page:
                return
            # Advanced before any work, so nothing on this page is read again.
            after_key = page[-1].get("_key") or page[-1].get("id")
            if not after_key:
                self.logger.error(
                    f"Last parked record of connector {connector_id} has no key; "
                    "stopping the re-queue rather than reading the page again"
                )
                return
            yield [
                (key, record)
                for record in page
                if (key := record.get("_key") or record.get("id"))
                and record.get("origin") == OriginTypes.CONNECTOR.value
                and is_live_record(record)
            ]
            if len(page) < _REQUEUE_PAGE_SIZE:
                return

    @staticmethod
    def _requeued_fields(record: dict, now: int) -> dict:
        fields: dict = {
            "indexingStatus": ProgressStatus.QUEUED.value,
            "queuedAtTimestamp": now,
            "processingStartedAt": None,
            "reason": None,
            # a record parked while its connector was off has no open run: this starts one
            **run_reference(record, WriteKind.QUEUE, now),
        }
        # Stale recovery parks these too when it parks an in-flight record.
        for status_field in ("parsingStatus", "extractionStatus"):
            if record.get(status_field) == ProgressStatus.AUTO_INDEX_OFF.value:
                fields[status_field] = ProgressStatus.NOT_STARTED.value
        return fields

    async def _wait_for_sync_to_stop(self, connector_id: str) -> bool:
        """Whether the connector's sync and reindex tasks ended within the wait."""
        coordinator = get_coordinator()
        prefix = f"reindex:{connector_id}:"
        deadline = time.monotonic() + stop_wait_sec(self.logger)
        while True:
            busy = (
                coordinator is not None and await coordinator.is_running(connector_id)
            ) or any(k.startswith(prefix) for k in reindex_task_manager.active_keys())
            if not busy:
                return True
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(0.25)

    def _kb_name_from_user_added_payload(self, payload: dict) -> str:
        """Compute KB display name from userAdded event: fullName's Private or email's Private."""
        full_name = (payload.get("fullName") or "").strip()
        if full_name:
            return f"{full_name}'s Private"
        email = (payload.get("email") or "").strip()
        if email:
            return f"{email}'s Private"
        return "Private"

    async def _create_all_team_for_org(self, org_id: str, created_by_user_id: str | None = None) -> None:
        """
        Create the "All" team when an org is created. Called from _handle_org_created.
        created_by_user_id is the external userId (e.g. MongoDB id); graph user key is set when first user is added.
        """
        try:
            current_timestamp = get_epoch_timestamp_in_ms()
            team_key = f"all_{org_id}"
            created_by = created_by_user_id if created_by_user_id else "system"
            team_node = {
                "id": team_key,
                "name": "All",
                "description": "All organization members",
                "createdBy": created_by,
                "orgId": org_id,
                "createdAtTimestamp": current_timestamp,
                "updatedAtTimestamp": current_timestamp,
            }
            await self.graph_provider.batch_upsert_nodes(
                [team_node], CollectionNames.TEAMS.value
            )
            self.logger.info(f"Created 'All' team for org {org_id}")
        except Exception as e:
            error_class.log_failure(self.logger, "entity_event.step_failed", e, step="create_all_team")

    async def _get_or_create_all_team_and_add_user(self, org_id: str, user_key: str) -> None:
        """
        Add the specific user to the org's "All" team.
        Ensures team exists and creates PERMISSION edge for this user only.
        """
        try:
            await self.graph_provider.add_user_to_all_team(org_id, user_key)
            self.logger.info(f"Added user {user_key} to 'All' team for org {org_id}")
        except Exception as e:
            self.logger.error(
                f"Failed to add user {user_key} to 'All' team for org {org_id}: {error_text(e)}",
                exc_info=True
            )

    @staticmethod
    async def _ensure_kb_edges(tx_store: "TransactionStore", user_key: str, org_id: str, kb_key: str) -> None:
        """The three edges that make a default knowledge base reachable, written create-only.

        No read decides this: both providers answer None to a failed edge read as
        well as to a missing edge, and a replacing write after that would reset a
        live edge's sync state or role. An edge that is there is left as it is.
        """
        timestamp = get_epoch_timestamp_in_ms()
        await tx_store.create_edges_if_absent([{
            "from_id": user_key,
            "from_collection": CollectionNames.USERS.value,
            "to_id": kb_key,
            "to_collection": CollectionNames.APPS.value,
            "externalPermissionId": "",
            "type": "USER",
            "role": "OWNER",
            "createdAtTimestamp": timestamp,
            "updatedAtTimestamp": timestamp,
            "lastUpdatedTimestampAtSource": timestamp,
        }], CollectionNames.PERMISSION.value)
        await tx_store.create_edges_if_absent([{
            "from_id": org_id,
            "from_collection": CollectionNames.ORGS.value,
            "to_id": kb_key,
            "to_collection": CollectionNames.APPS.value,
            "createdAtTimestamp": timestamp,
        }], CollectionNames.ORG_APP_RELATION.value)
        await tx_store.ensure_app_membership(user_key, CollectionNames.USERS.value, kb_key, is_external=False)

    async def _get_or_create_knowledge_base(
        self,
        user_key: str,
        userId: str,
        orgId: str,
        name: str = "Private"
    ) -> dict:
        """Get or create a default knowledge base app for a user.

        Raises when the graph write fails, so the user event is not acknowledged
        with the knowledge base missing or incomplete.
        """
        if not userId or not orgId:
            self.logger.error("Both User ID and Organization ID are required to get or create a knowledge base")
            return {}

        # The user names their default on their own node (defaultKnowledgeBaseId), and the name is set in the very
        # transaction that writes the knowledge base, on the condition that it still says what was read. So a
        # knowledge base they made themselves, possibly in the moment between their user and their default being
        # written, never stands in for it; of two writers of one user's default exactly one commits and the other
        # then finds it; a write that fails leaves no claim behind for a retry to trip on; and no key is ever written
        # twice: a named default that is gone is replaced under a fresh key, which cleanup queued for the deleted one,
        # keyed by its id, cannot reach.
        for _ in range(_DEFAULT_KB_CLAIM_ATTEMPTS):
            # The name before the knowledge bases: both commit together, so a name read first has its knowledge base
            # visible to the read after it. The other way round, a default committed between the two reads would
            # look named but missing, and be replaced.
            user_doc = await self.graph_provider.get_document(user_key, CollectionNames.USERS.value, raise_on_error=True)
            marker = (user_doc or {}).get("defaultKnowledgeBaseId")
            marker = marker if isinstance(marker, str) and marker else None
            # raise_on_error: the providers answer [] to a failed lookup too, and "no
            # knowledge base" here would mint a second App under a new id.
            all_kbs = await self.graph_provider.get_nodes_by_filters(
                collection=CollectionNames.APPS.value,
                filters={
                    "createdBy": userId,
                    "orgId": orgId,
                    "type": Connectors.KNOWLEDGE_BASE.value,
                },
                raise_on_error=True,
            )
            default = next((kb for kb in all_kbs if (kb.get("id") or kb.get("_key")) == marker), None) if marker else None
            live = default is not None and not default.get("isDeleted", False) and default.get("status") != APP_STATUS_DELETING

            if live:
                existing_kbs = [default]
            elif marker is None and user_key != _login_user_key(orgId, userId):
                # A user under an older key whose default predates the name: any knowledge base of theirs will do.
                existing_kbs = [kb for kb in all_kbs if not kb.get("isDeleted", False)]
            else:
                existing_kbs = []

            if existing_kbs:
                self.logger.info(f"Found existing KB app for user {userId} in organization {orgId}")
                # A create that failed partway on Neo4j before creates ran in a real
                # transaction (or with NEO4J_CREATE_TRANSACTIONS=false) left the App
                # without some of its edges; finish it rather than hand it out unusable
                # again. Create-only, so a complete one is untouched.
                # Every match, not the first: the lookup is unordered.
                for existing in existing_kbs:
                    existing_key = existing.get("id") or existing.get("_key")
                    if existing_key:
                        await self.graph_data_store.execute_idempotent_in_transaction(
                            self._ensure_kb_edges, user_key, orgId, existing_key, explicit=True
                        )
                return existing_kbs[0]

            current_timestamp = get_epoch_timestamp_in_ms()
            kb_key = str(uuid4())
            kb_data = {
                "id": kb_key,
                "createdBy": userId,
                "orgId": orgId,
                "name": name,
                "type": Connectors.KNOWLEDGE_BASE.value,
                "appGroup": AppGroups.LOCAL_STORAGE.value,
                "authType": "NONE",
                "scope": ConnectorScopes.PERSONAL.value,
                "isActive": True,
                "isAgentActive": True,
                "isConfigured": True,
                "isAuthenticated": True,
                "vectorMembershipBackfilled": True,
                "hideConnector": True,
                "createdAtTimestamp": current_timestamp,
                "updatedAtTimestamp": current_timestamp,
            }

            async def write_kb(tx_store: "TransactionStore", kb_key: str = kb_key, kb_data: dict = kb_data,
                               marker: str | None = marker) -> None:
                if not await tx_store.name_default_knowledge_base(user_key, kb_key, marker):
                    raise _DefaultKnowledgeBaseNamedMeanwhile
                ensure_written(
                    await tx_store.batch_upsert_nodes([kb_data], CollectionNames.APPS.value), "the default knowledge base",
                )
                await self._ensure_kb_edges(tx_store, user_key, orgId, kb_key)

            try:
                # explicit: a failure leaves no App without its edges, and no name without its App, on Neo4j either.
                # Every write is keyed by kb_key, so a re-run after a write conflict (the org node is shared by every
                # onboarding message) completes the same App rather than starting a second one.
                await self.graph_data_store.execute_idempotent_in_transaction(write_kb, explicit=True)
                break
            except _DefaultKnowledgeBaseNamedMeanwhile:
                continue  # another writer committed the user's default: read again and find it
        else:
            raise RuntimeError(f"could not name a default knowledge base for user {user_key}")

        # Register per-KB connector instance at runtime
        try:
            config_service = self.app_container.config_service()
            data_store_provider = await self.app_container.data_store()
            if not hasattr(self.app_container, 'connectors_map'):
                self.app_container.connectors_map = {}
            # Two writers of one user both reach here with the same kb_key: one instance is built.
            async with connector_init_lock(kb_key):
                if kb_key not in self.app_container.connectors_map:
                    # Imported here: the factory loads every connector, which only this path needs.
                    from app.connectors.core.factory.connector_factory import (
                        ConnectorFactory,
                    )

                    connector = await ConnectorFactory.create_and_start_sync(
                        name="kb",
                        logger=self.logger,
                        data_store_provider=data_store_provider,
                        config_service=config_service,
                        connector_id=kb_key,
                        scope=ConnectorScopes.PERSONAL.value,
                        created_by=userId,
                        org_id=orgId,
                        data_entities_processor_cls=get_data_entities_processor_cls(),
                        notification_service=self.app_container.connector_notification_service(),
                    )
                    if connector:
                        self.app_container.connectors_map[kb_key] = connector
                        self.logger.info(f"KB connector instance registered for kb_key={kb_key}")
        except Exception as reg_err:
            error_class.log_failure(
                self.logger, "entity_event.step_failed", reg_err, step="register_kb_connector", connector_id=kb_key
            )

        self.logger.info(f"Created new KB app for user {userId} in organization {orgId} (kb_key={kb_key})")
        return {
            "kb_id": kb_key,
            "name": name,
            "created_at": current_timestamp,
            "updated_at": current_timestamp,
            "success": True
        }
