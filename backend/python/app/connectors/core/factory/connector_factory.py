"""Generic Connector Factory for creating and managing connectors"""

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import AppStatus, CollectionNames
from app.connectors.core.base.connector.connector_service import (
    BaseConnector,
    dispose_connector,
    init_connector,
)

# from app.connectors.core.interfaces.data_store.data_store_provider import DataStoreProvider
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.connectors.core.constants import ConnectorStateKeys
from app.connectors.core.registry.connector import (
    AirtableConnector,
    CalendarConnector,
    DocsConnector,
    FormsConnector,
    MeetConnector,
    SlidesConnector,
)
from app.connectors.core.registry.connector_builder import SyncStrategy
from app.connectors.core.sync.resume_claim import StartOutcome
from app.connectors.core.sync.sync_coordinator import Admission, get_coordinator
from app.connectors.core.sync.sync_dispatcher import SyncSpec
from app.connectors.core.sync.sync_runner import record_failed_start, run_sync_task
from app.connectors.core.thread_pool import get_shared_connector_thread_pool
from app.utils import error_class
from app.utils.logging_fields import log_fields
from app.connectors.sources.local_repo.connector import LocalRepoConnector
from app.connectors.sources.atlassian.confluence_cloud.connector import (
    ConfluenceConnector,
)
from app.connectors.sources.atlassian.confluence_datacenter.connector import (
    ConfluenceDataCenterConnector,
)
from app.connectors.sources.atlassian.confluence_datacenter_personal.connector import (
    ConfluenceDataCenterPersonalConnector,
)
from app.connectors.sources.atlassian.jira_cloud.connector import JiraConnector
from app.connectors.sources.atlassian.jira_cloud_personal.connector import (
    JiraCloudPersonalConnector,
)
from app.connectors.sources.atlassian.jira_data_center.connector import (
    JiraDataCenterConnector,
)
from app.connectors.sources.atlassian.jira_data_center_personal.connector import (
    JiraDataCenterPersonalConnector,
)
from app.connectors.sources.azure_blob.connector import AzureBlobConnector
from app.connectors.sources.azure_files.connector import AzureFilesConnector
from app.connectors.sources.bookstack.connector import BookStackConnector
from app.connectors.sources.box.connector import BoxConnector
from app.connectors.sources.box_personal.connector import BoxPersonalConnector
from app.connectors.sources.cloudflare_r2.connector import CloudflareR2Connector
from app.connectors.sources.demo.connector import DemoConnector
from app.connectors.sources.dropbox.connector import DropboxConnector
from app.connectors.sources.dropbox_individual.connector import (
    DropboxIndividualConnector,
)
from app.connectors.sources.drupal_wiki.connector import DrupalWikiConnector
from app.connectors.sources.github.connector import GithubConnector
from app.connectors.sources.github_teams.connector import GitHubTeamsConnector
from app.connectors.sources.gitlab.connector import GitLabConnector
from app.connectors.sources.gitlab_personal.connector import GitLabPersonalConnector
from app.connectors.sources.google.drive.individual.connector import (
    GoogleDriveIndividualConnector,
)
from app.connectors.sources.google.drive.team.connector import GoogleDriveTeamConnector
from app.connectors.sources.google.gmail.individual.connector import (
    GoogleGmailIndividualConnector,
)
from app.connectors.sources.google.gmail.team.connector import GoogleGmailTeamConnector
from app.connectors.sources.google_cloud_storage.connector import GCSConnector
from app.connectors.sources.linear.connector import LinearConnector
from app.connectors.sources.local_fs.connector import LocalFsConnector
from app.connectors.sources.localKB.connector import KnowledgeBaseConnector
from app.connectors.sources.mariadb.connector import MariaDBConnector
from app.connectors.sources.microsoft.onedrive.connector import OneDriveConnector
from app.connectors.sources.microsoft.outlook.connector import OutlookConnector
from app.connectors.sources.microsoft.outlook_individual.connector import (
    OutlookIndividualConnector,
)
from app.connectors.sources.microsoft.sharepoint_online.connector import (
    SharePointConnector,
)
from app.connectors.sources.minio.connector import MinIOConnector
from app.connectors.sources.nextcloud.connector import NextcloudConnector
from app.connectors.sources.notion.connector import NotionConnector
from app.connectors.sources.notion_personal.connector import NotionPersonalConnector
from app.connectors.sources.postgres.connector import PostgreSQLConnector
from app.connectors.sources.rss.connector import RSSConnector
from app.connectors.sources.s3.connector import S3Connector
from app.connectors.sources.salesforce.connector import SalesforceConnector
from app.connectors.sources.servicenow.servicenow.connector import ServiceNowConnector
from app.connectors.sources.slack.individual.connector import SlackIndividualConnector
from app.connectors.sources.slack.team.connector import SlackConnector
from app.connectors.sources.smb.connector import SmbConnector
from app.connectors.sources.snowflake.connector import SnowflakeConnector
from app.connectors.sources.web.connector import WebConnector
from app.connectors.sources.zammad.connector import ZammadConnector
from app.connectors.sources.zendesk.connector import ZendeskConnector
from app.connectors.sources.zoom.connector import ZoomConnector
from app.utils.encryption.encryption_service import SecretUnavailable
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from app.connectors.core.base.data_processor.data_source_entities_processor import (
        DataSourceEntitiesProcessor,
    )


class ConnectorFactory:
    """Generic factory for creating and managing connectors"""

    # Processors shared per (processor class, org) for connectors with
    # shares_org_processor; keyed by class so edition subclasses never mix.
    _shared_org_processors: dict[tuple[type, str], "DataSourceEntitiesProcessor"] = {}
    _shared_org_processor_locks: dict[tuple[type, str], asyncio.Lock] = {}

    # Registry of available connectors
    _connector_registry: dict[str, type[BaseConnector]] = {
        "onedrive": OneDriveConnector,
        "sharepointonline": SharePointConnector,
        "outlook": OutlookConnector,
        "outlookpersonal": OutlookIndividualConnector,
        "confluence": ConfluenceConnector,
        "confluencedatacenter": ConfluenceDataCenterConnector,
        "confluencedatacenterpersonal": ConfluenceDataCenterPersonalConnector,
        "jira": JiraConnector,
        "jiracloudpersonal": JiraCloudPersonalConnector,
        "jiradatacenter": JiraDataCenterConnector,
        "jiradatacenterpersonal": JiraDataCenterPersonalConnector,
        "box": BoxConnector,
        "boxpersonal": BoxPersonalConnector,
        "drive": GoogleDriveIndividualConnector,
        "driveworkspace": GoogleDriveTeamConnector,
        "gmail": GoogleGmailIndividualConnector,
        "gmailworkspace": GoogleGmailTeamConnector,
        "dropbox": DropboxConnector,
        "dropboxpersonal": DropboxIndividualConnector,
        "nextcloud": NextcloudConnector,
        "servicenow": ServiceNowConnector,
        "web": WebConnector,
        "rss": RSSConnector,
        "localfs": LocalFsConnector,
        "demo": DemoConnector,
        "bookstack": BookStackConnector,
        "drupalwiki": DrupalWikiConnector,
        "localrepository": LocalRepoConnector,
        "github": GithubConnector,
        "s3": S3Connector,
        "minio": MinIOConnector,
        "cloudflarer2": CloudflareR2Connector,
        "gcs": GCSConnector,
        "kb": KnowledgeBaseConnector,
        "azureblob": AzureBlobConnector,
        "azurefiles": AzureFilesConnector,
        "postgresql": PostgreSQLConnector,
        "linear": LinearConnector,
        "notion": NotionConnector,
        "notionpersonal": NotionPersonalConnector,
        "zammad": ZammadConnector,
        "zendesk": ZendeskConnector,
        "zoom": ZoomConnector,
        "salesforce": SalesforceConnector,
        "gitlab": GitLabConnector,
        "gitlabpersonal": GitLabPersonalConnector,
        "githubteams": GitHubTeamsConnector,
        "mariadb": MariaDBConnector,
        "snowflake": SnowflakeConnector,
        "slackworkspace": SlackConnector,
        "slack": SlackIndividualConnector,
        "smb": SmbConnector,
        # CIFS stays out of the registry until SMB1 is tested against a real server.
    }

    # Beta connector definitions - single source of truth
    # Maps registry key to connector class
    _beta_connector_definitions: dict[str, type[BaseConnector]] = {
        'calendar': CalendarConnector,
        'meet': MeetConnector,
        'forms': FormsConnector,
        'slides': SlidesConnector,
        'docs': DocsConnector,
        'airtable': AirtableConnector,
    }

    @classmethod
    def register_connector(
        cls, name: str, connector_class: type[BaseConnector]
    ) -> None:
        """Register a new connector type"""
        cls._connector_registry[name.lower()] = connector_class


    @classmethod
    def unregister_connectors(cls, names: list[str]) -> None:
        """Remove multiple connectors from the registry."""
        for name in names:
            cls._connector_registry.pop(name.lower(), None)

    @classmethod
    def initialize_beta_connector_registry(cls) -> None:
        """Initialize connectors based on feature flags"""
        for name, connector in cls._beta_connector_definitions.items():
            cls.register_connector(name.lower(), connector)

    @classmethod
    def list_beta_connectors(cls) -> dict[str, type[BaseConnector]]:
        """
        Get the dictionary of beta connectors.

        This dynamically extracts app names from connector metadata,
        making it the single source of truth for beta connector identification.

        Returns:
            Dictionary of beta connectors
        """
        return cls._beta_connector_definitions.copy()

    @classmethod
    def get_connector_class(cls, name: str) -> type[BaseConnector] | None:
        """Get connector class by name"""
        return cls._connector_registry.get(name.lower())

    @classmethod
    def list_connectors(cls) -> dict[str, type[BaseConnector]]:
        """List all registered connectors"""
        return cls._connector_registry.copy()

    @classmethod
    async def _shared_org_processor(
        cls,
        processor_cls: type,
        org_id: str,
        logger: logging.Logger,
        data_store_provider: GraphDataStore,
        config_service: ConfigurationService,
    ) -> "DataSourceEntitiesProcessor":
        """The org's processor for this class, built and initialized on first use.

        Only cached once initialize() succeeds, so a failed start (e.g. broker
        down) is retried by the next caller rather than handed out half-built.
        """
        key = (processor_cls, org_id)
        processor = cls._shared_org_processors.get(key)
        if processor is not None:
            return processor
        # Per-key lock: concurrent first calls for one org build one processor,
        # while other orgs' first calls are not serialized behind it.
        lock = cls._shared_org_processor_locks.setdefault(key, asyncio.Lock())
        async with lock:
            processor = cls._shared_org_processors.get(key)
            if processor is None:
                processor = processor_cls(logger, data_store_provider, config_service)
                processor.org_id = org_id
                await processor.initialize()
                cls._shared_org_processors[key] = processor
        return processor

    @classmethod
    async def create_connector(
        cls,
        name: str,
        logger: logging.Logger,
        data_store_provider: GraphDataStore,
        config_service: ConfigurationService,
        connector_id: str,
        scope: str,
        created_by: str,
        org_id: str | None = None,
        data_entities_processor_cls: type | None = None,
        **kwargs,
    ) -> BaseConnector | None:
        """Create a connector instance.

        The processor is created and initialized here using
        ``data_entities_processor_cls``.
        The ready instance is forwarded to the connector so individual connectors

        ``org_id`` is applied to the processor after creation so every
        record/edge uses the connector's actual org.
        """
        connector_class = cls.get_connector_class(name)
        if not connector_class:
            logger.error(f"Unknown connector type: {name} {connector_id}")
            return None

        owned_processor = None
        shared_processor = None
        try:
            notification_service = kwargs.pop("notification_service", None)
            connector_instance_name = kwargs.pop("connector_instance_name", None)
            last_synced_by = kwargs.pop("last_synced_by", None)
            from app.connectors.core.base.data_processor.data_source_entities_processor import (
                DataSourceEntitiesProcessor,
            )
            processor_cls = data_entities_processor_cls or DataSourceEntitiesProcessor
            # A connector that needs its own processor subclass declares it here
            # rather than building a second processor in create_connector().
            connector_processor_cls = getattr(connector_class, "processor_cls", None)
            if isinstance(connector_processor_cls, type):
                processor_cls = connector_processor_cls
            # `is True`: a MagicMock connector class would otherwise opt in. A store
            # scoped to another org (or to none, "") must never back a shared
            # processor; OSS stores carry no org and are single-tenant.
            store_org_id = getattr(data_store_provider, "org_id", None)
            if (
                org_id
                and getattr(connector_class, "shares_org_processor", False) is True
                and store_org_id in (None, org_id)
            ):
                data_entities_processor = await cls._shared_org_processor(
                    processor_cls, org_id, logger, data_store_provider, config_service
                )
                shared_processor = data_entities_processor
            else:
                data_entities_processor = processor_cls(logger, data_store_provider, config_service)
                if org_id:
                    data_entities_processor.org_id = org_id
                # Before initialize(): it opens the producer and can still raise after.
                owned_processor = data_entities_processor
                await data_entities_processor.initialize()

            thread_pool = kwargs.pop("thread_pool", None)

            connector = await connector_class.create_connector(
                logger=logger,
                data_store_provider=data_store_provider,
                config_service=config_service,
                connector_id=connector_id,
                scope=scope,
                created_by=created_by,
                data_entities_processor=data_entities_processor,
                org_id=org_id,
                **kwargs,
            )
            if connector is not None:
                connector_processor = getattr(connector, "data_entities_processor", None)
                if owned_processor is not None and connector_processor is not owned_processor:
                    # The connector built its own processor; ours is unused.
                    await cls._close_processor(owned_processor, logger)
                connector._owns_entities_processor = (
                    connector_processor is not None and connector_processor is not shared_processor
                )
                owned_processor = None
                if notification_service is not None:
                    connector._notification_service = notification_service
                # Must be set here rather than passed to create_connector: no
                # concrete connector accepts **kwargs, so an extra kwarg would
                # TypeError and be swallowed into a None return below.
                connector._shared_thread_pool = (
                    thread_pool or get_shared_connector_thread_pool()
                )
                if connector_instance_name:
                    connector.connector_instance_name = connector_instance_name
                if last_synced_by:
                    connector.last_synced_by = last_synced_by
            if connector is None and owned_processor is not None:
                await cls._close_processor(owned_processor, logger)
                return None
            logger.info(f"Created {name} {connector_id} connector successfully")
            return connector
        except Exception as e:
            logger.error(
                f"Failed to create {name} {connector_id} connector: {str(e)}",
                exc_info=True,
            )
            if owned_processor is not None:
                await cls._close_processor(owned_processor, logger)
            return None

    @staticmethod
    async def _close_processor(processor: object, logger: logging.Logger) -> None:
        """Close a processor nothing will use, so its producer's connection is not leaked."""
        try:
            await processor.cleanup()
        except Exception as e:
            logger.warning(f"Failed to close an unused entities processor: {e}")

    @classmethod
    async def initialize_connector(
        cls,
        name: str,
        logger: logging.Logger,
        data_store_provider: GraphDataStore,
        config_service: ConfigurationService,
        connector_id: str,
        scope: str,
        created_by: str,
        *,
        sync_trigger: str | None = None,
        **kwargs,
    ) -> BaseConnector | None:
        """Create and initialize a connector: None when init() returns False; what init() raised, re-raised.

        ``sync_trigger`` is set when the connector is being built to run a sync;
        an init failure is then recorded as that sync failing, with its reason.
        """
        connector = await cls.create_connector(
            name=name,
            logger=logger,
            data_store_provider=data_store_provider,
            config_service=config_service,
            connector_id=connector_id,
            scope=scope,
            created_by=created_by,
            **kwargs,
        )

        if connector:
            try:
                success = await init_connector(connector)
                if not success:
                    # The connector logged why; a refused setup is the customer's to fix.
                    logger.warning(
                        f"Failed to initialize {name} {connector_id} connector"
                    )
                    await connector.on_background_init_failed(None)
                    if sync_trigger is not None:
                        await record_failed_start(
                            data_store_provider.graph_provider, logger, connector_id, None, trigger=sync_trigger
                        )
                    await cls._dispose_failed(connector, name, connector_id, logger)
                    return None
                logger.info(f"Initialized {name} {connector_id} connector successfully")
                return connector
            except Exception as e:
                await connector.on_background_init_failed(e)
                if sync_trigger is not None:
                    await record_failed_start(
                        data_store_provider.graph_provider, logger, connector_id, e, trigger=sync_trigger
                    )
                await cls._dispose_failed(connector, name, connector_id, logger)
                raise

        return None

    @staticmethod
    async def _dispose_failed(
        connector: BaseConnector, name: str, connector_id: str, logger: logging.Logger
    ) -> None:
        """Release a connector whose init() failed; the caller drops it. Every retry
        of a failed auto-init builds a new one, so leaking here adds up fast."""
        try:
            await dispose_connector(connector)
        except Exception as e:
            logger.warning(f"Failed to clean up {name} {connector_id} after a failed init: {e}")

    @staticmethod
    async def is_manual_sync_strategy(
        config_service: ConfigurationService, connector_id: str
    ) -> bool:
        """Whether this connector opted out of automatic syncing.

        MANUAL means "do not sync on a schedule or at startup" — it does not
        mean "never sync", so the user's resync button must still work. That is
        why this gates the boot-resume publisher and not the event handler.
        """
        try:
            config = await config_service.get_config(
                f"/services/connectors/{connector_id}/config"
            )
        except SecretUnavailable:
            raise
        except Exception:
            return False
        return (config or {}).get("sync", {}).get(
            "selectedStrategy"
        ) == SyncStrategy.MANUAL.value

    @classmethod
    async def is_webhook_sync_strategy(cls, config_service: ConfigurationService, connector_id: str) -> bool:
        """Whether the connector has no schedule of its own: events and the boot resume are all that run it.

        True when the config cannot be read, so the claim never skips a connector it cannot classify."""
        try:
            # raise_on_error: a failed read answers None otherwise, which would read as "no strategy", not as unknown.
            config = await config_service.get_config(f"/services/connectors/{connector_id}/config", raise_on_error=True)
            return (config or {}).get("sync", {}).get("selectedStrategy") == SyncStrategy.WEBHOOK.value
        except Exception:
            return True  # an unreadable config may be a webhook connector: fail towards a resume, never a skip

    @classmethod
    async def create_and_start_sync(cls, *args, return_outcome: bool = False, **kwargs):  # noqa: ANN002, ANN003, ANN206
        """``start_sync_with_outcome``: the connector, or with ``return_outcome`` the connector and what became of its start.

        The one entry point for starting a connector's sync at boot and from the entity handler. A wrapper that
        gates start-up syncs sits on this method, so the boot resume goes through it as well.
        """
        connector, outcome = await cls.start_sync_with_outcome(*args, keep_connector_on_error=return_outcome, **kwargs)
        return (connector, outcome) if return_outcome else connector

    @classmethod
    async def start_sync_with_outcome(
        cls,
        name: str,
        logger: logging.Logger,
        data_store_provider: GraphDataStore,
        config_service: ConfigurationService,
        connector_id: str,
        scope: str,
        created_by: str,
        *,
        start_sync: bool = True,
        before_start: Callable[[], Awaitable[bool]] | None = None,
        keep_connector_on_error: bool = False,
        **kwargs,
    ) -> tuple[BaseConnector | None, StartOutcome]:
        """Create, initialize, and optionally start a sync for a connector.

        ``start_sync=False`` builds and initialises the connector but does not
        run anything. Used when sync execution lives in another process: the
        caller keeps a warm connector for the API's own routes and publishes a
        resync event instead of starting one here.

        Returns the connector and what became of its start, so a caller that records "this connector
        was resumed" (the boot resume claim) does so only when a run began. ``before_start`` is asked
        right before the lease is taken: False means the caller no longer owns this resume (its claim
        was taken over while it initialised) and nothing starts. The run clears the resync flag as it starts.

        A start that raises after the connector was built returns ``FAILED``, with the connector when
        ``keep_connector_on_error`` (a caller that queues the failed start needs the built connector, as for a refused
        spawn) and with ``None`` otherwise.
        """
        # The boot path's lines, and the run it starts, name the instance; `name` is the stored type.
        with log_fields(connector_id=connector_id, connector_type=name):
            config = await config_service.get_config(
                f"/services/connectors/{connector_id}/config"
            )
            sync_strategy = (config or {}).get("sync", {}).get("selectedStrategy")
            will_sync = start_sync and sync_strategy != SyncStrategy.MANUAL.value

            connector = await cls.initialize_connector(
                name=name,
                logger=logger,
                data_store_provider=data_store_provider,
                config_service=config_service,
                connector_id=connector_id,
                scope=scope,
                created_by=created_by,
                sync_trigger="startup" if will_sync else None,
                **kwargs,
            )
            if connector and not start_sync:
                return connector, StartOutcome.NOT_REQUESTED

            if connector:
                # Bound before the try so the handler below cannot raise
                # UnboundLocalError over the real failure.
                coordinator = None
                lease = None
                try:
                    if sync_strategy == SyncStrategy.MANUAL.value:
                        logger.info(
                            f"Skipping sync for {name} {connector_id} connector because selected strategy is MANUAL"
                        )
                    else:
                        # run_sync_task writes SYNCING/IDLE around run_sync, so a
                        # startup-resumed sync is visible in the stored status
                        # rather than looking IDLE while it runs.
                        #
                        # Every sync task holds a lease, this path included —
                        # otherwise a boot-time resume would race a resync event
                        # already in flight on another process.
                        coordinator = get_coordinator()
                        if coordinator is None:
                            logger.warning(
                                f"No sync coordinator configured; not starting "
                                f"{name} {connector_id}"
                            )
                            return connector, StartOutcome.FAILED

                        if before_start is not None and not await before_start():
                            logger.warning(
                                "Not starting %s %s: its boot resume was taken over by another process",
                                name, connector_id,
                            )
                            return connector, StartOutcome.COVERED

                        try:
                            admission, lease = await coordinator.begin(connector_id)
                        except Exception as e:
                            # The connector is built: the caller keeps it and queues the failed start, as for a refused spawn.
                            error_class.log_failure(logger, "sync_run.start_failed", e)
                            return (connector if keep_connector_on_error else None), StartOutcome.FAILED
                        if admission is not Admission.GRANTED or lease is None:
                            # AT_CAPACITY matters here as much as the rest: boot
                            # resumes every enabled connector at once, and this path
                            # used to bypass the limit entirely, so the ceiling only
                            # ever applied to the event traffic that came afterwards.
                            logger.info(
                                "Not starting %s %s at boot: %s",
                                name, connector_id, admission.value,
                            )
                            queued = False
                            if admission is Admission.AT_CAPACITY:
                                # Leave it QUEUED and flagged, or nothing can ever
                                # find it again: the drain selects on status, the
                                # sweep on pendingResync, and the status sweep on SYNCING.
                                # Logging and returning would strand it until someone
                                # pressed resync.
                                try:
                                    written = await data_store_provider.graph_provider.update_node(
                                        connector_id,
                                        CollectionNames.APPS.value,
                                        {
                                            "status": AppStatus.QUEUED.value,
                                            ConnectorStateKeys.PENDING_RESYNC: True,
                                            "updatedAtTimestamp": get_epoch_timestamp_in_ms(),
                                        },
                                    )
                                    queued = written is not False
                                except Exception as mark_err:
                                    logger.error(
                                        "Could not queue %s at boot: %s",
                                        connector_id, mark_err,
                                    )
                            if admission is Admission.AT_CAPACITY:
                                # QUEUED only once the write is confirmed: the drain selects on the status, so a
                                # connector that is not marked is reported as a failed start for the caller to queue.
                                return connector, StartOutcome.QUEUED if queued else StartOutcome.FAILED
                            return connector, StartOutcome.COVERED

                        # Carry a spec so this sync can hand back any resync that
                        # gets declined while it holds the lease. Without it a
                        # request declined against a factory-started sync is
                        # recorded and never re-issued, and the connector can end up
                        # never syncing at all.
                        task = await coordinator.spawn(
                            lease,
                            run_sync_task(
                                connector,
                                connector_id,
                                data_store_provider.graph_provider,
                                logger,
                                lease=lease,
                                coordinator=coordinator,
                                trigger="startup",
                                resync_spec=SyncSpec(
                                    connector_id=connector_id,
                                    connector_name=name,
                                    # The processor is where org_id is actually set (see
                                    # create_connector); the OSS data store has no such attribute,
                                    # and an empty orgId makes the re-issued event undeliverable.
                                    org_id=(
                                        getattr(
                                            getattr(connector, "data_entities_processor", None),
                                            "org_id",
                                            None,
                                        )
                                        or getattr(data_store_provider, "org_id", "")
                                        or ""
                                    ),
                                ),
                            ),
                        )
                        if task is None:
                            await coordinator.end(lease)
                            return connector, StartOutcome.FAILED
                        logger.info(f"Started sync for {name} {connector_id} connector")
                        return connector, StartOutcome.STARTED
                    return connector, StartOutcome.NOT_REQUESTED
                except Exception as e:
                    # spawn() assigns lease.task; if it raised before that, nothing
                    # else will ever release the claim and the connector becomes
                    # permanently un-startable.
                    if coordinator is not None and lease is not None and lease.task is None:
                        with contextlib.suppress(Exception):
                            await coordinator.end(lease)
                    error_class.log_failure(logger, "sync_run.start_failed", e)
                    return (connector if keep_connector_on_error else None), StartOutcome.FAILED

            return None, StartOutcome.NOT_BUILT
