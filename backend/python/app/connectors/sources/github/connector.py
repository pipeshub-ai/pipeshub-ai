"""
Personal GitHub connector.

Thin wrapper over ``GitHubTeamsConnector`` — the canonical implementation for
all GitHub sync logic (repos, issues, PRs, code, streaming) lives in
``app.connectors.sources.github_teams``. This mirrors the exact pattern
``gitlab_personal/connector.py`` uses over ``gitlab/connector.py``.

Sync scope is deliberately the SAME as the team connector's: every repository
the token can read. Only two things differ.

Overridden here:
- Repo discovery: ``list_user_repos(type="all")`` — owner, organization member
  and collaborator — instead of enumerating orgs and their repos. Account-
  anchored rather than org-anchored, which is why there is no org filter; the
  explicit ``REPO_IDS`` path is identical to the team connector's, so public
  repositories sync on both once named.
- Permissions: every record group is granted to a single internal
  ``ConnectorGroup`` (via ``ensure_connector_group_permission``) and to nothing
  else — no per-collaborator edges, and no visibility-derived ORG
  grant either. This is the real difference between the connectors: "I vouch
  for this content entering my workspace" versus "mirror GitHub's ACLs".
  Anyone needing the latter for an org repo should use the team connector.
- User sync is skipped entirely (no org member enumeration, no email
  resolution phases — there is only one user, the connector creator).
- Filters: repository, branch, pinned revisions, updated-since, exclude and include paths, and the indexing switches.

BREAKING CHANGE (pre-release, no migration shipped): re-basing on
``GitHubTeamsConnector`` moved external IDs from URL-derived to
``repo.id``-anchored — ``external_group_id`` from ``repo.url`` to
``str(repo.id)``, and ``external_record_id`` from ``issue.url`` to
``{repo.id}/issues/{number}``. Records written by the pre-refactor connector
are unreachable under the new scheme and would be re-created as duplicates.
This is accepted because the connector has no production installs; if that
changes, a migration rewriting both fields must land before upgrading.
"""

from __future__ import annotations

import logging
from logging import Logger
from typing import TYPE_CHECKING, Any

from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import Connectors, PermissionModel
from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.base.connector.connector_service import BaseConnector
from app.connectors.core.base.connector.failure_notices import (
    ReconnectRequiredError,
    reports_failed_sync,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.data_store import DataStoreProvider
from app.connectors.core.constants import CONNECTOR_EMAIL_IDENTITY_INFO, IconPaths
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
    FilterOperator,
    FilterSettingsUnavailableError,
    FilterType,
    IndexingFilterKey,
    OptionSourceType,
    SyncFilterKey,
    load_connector_filters,
)
from app.connectors.core.registry.strict_filter_rows import explained
from app.connectors.sources.github.common.apps import GithubApp
from app.connectors.sources.github.declaration import GITHUB_DECLARATION
from app.connectors.sources.github.label_attributes import LabelAttributes
from app.connectors.sources.github_teams.common.utils import (
    listing_payload,
    sync_window_start,
    updated_since_filter_field,
)
from app.connectors.sources.github_teams.connector import (
    AUTHORIZE_URL,
    TOKEN_URL,
    GitHubSyncIncompleteError,
    GitHubTeamsConnector,
)
from app.connectors.sources.github_teams.issues import IssuesSync
from app.connectors.sources.github_teams.models import GitHubLiterals
from app.connectors.sources.github_teams.projects import ProjectsSync
from app.models import entities
from app.models.entities import TicketRecord
from app.models.permission import Permission
from app.sources.external.github.github_async import GhObject
from app.utils import error_class
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from app.connectors.core.interfaces.connector.declaration import (
        ConnectorDeclaration,
    )
    from app.connectors.sources.github_teams.constants import ReindexSkip
    from app.connectors.sources.github_teams.models import RecordUpdate
    from app.models.entities import Record

AUTH_REDIRECT_URI = "connectors/oauth/callback/Github"


class GitHubPersonalProjectsSync(ProjectsSync):
    """``ProjectsSync`` variant for the personal connector.

    Overrides every hook that builds per-principal permissions so a repo — and
    its work-items/PRs/code children — is granted access through the single
    internal ``ConnectorGroup`` and nothing else.
    """

    async def _sync_repo_members(
        self, owner: str, repo: str, repo_obj: GhObject | None = None,
    ) -> list[Permission]:
        """A personal repo inherits the app. No collaborator or ConnectorGroup grant."""
        return []

    def _visibility_permissions(self, repo: GhObject) -> list[Permission]:
        """No visibility-derived grants on a personal connector.

        The team connector mirrors GitHub's ACL, so a public repo legitimately
        becomes ``Permission(READ, ORG)`` — that is its real audience. A
        personal connector makes the opposite promise: the creator vouches for
        content entering their workspace, and access is whoever is in
        ``ConnectorGroup``. An ORG grant breaks that promise in a way removing
        someone from the group cannot undo, which is precisely the single-edge
        revocation the group exists to provide.

        Every other personal-identity connector (gitlab_personal, dropbox,
        jira/confluence personal, outlook) emits zero ORG grants; inheriting
        this hook made GitHub the sole exception, and by accident rather than
        by decision.
        """
        return []

    async def sync_all_repos(self) -> None:
        self.c.label_attributes.reset()  # each run reads the labels again, before its first issue page
        await super().sync_all_repos()
        # No issue page ran (an empty scope, or every repository stopped first): a complete scope still replaces the
        # catalog, so a repository that left it does not keep its labels.
        await load_labels_once(self.c, self.logger)
        await self.c.label_attributes.record_coverage()

    async def resolve_repo_scope(self) -> tuple[list[GhObject], bool]:
        repos, complete = await self._resolve_repo_scope()
        self.last_scope = (repos, complete)
        return repos, complete

    async def _resolve_repo_scope(self) -> tuple[list[GhObject], bool]:
        """Personal repo discovery: every repo the authenticated account reaches.

        ``type="all"`` is owner + organization_member + collaborator, matching
        what every other Personal connector means by scope — "content my account
        can see, into my personal workspace" — rather than "content I own". An
        earlier ownership gate here rejected org and public repositories even
        though the token could read them, which contradicted the repo picker
        (shared with the team connector) and made a selected repo sync nothing
        but an error line.

        Applies the ``REPO_IDS`` filter only: the team connector's org filter
        exists because it enumerates *by org*, while this one enumerates *by
        account*. On the explicit path both connectors behave identically —
        ``get_repo`` succeeding is the access check, so any readable repo,
        public ones included, is in scope.

        Returns ``(repos, complete)``; ``complete`` is False when a lookup failed
        with anything but a definite 404, so nothing is removed on that answer.
        """
        c = self.c
        sf = c.sync_filters
        repo_f = sf.get(SyncFilterKey.REPO_IDS) if sf else None
        repo_vals = list(repo_f.value) if (repo_f and not repo_f.is_empty()) else []  # type: ignore[arg-type]
        repo_op = repo_f.operator_value if repo_vals else None
        repo_in = repo_vals if repo_op == FilterOperator.IN else []
        repo_not_in = repo_vals if repo_op == FilterOperator.NOT_IN else []

        if repo_in:
            by_id: dict[int, GhObject] = {}
            complete = True
            for full_name in repo_in:
                if "/" not in full_name:
                    self.logger.warning("Skipping malformed repo filter value (expected owner/repo): %s", full_name)
                    continue
                owner, name = full_name.split("/", 1)
                res = await c.runtime.ds_call(c.data_source.get_repo, owner, name)
                if res.status_code == HttpStatusCode.NOT_FOUND.value and full_name not in self._gone_by_name:
                    self._gone_by_name.append(full_name)  # sync_all_repos tells the owner
                if not res.success or not res.data:
                    complete = complete and res.status_code == 404
                    self.logger.warning("Repository not found or inaccessible: %s (%s)", full_name, res.error)
                    continue
                by_id[int(res.data.id)] = res.data
            return list(by_id.values()), complete

        res = await c.runtime.ds_call(c.data_source.list_user_repos, None, "all")
        if not res.success:
            self.logger.warning("list_user_repos failed: %s", res.error)
            return [], False
        candidates = list(res.data or [])
        if repo_not_in:
            excluded = set(repo_not_in)
            candidates = [r for r in candidates if getattr(r, "full_name", None) not in excluded]
        return candidates, True


class LabelValuesUnwrittenError(Exception):
    """A reindex stored changed issues and could not write their label values, which then read as unknown."""

    def __init__(self) -> None:
        super().__init__("The label values of reindexed issues could not be written; the next sync writes them")


async def load_labels_once(c: GithubConnector, logger: Logger) -> None:
    """This run's label pass over the scope it resolved, unless it already ran. Only a sign-in the source refused
    stops the run; any other failure leaves the stored catalog and the issues go on."""
    labels = c.label_attributes
    if labels.attempted:
        return
    if not entities.writes_values(c.connector_name):
        labels.attempted = True  # nothing reads the pass yet: it spends no call of the account
        return
    repos, complete = getattr(c.projects, "last_scope", None) or ([], False)
    try:
        if complete and not await labels.affordable(repos):
            labels.attempted = True
            return
        await labels.load(repos, complete=complete)
    except ReconnectRequiredError:
        raise
    except Exception as e:
        error_class.log_failure(logger, "github.labels.load_failed", e, include_error_text=False,
                                connector_id=c.connector_id)


class GitHubPersonalIssuesSync(IssuesSync):
    """``IssuesSync`` that also keeps each issue's labels as catalog attribute values."""

    def __init__(self, connector: GithubConnector) -> None:
        super().__init__(connector)
        self._checkpoints: dict[str, dict[str, Any]] = {}  # by group: the checkpoint its sweep started from
        self._sweeps_owed: set[str] = set()  # groups whose running sweep passed an issue the next one must list again

    async def fetch_issues_batched(self, repo: GhObject) -> bool:
        # Every repository's labels before the first issue page, so the catalog is saved once per run.
        await load_labels_once(self.c, self.logger)
        labels = self.c.label_attributes
        group_id = f"{repo.id}-work-items"
        self._checkpoints.pop(group_id, None)
        self._sweeps_owed.discard(group_id)
        failures_before, unvalued_before = labels.claim_write_failures, labels.unvalued_stored
        ok = await super().fetch_issues_batched(repo)
        checkpoint = self._checkpoints.get(group_id)
        if checkpoint is not None and labels.unvalued_stored > unvalued_before:
            # Issues stored without their values (the pass waited or failed) read as unknown until a sweep reads them
            # again, and one reading on from the watermark never will: the repository is listed whole again first.
            checkpoint = await labels.drop_listed_whole(group_id, checkpoint)
            self._checkpoints[group_id] = checkpoint
        if ok and checkpoint is not None:
            from_first = self._listed_from_the_first_issue(group_id)
            if from_first and sync_window_start(self.c.sync_filters) is not None:
                # The listing starts at the window: issues stored before it moved there (or before it was narrowed)
                # are not read again, so a value they hold may be one never written, or one read under an old number
                # or before a label was deleted. The repository stays out of coverage rather than claim them.
                from_first = False
                log_event(self.logger, "github.labels.reread_windowed", level=logging.WARNING,
                          connector_id=self.c.connector_id, repo_id=str(repo.id))
            await labels.sweep_done(repo, checkpoint, from_first=from_first,
                                    claims_written=labels.claim_write_failures == failures_before
                                    and labels.unvalued_stored == unvalued_before)
        return ok

    def _listed_from_the_first_issue(self, group_id: str) -> bool:
        """Whether the sweep that just ran listed every issue: the checkpoint it read held no watermark. A place saved
        with none is one a run with labels left (``LabelAttributes.sweep_checkpoint``), so reading on from it lists
        every issue too; one changed in between moves past the watermark this sweep writes, and the next one lists it."""
        checkpoint = self._checkpoints.get(group_id)
        return checkpoint is not None and checkpoint.get(GitHubLiterals.LAST_SYNC_TIME.value) is None

    async def _read_checkpoint(self, external_record_group_id: str) -> dict[str, Any]:
        checkpoint = await self.c.label_attributes.sweep_checkpoint(
            external_record_group_id, await super()._read_checkpoint(external_record_group_id))
        self._checkpoints[external_record_group_id] = dict(checkpoint)
        return checkpoint

    async def _write_checkpoint(self, external_record_group_id: str, data: dict[str, Any]) -> None:
        # A place saved past an owed issue leaves the watermark behind. The listing is newest first, so the sweep that
        # reads on from there ends with the time of an older issue, and the one after lists the owed issue again.
        if external_record_group_id in self._sweeps_owed and data.get(GitHubLiterals.RESUME_PAGE.value) is not None:
            data = {**data, GitHubLiterals.RESUME_WATERMARK.value: None}
        await super()._write_checkpoint(external_record_group_id, data)

    async def _build_issue_records(self, repo: GhObject, issue_batch: list[Any]) -> tuple[list[RecordUpdate], bool]:
        # Values owed count as unread: the sweep then keeps its watermark and reports itself incomplete, so the next
        # sync lists these issues again.
        updates, unread = await super()._build_issue_records(repo, issue_batch)
        labels = self.c.label_attributes
        owed = sum(1 for issue in issue_batch if "/pull/" not in (getattr(issue, "html_url", "") or "")
                   and labels.values_owed(repo, listing_payload(issue)))
        if owed:
            log_event(self.logger, "github.labels.values_owed", level=logging.WARNING,
                      connector_id=self.c.connector_id, repo_id=repo.id, issues=owed)
        if unread or owed:
            self._sweeps_owed.add(f"{repo.id}-work-items")
        return updates, unread or bool(owed)

    async def _process_issue_to_ticket(self, repo: GhObject, issue: object) -> RecordUpdate | None:
        update = await super()._process_issue_to_ticket(repo, issue)
        if update is not None and isinstance(update.record, TicketRecord):
            self.c.label_attributes.set_values(repo, listing_payload(issue), update.record)
        return update

    async def check_and_fetch_updated_ticket_for_reindex(
        self, record: Record,
    ) -> tuple[Record, list[Any]] | ReindexSkip | None:
        fresh = await super().check_and_fetch_updated_ticket_for_reindex(record)
        if isinstance(fresh, tuple):
            self.c.label_attributes.await_reindex(fresh[0])
        return fresh

    async def process_new_records(
        self, batch_records: list[RecordUpdate], watermarks: dict[str, int] | None = None,
    ) -> bool:
        # The batch's times reach the caller's watermarks only once its claims are written too: a batch whose claims
        # failed is read again from its page.
        held: dict[str, int] | None = {} if watermarks is not None else None
        if not await super().process_new_records(batch_records, held):
            return False
        if not await self.c.label_attributes.write_claims([ru.record for ru in batch_records]):
            return False
        for group_id, at in (held or {}).items():
            watermarks[group_id] = max(watermarks.get(group_id, 0), at)  # type: ignore[index]
        return True


@(
    ConnectorBuilder("Github")
    .as_code_repository()
    .in_group("Github")
    .with_description("Sync content from your Github instance")
    .with_categories(["Knowledge Management"])
    .with_scopes([ConnectorScope.PERSONAL.value])
    .with_permission_model(PermissionModel.APP_LEVEL)
    .with_auth(
        [
            AuthBuilder.type(AuthType.OAUTH).oauth(
                connector_name="Github",
                authorize_url=AUTHORIZE_URL,
                token_url=TOKEN_URL,
                redirect_uri=AUTH_REDIRECT_URI,
                scopes=OAuthScopeConfig(personal_sync=["read:user", "repo"], team_sync=[], agent=[]),
                fields=[
                    AuthField(
                        name="clientId",
                        display_name="Application (Client) ID",
                        placeholder="Enter your Github Application ID",
                        description="The Application (Client) ID from Github OAuth Registration",
                    ),
                    AuthField(
                        name="clientSecret",
                        display_name="Client Secret",
                        placeholder="Enter your Github Client Secret",
                        description="The Client Secret from Github OAuth Registration",
                        field_type="PASSWORD",
                        is_secret=True,
                    ),
                ],
                app_description="OAuth application for accessing Github services",
                app_categories=["Knowledge Management"],
            )
        ]
    )
    .with_info(CONNECTOR_EMAIL_IDENTITY_INFO)
    .configure(
        lambda builder: builder
        .with_icon(IconPaths.connector_icon(Connectors.GITHUB.value))
        .with_realtime_support(False)
        .add_documentation_link(DocumentationLink("Github API Docs", "https://docs.github.com/en", "docs"))
        .add_documentation_link(DocumentationLink("Pipeshub Documentation", "https://docs.pipeshub.com/connectors/github/github", "pipeshub"))
        .with_sync_strategies([SyncStrategy.SCHEDULED, SyncStrategy.MANUAL])
        .with_sync_support(True)
        .add_filter_field(FilterField(
            name=SyncFilterKey.REPO_IDS.value,
            display_name="Repository",
            description="Select the repository to sync.",
            filter_type=FilterType.SELECT, category=FilterCategory.SYNC,
            option_source_type=OptionSourceType.DYNAMIC,
            required=True,
        ))
        .add_filter_field(branch_filter_field())
        .add_filter_field(updated_since_filter_field())
        .add_filter_field(FilterField(
            name=IndexingFilterKey.ISSUES.value,
            display_name="Index Issues",
            filter_type=FilterType.BOOLEAN, category=FilterCategory.INDEXING, default_value=True,
        ))
        .add_filter_field(FilterField(
            name=IndexingFilterKey.MERGE_REQUESTS.value,
            display_name="Index Pull Requests",
            filter_type=FilterType.BOOLEAN, category=FilterCategory.INDEXING, default_value=True,
        ))
        .add_filter_field(exclude_paths_filter_field())
        .add_filter_field(include_paths_filter_field())
        .add_filter_field(pinned_revisions_filter_field())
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
        .with_agent_support(False)
    )
    .build_decorator()
)
class GithubConnector(GitHubTeamsConnector):
    """Personal GitHub connector.

    Permission model:
      - No GitHub user directory is synced.
      - An internal ``AppUserGroup`` (name: ``ConnectorGroup``, scoped by
        ``connector_id``) is materialized once per sync. The connector's
        creator is the sole USER -> GROUP member edge.
      - Every repo / work-items / PRs / code-repository ``RecordGroup``
        receives a GROUP permission edge pointing at that internal group,
        instead of per-collaborator edges.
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
            logger, data_entities_processor, data_store_provider,
            config_service, connector_id, scope, created_by,
        )
        self.app = GithubApp(connector_id)
        self.connector_name = Connectors.GITHUB.value
        # Replace the default ProjectsSync with the personal variant so repo
        # discovery and permission-building route through ConnectorGroup.
        self.projects = GitHubPersonalProjectsSync(self)
        self.issues = GitHubPersonalIssuesSync(self)
        self.label_attributes = LabelAttributes(self)
        self.repo_scope.hides_by_grants = False  # app-level: every record is readable to the connector's users

    def creator_user_permission(self) -> Permission | None:
        """Override: emit a GROUP permission on the shared ConnectorGroup.

        The team connector grants the creator direct USER access on repos as
        a fallback; the personal connector instead routes every record-group
        permission through the single internal ``AppUserGroup``
        (``ConnectorGroup``) materialized by ``ensure_connector_group_permission``,
        so that granting/revoking access to all synced content is a single-edge
        operation, not an N-record fan-out.
        """
        return self._connector_group_permission

    def connector_declaration(self) -> ConnectorDeclaration | None:
        return GITHUB_DECLARATION

    @reports_failed_sync("GitHub")
    async def run_sync(self) -> None:
        """Sync every repo the configured account reaches; skip org member/email sync."""
        self.record_sync_point.org_id = self.data_entities_processor.org_id
        await self.repos.timestamps.cancel()
        await self.runtime.refresh_token_if_needed()
        self.logger.info("Starting GitHub Personal sync")
        # Read strictly: a saved row the lenient read skips (an empty operator, no type) would read as absent, and an Include row that reads as absent
        # reads as "the admin removed the entries": the repository would be widened to every file. An unreadable row stops the run.
        try:
            self.sync_filters, self.indexing_filters = await load_connector_filters(
                self.config_service, "github", self.connector_id, self.logger, strict=True,
            )
        except FilterSettingsUnavailableError as why:
            raise explained(why) from why
        self.repos.forget_targets()  # the saved pins now apply: an earlier run's targets must not answer reads before each repository runs
        self._require_scope_filter()
        # Force a fresh ConnectorGroup upsert each run so re-runs after the
        # creator email is rotated pick up the new identity instead of
        # reusing a stale cached permission.
        self._connector_group_permission = None

        if not self.creator_email and self.created_by:
            await self._load_creator_email()

        if not self.creator_email:
            self.logger.warning(
                "GitHub Personal connector %s: no creator email — "
                "record groups will sync without user permissions",
                self.connector_id,
            )
        else:
            await self.ensure_creator_user_app_relation()

        self.logger.info("Starting sync of GitHub repositories")
        await self.projects.sync_all_repos()
        self.repos.timestamps.schedule()
        if self.projects.failures:
            raise GitHubSyncIncompleteError(
                "GitHub Personal sync did not complete: " + "; ".join(self.projects.failures[:10])
            )

    async def run_incremental_sync(self) -> None:
        await self.run_sync()

    async def reindex_records(self, records: list[Record]) -> None:
        try:
            await super().reindex_records(records)
        finally:
            changed = self.label_attributes.take_reindexed(records)
        if not await self.label_attributes.write_claims(changed):
            raise LabelValuesUnwrittenError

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
        """
        Factory method to create a Github connector instance.

        Args:
            logger: Logger instance
            data_store_provider: Data store provider for database operations
            config_service: Configuration service for accessing credentials

        Returns:
            Initialized GithubConnector instance
        """
        return GithubConnector(
            logger, data_entities_processor, data_store_provider,
            config_service, connector_id, scope, created_by,
        )
