"""
GitLab connector — orchestration shell.

This module is intentionally thin: it wires together the focused helper
modules and exposes the ``BaseConnector`` interface. Business logic lives in:

- ``runtime.py``     — API calls, auth-retry, paged list
- ``scope.py``       — group/project scope selection for admin/auditor roles
- ``users.py``       — AppUser + pseudo-group sync
- ``projects.py``    — project / RecordGroup sync
- ``repos.py``       — code repository (blob/tree) sync
- ``issues.py``      — issue (TICKET) sync + content streaming
- ``merge_requests.py`` — MR (PULL_REQUEST) sync + content streaming
- ``comments.py``    — comment block building
- ``attachments.py`` — attachment parsing and file-record building
- ``filters.py``     — dynamic filter-option pickers
- ``streaming.py``   — stream_record dispatch and reindex
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from logging import WARNING, Logger
from typing import TYPE_CHECKING, Any

import requests
from fastapi.responses import StreamingResponse

from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import Connectors
from app.connectors.core.base.connector.connector_service import (
    BaseConnector,
    IncompleteSyncError,
)
from app.connectors.core.base.connector.failure_notices import (
    SyncIncompleteError,
    SyncRunState,
    notify_init_failed,
    reports_failed_sync,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.data_store import DataStoreProvider
from app.connectors.core.base.error.stream_errors import is_source_outage
from app.connectors.core.base.sync_point.sync_point import (
    SyncDataPointType,
    SyncPoint,
)
from app.connectors.core.constants import CONNECTOR_GITLAB_EMAIL_IDENTITY_INFO, IconPaths
from app.connectors.core.registry.auth_builder import (
    AuthBuilder,
    AuthType,
    OAuthScopeConfig,
)
from app.connectors.core.registry.code_indexing_flags import (
    branch_filter_field,
    exclude_paths_filter_field,
    generated_files_filter_field,
    include_paths_filter_field,
    pinned_revisions_filter_field,
)
from app.connectors.core.registry.connector_builder import (
    AuthField,
    CommonFields,
    ConnectorBuilder,
    ConnectorScope,
    DocumentationLink,
    SyncStrategy,
)
from app.connectors.core.registry.filters import (
    FilterCategory,
    FilterField,
    FilterOptionsResponse,
    FilterType,
    IndexingFilterKey,
    OptionSourceType,
    SyncFilterKey,
    load_connector_filters,
)
from app.connectors.core.sync.full_sync_coverage import FullSyncCoverage
from app.connectors.sources.gitlab.common.apps import GitLabApp
from app.connectors.sources.gitlab.token_ids import (
    fold_addresses,
    read_token_ids,
    remember_token_id,
)
from app.models.entities import Record
from app.sources.client.gitlab.gitlab import GitLabClient
from app.sources.external.gitlab.gitlab_data_source import GitLabDataSource
from app.utils.api_call import ApiCallError
from app.utils.encryption.encryption_service import SecretUnavailable
from app.utils.error_class import log_failure
from app.utils.oauth_config import resolve_instance_url

from .attachments import AttachmentsHelper
from .comments import CommentsHelper
from .constants import (
    CONNECTION_TEST_RETRIES,
    CONNECTION_TEST_TIMEOUT_S,
    GITLAB_CLOUD_URL,
    INIT_USER_RETRIES,
    INIT_USER_TIMEOUT_S,
)
from .deleted_work_items import ISSUES, MERGE_REQUESTS, DeletedWorkItems, DeletionChecks
from .deletion_index import book_of
from .filters import FiltersHelper
from .issues import IssuesSync
from .item_keys import ItemKeys
from .listing import UpdateOrderedListing
from .merge_requests import MergeRequestsSync
from .projects import ProjectsSync
from .removed_projects import RemovedProjects
from .repos import ReposSync
from .pins import EntryLookup
from .runtime import RuntimeHelper, is_rate_limited
from .scope import ScopeHelper
from .streaming import StreamingHelper
from .users import UsersSync
from .work_periods import WorkPeriodsSync

if TYPE_CHECKING:
    from app.connectors.core.base.connector.source_user_listing import SourceUserListing
    from app.models.permission import Permission

_GITLAB_EXECUTOR_MAX_WORKERS = 8


def _token_role(me: Any) -> tuple[bool, bool]:  # noqa: ANN401
    """Whether the account the token signs in as is an administrator, and an auditor (GitLab leaves out a flag that is not set)."""
    return bool(getattr(me, "is_admin", False)), bool(getattr(me, "is_auditor", False))


class GitLabSyncIncompleteError(SyncIncompleteError, IncompleteSyncError):
    """Part of the source could not be read. Raised once the rest of the sync has run, so
    the run is not reported as a success and a full sync unlinks nothing it did not see.
    It is both the notice class (``SyncIncompleteError``) and the platform's "ran to the end,
    not everything read" class (``IncompleteSyncError``): a failed full sync is retried in full
    once, then incrementally, and its sync points are kept."""


@(
    ConnectorBuilder("GitLab")
    .as_code_repository()
    .in_group("GitLab")
    .with_description("Sync content from your GitLab instance")
    .with_categories(["Knowledge Management"])
    .with_scopes([ConnectorScope.TEAM.value])
    # No APP_LEVEL here: GitLab syncs real per-project member ACLs
    # (`projects.py::_transform_restrictions_to_permissions` writes a per-user
    # permission for every project member), and creator-only is merely the
    # fallback when member enumeration fails. Declaring APP_LEVEL routes these
    # users to the connector-wide record scan, which returns every synced
    # project's records to anyone linked to the app regardless of project
    # membership. RECORD_LEVEL (the default) is correct.
    .with_auth(
        [
            AuthBuilder.type(AuthType.OAUTH).oauth(
                connector_name="GitLab",
                authorize_url=f"{GITLAB_CLOUD_URL}/oauth/authorize",
                token_url=f"{GITLAB_CLOUD_URL}/oauth/token",
                redirect_uri="connectors/oauth/callback/Gitlab",
                scopes=OAuthScopeConfig(
                    team_sync=["read_user", "read_api", "read_repository"],
                    personal_sync=[],
                    agent=[],
                ),
                fields=[
                    AuthField(
                        name="clientId",
                        display_name="Application (Client) ID",
                        placeholder="Enter your Gitlab Application ID",
                        description="The Application (Client) ID from Gitlab OAuth Registration",
                    ),
                    AuthField(
                        name="clientSecret",
                        display_name="Client Secret",
                        placeholder="Enter your Gitlab Client Secret",
                        description="The Client Secret from Gitlab OAuth Registration",
                        field_type="PASSWORD",
                        is_secret=True,
                    ),
                    AuthField(
                        name="instanceUrl",
                        display_name="GitLab Instance URL",
                        placeholder="https://gitlab.com",
                        description=(
                            "Base URL of your GitLab instance. "
                            "Leave blank or set to https://gitlab.com for GitLab.com (cloud). "
                            "Set to your self-managed host (e.g. https://gitlab.mycompany.com) for GitLab EE."
                        ),
                        required=False,
                    ),
                ],
                app_description="OAuth application for accessing Gitlab services",
                app_categories=["Knowledge Management"],
            ),
            # A GitLab personal access token as an alternative to OAuth. The field
            # is named "token" because GitLabClient.build_from_services reads the
            # API_TOKEN value from auth.token. The instance URL is repeated so a
            # self-managed GitLab can be reached with a token as it can with OAuth.
            AuthBuilder.type(AuthType.API_TOKEN).fields(
                [
                    CommonFields.api_token(
                        token_name="Personal Access Token",
                        placeholder="Enter a GitLab personal access token",
                        field_name="token",
                    ),
                    AuthField(
                        name="instanceUrl",
                        display_name="GitLab Instance URL",
                        placeholder="https://gitlab.com",
                        description=(
                            "Base URL of your GitLab instance. "
                            "Leave blank or set to https://gitlab.com for GitLab.com (cloud). "
                            "Set to your self-managed host (e.g. https://gitlab.mycompany.com) for GitLab EE."
                        ),
                        required=False,
                    ),
                ]
            ),
        ]
    )
    .with_info(CONNECTOR_GITLAB_EMAIL_IDENTITY_INFO)
    .configure(
        lambda builder: builder
        .with_icon(IconPaths.connector_icon(Connectors.GITLAB.value))
        .with_realtime_support(False)
        .add_documentation_link(DocumentationLink("Gitlab API Docs", "https://docs.gitlab.com/api/rest/", "docs"))
        .add_documentation_link(DocumentationLink("Pipeshub Documentation", "https://docs.pipeshub.com/connectors/gitlab/gitlab", "pipeshub"))
        .with_sync_strategies([SyncStrategy.SCHEDULED, SyncStrategy.MANUAL])
        .with_sync_support(True)
        .add_filter_field(FilterField(
            name=SyncFilterKey.GROUP_IDS.value,
            display_name="GitLab Groups",
            description="Limit sync to projects in these GitLab groups or subgroups (uses namespace path, e.g. my-org/engineering)",
            filter_type=FilterType.MULTISELECT, category=FilterCategory.SYNC,
            option_source_type=OptionSourceType.DYNAMIC,
        ))
        .add_filter_field(FilterField(
            name=SyncFilterKey.PROJECT_IDS.value,
            display_name="Repository",
            description="Select the repository to sync.",
            filter_type=FilterType.SELECT, category=FilterCategory.SYNC,
            option_source_type=OptionSourceType.DYNAMIC,
            required=True,
        ))
        .add_filter_field(branch_filter_field())
        .add_filter_field(FilterField(
            name=SyncFilterKey.MODIFIED.value,
            display_name="Modified Date",
            filter_type=FilterType.DATETIME, category=FilterCategory.SYNC,
            description="Filter issues and merge requests by last modification time",
            no_implicit_operator_default=True,
        ))
        .add_filter_field(FilterField(
            name=SyncFilterKey.CREATED.value,
            display_name="Created Date",
            filter_type=FilterType.DATETIME, category=FilterCategory.SYNC,
            description="Filter issues and merge requests by creation time",
            no_implicit_operator_default=True,
        ))
        .add_filter_field(FilterField(
            name=IndexingFilterKey.ISSUES.value,
            display_name="Index Issues",
            filter_type=FilterType.BOOLEAN, category=FilterCategory.INDEXING, default_value=True,
        ))
        .add_filter_field(FilterField(
            name=IndexingFilterKey.MERGE_REQUESTS.value,
            display_name="Index Merge Requests",
            filter_type=FilterType.BOOLEAN, category=FilterCategory.INDEXING, default_value=True,
        ))
        .add_filter_field(exclude_paths_filter_field())
        .add_filter_field(include_paths_filter_field(nested=True))
        .add_filter_field(pinned_revisions_filter_field(nested=True))
        .add_filter_field(FilterField(
            name=IndexingFilterKey.CODE_FILES.value,
            display_name="Index Code Files",
            filter_type=FilterType.BOOLEAN, category=FilterCategory.INDEXING, default_value=True,
        ))
        .add_filter_field(FilterField(
            name=IndexingFilterKey.TEST_FILES.value,
            display_name="Index Test Files",
            filter_type=FilterType.BOOLEAN, category=FilterCategory.INDEXING, default_value=False,
        ))
        .add_filter_field(generated_files_filter_field())
        .add_filter_field(CommonFields.enable_manual_sync_filter())
        .with_admin_access_required(True, personal_connector_type="GitLab Personal")
        .with_agent_support(False)
    )
    .build_decorator()
)
class GitLabConnector(BaseConnector):
    """Connector for syncing data from a GitLab instance.

    All heavy-lifting is delegated to focused helper modules; this class owns
    connector lifecycle (``init``, ``run_sync``, ``cleanup``), credential
    resolution, and the ``BaseConnector`` interface methods.
    """

    def __init__(
        self,
        logger: Logger,
        data_entities_processor: DataSourceEntitiesProcessor,
        data_store_provider: DataStoreProvider,
        config_service: ConfigurationService,
        connector_id: str,
        scope: str,
        created_by: str,
    ) -> None:
        super().__init__(
            GitLabApp(connector_id),
            logger, data_entities_processor, data_store_provider,
            config_service, connector_id, scope, created_by,
        )
        self.connector_name = Connectors.GITLAB.value
        self.connector_id = connector_id
        # ScopeHelper replaces self.scope below. Keep the install scope for callers
        # that need personal vs team; do not read it back off self.scope.
        self.connector_scope = scope
        self.data_source: GitLabDataSource | None = None
        self.external_client: GitLabClient | None = None
        self.batch_size = 5
        self.max_concurrent_batches = 5
        self._gitlab_base_url: str = GITLAB_CLOUD_URL
        self.sync_filters = None
        self.indexing_filters = None

        # Runtime state set during init/sync
        self._gitlab_included_group_paths: list[str] | None = None
        self._gitlab_user_id: int | None = None
        # This run's member listing, built by UsersSync; None until the user sync has read it.
        self._user_listing: SourceUserListing | None = None
        # The token's own account as GitLab returns it (GET /user) this run: its email, lower-cased,
        # and its id. Whether that read completed at all.
        self._token_account_email: str | None = None
        self._token_account_id: str | None = None
        self._token_account_read = False
        # Whether this run's GET /user answered an account id.
        self._token_account_known = False
        # Every GitLab id the token has signed in as since these were first kept, with the addresses GitLab returned
        # for it then; None when they could not be read.
        self._remembered_token_ids: set[str] | None = None
        self._remembered_token_addresses: dict[str, set[str]] = {}
        # The addresses GET /user returned (own and public, lower-cased): at init for _gitlab_user_id, and this run
        # for _token_account_id.
        self._gitlab_user_addresses: set[str] = set()
        self._token_account_addresses: set[str] = set()
        # The addresses this run's member rows show (own and public), lower-cased, by GitLab id.
        self._member_row_emails: dict[str, set[str]] = {}
        # The email UsersSync stored each listed member under this run, by GitLab id (lower-cased).
        self._stored_member_emails: dict[str, str] = {}
        # Whether the creator gets the token's view this run (_decide_creator_token_view).
        self._creator_token_view = False
        # GitLab ids of each project's members at Guest or above, from this run's member read, and the projects
        # whose members could not be read this run.
        self._project_reader_ids: dict[int, set[int]] = {}
        self._project_readers_unknown: set[int] = set()
        self._is_admin: bool = False
        self._is_auditor: bool = False
        self._auditor_fallback_warned: bool = False
        self._code_file_timestamp_backfill_task = None
        self.sync_problems: list[str] = []
        self.planned_pauses: set[str] = set()
        self.run_state = SyncRunState()

        # Dedicated executor: isolates blocking python-gitlab threads from the
        # shared loop executor so a stuck EE instance cannot freeze the service.
        self._gitlab_executor: ThreadPoolExecutor = ThreadPoolExecutor(
            max_workers=_GITLAB_EXECUTOR_MAX_WORKERS,
            thread_name_prefix=f"gitlab-{connector_id[:8]}",
        )

        # Sync point for checkpoint management
        self.record_sync_point = SyncPoint(
            connector_id=connector_id,
            org_id=data_entities_processor.org_id,
            sync_data_point_type=SyncDataPointType.RECORDS,
            data_store_provider=data_store_provider,
        )

        # Helper modules — instantiated once, hold a reference back to self
        self.runtime = self._create_runtime()
        self.scope = ScopeHelper(self)
        self.users = UsersSync(self)
        self.projects = ProjectsSync(self)
        self.repos = ReposSync(self)
        # Pinned revisions and Include paths name projects by path: they are looked up here when the filters are saved.
        self.entry_lookup = EntryLookup(self)
        self.issues = IssuesSync(self)
        self.work_periods = WorkPeriodsSync(self)
        self.merge_requests = MergeRequestsSync(self)
        self.comments = CommentsHelper(self)
        self.attachments = AttachmentsHelper(self)
        self.filters = FiltersHelper(self)
        self.streaming = StreamingHelper(self)
        self.listing = UpdateOrderedListing(self.runtime)
        self.removed_projects = RemovedProjects(self)
        self.deleted_issues = DeletedWorkItems(self, ISSUES)
        self.deleted_merge_requests = DeletedWorkItems(self, MERGE_REQUESTS)
        self.deletion_checks = DeletionChecks(self)

    def _create_runtime(self) -> RuntimeHelper:
        """EE override point: return EE RuntimeHelper for org-scoped token refresh."""
        return RuntimeHelper(self)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def init(self) -> bool:
        """Initialise the GitLab client, data source, and creator identity."""
        try:
            config_path = f"/services/connectors/{self.connector_id}/config"
            raw_config = await self.config_service.get_config(config_path) or {}
            auth_cfg = raw_config.get("auth", {})
            instance_url = await resolve_instance_url(
                auth_cfg, self.config_service, default=GITLAB_CLOUD_URL, logger=self.logger,
            )
            self._gitlab_base_url = instance_url or GITLAB_CLOUD_URL

            self.external_client = await GitLabClient.build_from_services(
                logger=self.logger,
                config_service=self.config_service,
                connector_instance_id=self.connector_id,
                # The runtime waits a rate limit out off the worker thread (RuntimeHelper.call_with_auth_retry).
                obey_rate_limit=False,
            )
            self.data_source = GitLabDataSource(self.external_client, base_url=self._gitlab_base_url)
            await self._resolve_creator_identity()
            self.logger.info("GitLab connector initialized (instance: %s).", self._gitlab_base_url)
            return True
        except SecretUnavailable:
            raise
        except Exception as e:
            self.logger.error("Failed to initialize GitLab client: %s", e, exc_info=True)
            return False

    async def on_background_init_failed(self, error: Exception | None) -> None:
        await notify_init_failed(self, "GitLab", error)

    async def _resolve_creator_identity(self) -> None:
        """Cache the connector creator's email, GitLab id, and role flags (best-effort).

        The "creator" is the user whose credentials the connector runs with, resolved as the
        processor resolves the user it links: the app's ``authenticatedBy``, else its creator.
        """
        if self.created_by:
            self.creator_email = await self.authenticator_email()

        if self.data_source is None:
            return
        try:
            me_res = await self.runtime.ds_call(
                self.data_source.get_user, max_retries=INIT_USER_RETRIES, _gitlab_timeout=INIT_USER_TIMEOUT_S,
                _max_rate_limit_wait=0,
            )
            if me_res.success and me_res.data is not None:
                self._is_admin, self._is_auditor = _token_role(me_res.data)
                uid = getattr(me_res.data, "id", None)
                if isinstance(uid, int):
                    self._gitlab_user_id = uid
                    self._gitlab_user_addresses = fold_addresses(
                        (getattr(me_res.data, "email", None), getattr(me_res.data, "public_email", None)))
                    self.logger.info(
                        "GitLab creator resolved: gitlab_user_id=%s, is_admin=%s, is_auditor=%s",
                        self._gitlab_user_id, self._is_admin, self._is_auditor,
                    )
                    return
            self.logger.warning(
                "Could not resolve configuring user's GitLab id; creator-permission fallback will use public_email-only path."
            )
        except Exception as e:
            self.logger.warning("Exception resolving configuring user's GitLab id: %s", e, exc_info=True)

    async def test_connection_and_access(self) -> bool:
        """Test the connection and access to the GitLab data source."""
        if not self.data_source:
            return False
        try:
            await self.runtime.refresh_token_if_needed()
            response = await self.runtime.call_with_auth_retry(
                lambda: self.data_source.get_user(max_retries=CONNECTION_TEST_RETRIES), timeout=CONNECTION_TEST_TIMEOUT_S,
                max_rate_limit_wait=0,
            )
            if response.success and response.data:
                self.logger.info("GitLab connection test successful.")
                return True
            if isinstance(response.cause, (requests.exceptions.ConnectionError, requests.exceptions.Timeout)):
                # No answer at all, which is an outage. requests has a ConnectionError of its own, unknown to is_source_outage.
                raise ConnectionError(response.error) from response.cause
            # GitLabResponse keeps GitLab's status: raised, so an outage escapes below and anything else answers False.
            raise ApiCallError(
                response.error or "GitLab answered no user",
                status_code=response.status_code,
                retry_after_seconds=response.retry_after,
            )
        except Exception as e:
            if is_source_outage(e):
                raise
            self.logger.error("GitLab connection test failed: %s", e, exc_info=True)
            return False

    # ------------------------------------------------------------------
    # Sync
    # ------------------------------------------------------------------

    async def _read_token_account(self) -> None:
        """Read the account the token signs in as. Before the user sync: the creator holds the token
        only when GitLab returns their email for it, and only then is their email put on its row."""
        self._token_account_email = self._token_account_id = None
        self._token_account_read = self._token_account_known = False
        self._token_account_addresses = set()
        if not self.data_source:
            return
        try:
            me_res = await self.runtime.ds_call(self.data_source.get_user)
        except Exception as e:
            self.logger.debug("Could not read the authenticated GitLab account: %s", e)
            return
        self._token_account_read = True
        if not me_res.success or me_res.data is None:
            return
        self._is_admin, self._is_auditor = _token_role(me_res.data)  # start-up may not have reached GitLab
        # `email` is the account's own address; `public_email` is all a restricted token sees.
        email = getattr(me_res.data, "email", None) or getattr(me_res.data, "public_email", None)
        source_user_id = getattr(me_res.data, "id", None)
        if isinstance(email, str) and email.strip():
            self._token_account_email = email.strip().lower()
        if source_user_id is not None:
            self._token_account_id = str(source_user_id)
            self._token_account_known = True
            self._token_account_addresses = fold_addresses(
                (getattr(me_res.data, "email", None), getattr(me_res.data, "public_email", None)))

    def current_token_ids(self) -> set[str]:
        """The GitLab id the token signs in as this run: the one this run read, else the one read at start-up. A token
        re-authorised as another account keeps the connector running, so the start-up one may be a former one."""
        if self._token_account_id is not None:
            return {self._token_account_id}
        return {str(self._gitlab_user_id)} if self._gitlab_user_id is not None else set()

    def current_token_addresses(self, gitlab_id: str) -> set[str]:
        """The addresses GitLab shows this run for the account the token signs in as; empty for any other id."""
        return self._token_account_addresses if gitlab_id == self._token_account_id else set()

    def token_ids_known(self) -> bool:
        """Whether this run knows every GitLab id the token signs in as now and signed in as before."""
        return self._token_account_known and self._remembered_token_ids is not None

    def retired_token_ids(self) -> set[str] | None:
        """Remembered token ids the token does not sign in as this run; None when the remembered ones are unknown."""
        if self._remembered_token_ids is None:
            return None
        return self._remembered_token_ids - self.current_token_ids()

    def retired_token_addresses(self, gitlab_id: str) -> set[str]:
        """The addresses a retired token id may resolve to: what its member row shows this run and what GitLab returned
        for it while the token signed in as it. Empty: it resolves to nobody."""
        return self._member_row_emails.get(gitlab_id, set()) | self._remembered_token_addresses.get(gitlab_id, set())

    async def remember_row_address(self, gitlab_id: str, address: str) -> bool:
        """Keep an address a retired token id's member row showed, so that the trim can name it after she leaves."""
        address = address.strip().lower()
        if address in self._remembered_token_addresses.get(gitlab_id, set()):
            return True
        if not await remember_token_id(self.config_service, self.logger, self.connector_id, gitlab_id, {address}):
            return False
        self._remembered_token_addresses.setdefault(gitlab_id, set()).add(address)
        return True

    async def _remember_token_ids(self) -> None:
        """Remember this run's token ids with their addresses, then read every one remembered so far."""
        self._remembered_token_ids = None
        self._remembered_token_addresses = {}
        addresses: dict[str, set[str]] = {}
        if self._gitlab_user_id is not None:
            addresses.setdefault(str(self._gitlab_user_id), set()).update(self._gitlab_user_addresses)
        if self._token_account_id is not None:
            addresses.setdefault(self._token_account_id, set()).update(self._token_account_addresses)
        for gitlab_id in sorted(addresses):
            if not await remember_token_id(
                    self.config_service, self.logger, self.connector_id, gitlab_id, addresses[gitlab_id]):
                # Unremembered, the id is an ordinary member's once the token moves on; retried every run.
                self.note_sync_problem("could not remember the GitLab account the token signs in as")
        try:
            remembered = await read_token_ids(self.config_service, self.connector_id)
        except Exception as e:
            log_failure(self.logger, "gitlab.token_ids.read_failed", e, level=WARNING, include_error_text=False,
                        connector_id=self.connector_id)
            return
        self._remembered_token_addresses = remembered
        self._remembered_token_ids = set(remembered)

    async def _register_authenticated_identity(self) -> None:
        """Record which source account this connector is authenticated as, so a creator whose
        PipesHub email differs still resolves that account's permissions for this connector."""
        # First: a read below that fails must not keep a link this sync's listing rules out.
        await self.drop_authenticator_link_if_listed(self._user_listing)
        if not self._token_account_read:
            return
        email = self._token_account_email
        stored = self._stored_member_emails.get(self._token_account_id or "")
        if stored and email != (self.creator_email or "").strip().lower():
            # The user sync stored the token's row under its public address; linked by its own one, the
            # authenticator would get a new user without that row's grants. An own address that is the
            # authenticator's is kept: the account is theirs, and that unlinks it.
            email = stored
        await self.register_authenticated_source_user(
            email, self._token_account_id, listing=self._user_listing,
        )

    @reports_failed_sync("GitLab")
    async def run_sync(self) -> None:
        """Run a full GitLab sync (users → projects → issues/MRs/repos)."""
        self._user_listing = None
        await self.drop_authenticator_link_if_listed()
        try:
            await self.repos.cancel_timestamp_backfill()
            await self.bring_item_keys_in_line()
            self.sync_problems = []
            self.planned_pauses = set()
            self.deletion_checks.clear()
            await self.runtime.refresh_token_if_needed()
            self.logger.info("Starting GitLab sync")
            self.sync_filters, self.indexing_filters = await load_connector_filters(
                self.config_service, "gitlab", self.connector_id, self.logger, required=True
            )
            self.repos.forget_targets()  # the saved pins now apply: an earlier run's targets must not answer reads before each project runs
            self._gitlab_included_group_paths = None
            # Who is linked and granted may change between runs (a re-authentication).
            self.creator_email = await self.authenticator_email()
            await self._read_token_account()
            await self._remember_token_ids()
            self._project_reader_ids = {}
            self._project_readers_unknown = set()
            self.repos.git.start_run()
            self.logger.info("Starting sync of GitLab users")
            # Decides the creator's token view too (_decide_creator_token_view), once its listing is finished.
            # A failed user step still removes the link of an authenticator a page of its listing named.
            async with self.removing_listed_authenticator_link_on_failure():
                await self.users.sync_users()
            await self._register_authenticated_identity()
            self.logger.info("Starting sync of GitLab projects")
            await self.projects.sync_all_projects()
            self.repos.schedule_timestamp_backfill()
            self.raise_if_sync_incomplete()
        except GitLabSyncIncompleteError as e:
            if self.sync_problems and all(problem in self.planned_pauses for problem in self.sync_problems):
                # Only a walk that stopped on purpose and continues next run: the run is incomplete, but nothing went wrong.
                self.logger.warning("GitLab sync paused: %s", e)
            raise

    async def bring_item_keys_in_line(self) -> None:
        """Before issues or merge requests are written (``ItemKeys``). First in a sync: it needs nothing from GitLab."""
        keys = ItemKeys(self.data_entities_processor, self.connector_id, self.record_sync_point, self.logger)
        if await keys.bring_in_line():
            book_of(self).items.clear()     # the deletion check read what is stored before this

    async def run_incremental_sync(self) -> None:
        """Incremental sync delegates to the same full sync (GitLab handles deltas via checkpoints)."""
        await self.run_sync()

    # ------------------------------------------------------------------
    # Content streaming
    # ------------------------------------------------------------------

    async def stream_record(self, record: Record) -> StreamingResponse:
        """Delegate content streaming to ``StreamingHelper.stream_record``."""
        return await self.streaming.stream_record(record)

    # ------------------------------------------------------------------
    # Filter options
    # ------------------------------------------------------------------

    async def get_filter_options(
        self,
        filter_key: str,
        page: int = 1,
        limit: int = 20,
        search: str | None = None,
        cursor: str | None = None,
    ) -> FilterOptionsResponse:
        """Return dynamic picker options for the GROUP_IDS and PROJECT_IDS filters."""
        return await self.filters.get_filter_options(filter_key, page, limit, search, cursor)

    # ------------------------------------------------------------------
    # Reindex
    # ------------------------------------------------------------------

    async def reindex_records(self, records: list[Record]) -> None:
        """Reindex a list of records: refresh changed work items, re-queue others."""
        await self.streaming.reindex_records(records)

    # ------------------------------------------------------------------
    # Signed URL / webhooks (not implemented)
    # ------------------------------------------------------------------

    async def get_signed_url(self, record: Record) -> str | None:
        return None

    async def handle_webhook_notification(self) -> bool:
        return True

    # ------------------------------------------------------------------
    # Cleanup
    # ------------------------------------------------------------------

    async def cleanup(self) -> None:
        """Release connector resources (background tasks, HTTP client, thread pool)."""
        self.logger.info("Cleaning up GitLab connector resources.")
        await self.repos.cancel_timestamp_backfill()
        try:
            await self.repos.git.close()
        except Exception as e:
            self.logger.warning("Failed to close the git listing helpers: %s", e)
        if self.data_source is not None:
            try:
                await self.data_source.aclose()
            except Exception as e:
                self.logger.warning("Failed to close GitLab HTTP client: %s", e)
        self.data_source = None
        try:
            self._gitlab_executor.shutdown(wait=False, cancel_futures=True)
        except Exception as e:
            self.logger.warning("GitLab executor shutdown raised; ignoring: %s", e)

    # ------------------------------------------------------------------
    # Sync outcome
    # ------------------------------------------------------------------

    def note_sync_problem(self, problem: str) -> None:
        """Record a part of the source this sync could not read; the sync carries on."""
        self.sync_problems.append(problem)

    def note_planned_pause(self, problem: str) -> None:
        """A part of the source this run left for the next one on purpose (a walk that spent its share). It keeps the sync
        incomplete, like any problem, but is not logged as an error."""
        self.planned_pauses.add(problem)
        self.sync_problems.append(problem)

    def note_failed_read(self, what: str, response: object) -> None:
        """A read GitLab refused for good (403: not allowed or the feature is off; 404: gone)
        is an answer, not a gap. Anything else, or a listing cut off part-way, left part of
        the source unread."""
        partial = bool(getattr(response, "data", None))
        limited = is_rate_limited(response)
        if limited:
            self.run_state.rate_limited = True
        if getattr(response, "status_code", None) in (403, 404) and not partial and not limited:
            self.logger.warning("GitLab refused %s: %s", what, getattr(response, "error", None))
            return
        self.note_sync_problem(f"{what}: {getattr(response, 'error', None)}")

    def full_sync_coverage(self) -> FullSyncCoverage:
        """A full sync that could not read part of GitLab (``run_sync`` then raises
        ``GitLabSyncIncompleteError``) is incomplete: nothing it did not see is unlinked, and
        the platform owes one retry."""
        return FullSyncCoverage(complete=not self.sync_problems)

    def raise_if_sync_incomplete(self) -> None:
        if self.sync_problems:
            shown = "; ".join(self.sync_problems[:5])
            more = f" (+{len(self.sync_problems) - 5} more)" if len(self.sync_problems) > 5 else ""
            raise GitLabSyncIncompleteError(f"GitLab sync incomplete: {shown}{more}")

    # ------------------------------------------------------------------
    # Datetime filter helper (used by issues.py and merge_requests.py)
    # ------------------------------------------------------------------

    def datetime_range_from_sync_filter(
        self, key: str
    ) -> tuple[datetime | None, datetime | None]:
        """Return UTC (after, before) bounds from a sync filter for the given key."""
        if not self.sync_filters:
            return (None, None)
        from app.connectors.core.registry.filters import SyncFilterKey
        _key_map = {
            "modified": SyncFilterKey.MODIFIED,
            "created": SyncFilterKey.CREATED,
        }
        sf_key = _key_map.get(key)
        if sf_key is None:
            return (None, None)
        f = self.sync_filters.get(sf_key)
        if not f:
            return (None, None)
        start_ms = f.get_datetime_start()
        end_ms = f.get_datetime_end()
        after = datetime.fromtimestamp(start_ms / 1000, tz=timezone.utc) if start_ms is not None else None
        before = datetime.fromtimestamp(end_ms / 1000, tz=timezone.utc) if end_ms is not None else None
        return (after, before)

    # ------------------------------------------------------------------
    # Creator permission helper (used by projects.py)
    # ------------------------------------------------------------------

    def creator_user_permission(self) -> Any | None:
        """Return an OWNER Permission for the connector creator, or None if unavailable."""
        from app.models.permission import EntityType, Permission, PermissionType
        if not self.creator_email:
            return None
        return Permission(
            entity_type=EntityType.USER,
            email=self.creator_email,
            # The GitLab account this run's token signs in as (``_read_token_account``), never one cached from an
            # earlier sign-in; unread, the grant names no account and fails closed at a re-used address.
            external_id=self._token_account_id,
            type=PermissionType.OWNER,
        )

    async def _decide_creator_token_view(self) -> None:
        """Decide from this run's member listing whether the creator gets the token's view: OWNER
        on every group, and on what GitLab gives no member list for.

        The creator whose email GitLab returns for the token's own account holds the token, so the
        token's view is theirs. Anyone else gets it unless the listing shows them, or showed them on
        an earlier sync (``authenticator_gets_token_view``): a creator with an account of their own
        sees what that account's memberships give. A listing that was cut or left a row unidentified
        does not show them, so they get the view: they hold the token, and GitLab shows them the same.
        """
        creator = (self.creator_email or "").strip().lower()
        if not creator:
            self._creator_token_view = False
        elif self._token_account_email == creator:
            self._creator_token_view = True
        else:
            self._creator_token_view = await self.authenticator_gets_token_view(self._user_listing)

    def creator_token_view_permission(self) -> Permission | None:
        """The creator's OWNER permission where they get the token's view, else None."""
        return self.creator_user_permission() if self._creator_token_view else None

    # ------------------------------------------------------------------
    # Factory method
    # ------------------------------------------------------------------

    @classmethod
    async def create_connector(
        cls,
        logger: Logger,
        data_store_provider: DataStoreProvider,
        config_service: ConfigurationService,
        connector_id: str,
        scope: str,
        created_by: str,
        data_entities_processor,
        **kwargs,
    ) -> "BaseConnector":
        """Factory method to create and return an initialized GitLabConnector."""
        return cls(
            logger, data_entities_processor, data_store_provider,
            config_service, connector_id, scope, created_by,
        )
