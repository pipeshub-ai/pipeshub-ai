"""One sync's label attributes for the GitHub connectors (personal and teams): the definitions pass and the values of each issue.

The pass reads every label of every repository in scope and saves them as the connector's catalog scope, once per run
and before the first issue page is built. Saving is all or nothing: a repository whose labels could not be read, or a
scope that was not resolved completely, would drop attributes the catalog still holds, so the stored catalog is then
left as it was and this run's issues keep the values they hold.

The pass runs only while records are written with their values, and only when the account can pay for it without
spending the calls GitHub sync already owes on it. An issue stored while a pass that ran could not tell its values is
owed: the issue sweep then holds its watermark, so the next sync lists the issue again. A pass that waited for budget
owes nothing: holding every watermark would make the next run re-list every repository and spend more of the budget the
pass waited for, so those issues are stored with their values unknown and the keys are not marked ``indexed``.

With the claim writer on, an issue's upsert records only the version it was read at, and its values are written after
it as chunk 1 claims. An issue whose values could not be told stores an empty map, so its version moves past its claims
and its values read as unknown, never as the ones it held. The keys read ``indexed`` only after a run that listed every
fetched repository from its first issue and wrote every claim, in that run or an earlier one (``LISTED_WHOLE``).

A save that retypes keys (a catalog renumbered after its history was lost: label keys are always many-valued enums)
leaves every value stored under the old number unknown, and a listing from a watermark never reaches an issue that did
not change. So before that save each retyped repository is marked owed (``REREAD_OWED``, in its issues checkpoint). A
sweep in a run that read the labels drops an owed repository's watermark and saved place and the mark together, so it
lists every issue; one in a run without labels leaves both, so a waiting pass never makes a run re-list a repository.
A sweep from the first issue in such a run stores issues without values, so it marks the repository owed itself. A
place saved with no watermark is therefore always one a run with labels left, and a sweep that reads on from it still
lists every issue.

A repository swept from a watermark since before its values were written (an install that synced before the connector
wrote them) was never listed whole, so its key would never read ``indexed`` without a full sync. A run that read the
labels meets that owe itself, paced: it starts listing such repositories from their first issue until about
``PACED_REREAD_PAGES`` issue pages are started (at least one repository a run), counted from each one's last known
issue total. The rest keep their watermark until a later run.
"""

from __future__ import annotations

import logging
from logging import Logger
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import Connectors
from app.connectors.core.attributes.kit import DefinitionsPass, DefinitionsUnreadable
from app.connectors.core.attributes.type_gen_floor import type_gen_floor
from app.connectors.core.base.connector.failure_notices import ReconnectRequiredError
from app.connectors.sources.github import issue_labels
from app.connectors.sources.github_teams.common.utils import (
    listing_payload,
    resume_fields_to_clear,
    sync_window_start,
)
from app.connectors.sources.github_teams.constants import ISSUE_PAGE_SIZE
from app.connectors.sources.github_teams.issues import IssuesSync
from app.connectors.sources.github_teams.models import GitHubLiterals
from app.models import entities
from app.models.entities import TicketRecord
from app.modules.attributes import keys as attribute_keys
from app.modules.attributes.coverage import BUILDING, INDEXED, CoverageStore
from app.modules.attributes.values_pass import ChunkRead
from app.utils import error_class
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from app.connectors.core.attributes.kit import AttributeKit
    from app.connectors.sources.github_teams.constants import ReindexSkip
    from app.connectors.sources.github_teams.models import RecordUpdate
    from app.models.entities import Record
    from app.sources.external.github.github_async import GhObject


#: In a repository's issues checkpoint: its issues must be listed from the first one by a run that reads the labels.
REREAD_OWED = "labels_reread_owed"
#: In a repository's issues checkpoint: a sweep listed every issue with its values since the mark above was last met.
LISTED_WHOLE = "labels_listed_whole"
_WORK_ITEMS = "-work-items"
#: Issue pages (of ``ISSUE_PAGE_SIZE``) a run starts re-reading for repositories never listed whole; a small share of the
#: 5,000 calls an hour GitHub gives a token, so the re-reads never crowd out a sync's own calls.
PACED_REREAD_PAGES = 50


class _BudgetSpent(Exception):
    """A further page of labels would spend a call GitHub sync already owes on the account."""


class LabelAttributes:
    def __init__(self, connector: Any) -> None:  # noqa: ANN401
        self.c = connector
        self._reindexed: dict[str, TicketRecord] = {}  # changed issues a reindex is storing, by external id
        # The pass each issue's values were read under, until its claims are written: a sync that starts meanwhile
        # replaces ``found``, and a claim stamped with its generation would pass a read made before a retype as current.
        # Not cleared by ``reset``, which is that sync starting.
        self._read_under: dict[str, DefinitionsPass] = {}
        self.reset()

    def reset(self) -> None:
        """A new run: the next issue page reads the definitions again."""
        self.attempted = False
        self.deferred = False  # the pass waited for budget this run
        self._spare_pages: int | None = None  # calls left for pages past each repository's first; None: not counted
        self.found: DefinitionsPass | None = None
        # Repositories whose issues this run listed whole (from the first issue, not from a watermark or a saved
        # place) and stored with their values; coverage needs every fetched one.
        self.listed_whole: set[str] = set()
        # Repositories an earlier run listed whole (``LISTED_WHOLE``) whose sweep this run completed.
        self.covered: set[str] = set()
        # Issues groups whose owe this run met by dropping the watermark: their sweep lists from the first issue.
        self.owe_met: set[str] = set()
        self._paced_pages = 0  # issue pages this run's paced re-reads were counted at
        self.claims_unwritten = False
        self.claim_write_failures = 0  # counted, so a sweep can tell a failure of its own from another repository's
        self._unvalued: set[str] = set()  # issues stored this run without their values (claim writer only)
        self.unvalued_stored = 0  # counted, so a sweep can tell whether it stored an issue without its values

    def kit(self) -> AttributeKit:
        name = self.c.connector_name
        return issue_labels.attribute_kit_for(self.c.connector_id, getattr(name, "value", str(name)))

    async def load(self, repos: Iterable[GhObject], *, complete: bool) -> None:
        self.attempted = True
        self.found = None
        repos = list(repos)
        if not complete:
            log_event(self.c.logger, "github.labels.scope_incomplete", level=logging.WARNING,
                      connector_id=self.c.connector_id, repos=len(repos))
            return
        # The catalog names each repository and its labels to every reader of the connector, so it is open only where
        # the connector says every record is readable by all its users regardless of grants (the personal connector).
        shown = getattr(self.c.repo_scope, "hides_by_grants", True) is False
        definitions = []
        for repo in repos:
            if getattr(repo, "has_issues", True) is False:
                continue
            try:
                labels = await self._read(repo)
            except _BudgetSpent:
                self._defer(repos=len(repos), calls=len(definitions) + 1, spare=0)
                return
            if labels is None:
                return
            definitions.append(issue_labels.repository_definition(
                repo.id, str(getattr(repo, "full_name", "") or ""), labels, shown_to_every_reader=shown,
            ))
        try:
            found = await self.kit().register(self.c.config_service, self.c.data_entities_processor.org_id, definitions,
                                              floor=type_gen_floor(self.c.data_entities_processor.data_store_provider, self.c.connector_id, self.c.data_entities_processor.org_id),
                                              before_retype=self._owe_retyped_values if self.claims_on() else None,
                                              options_lost=self._owe_retyped_values if self.claims_on() else None)
        except Exception as e:
            error_class.log_failure(self.c.logger, "github.labels.register_failed", e, include_error_text=False,
                                    connector_id=self.c.connector_id, repos=len(definitions))
            return
        if found.left_out or found.refused:
            log_event(self.c.logger, "github.labels.not_all_registered", level=logging.WARNING,
                      connector_id=self.c.connector_id, definitions=len(found.definitions),
                      left_out=found.left_out, refused=found.refused)
        self.found = found

    async def _owe_retyped_values(self, keys: frozenset[str]) -> None:
        """Before the save that retypes ``keys``, or drops a label they listed (GitHub removes a deleted label from every
        issue, and its docs do not say the issues' ``updated_at`` moves): each one's repository is listed from its first issue at its next
        sweep. Stored in its issues checkpoint, so a run cut off after this still owes it; a write that fails fails the
        save, and the next pass sees the change again."""
        repo_ids = sorted({attribute_keys.parse_key(k).parts[-1] for k in keys})
        for repo_id in repo_ids:
            await self.c.record_sync_point.update_sync_point(
                IssuesSync._checkpoint_key(f"{repo_id}{_WORK_ITEMS}"), {REREAD_OWED: True, LISTED_WHOLE: None})
        log_event(self.c.logger, "github.labels.reread_owed", connector_id=self.c.connector_id, repos=len(repo_ids))

    async def sweep_checkpoint(self, group_id: str, checkpoint: dict[str, Any]) -> dict[str, Any]:
        """The issues checkpoint a sweep starts from, after meeting or noting what the repository is owed (see the
        module docstring). A write that fails raises, so the sweep does not run on a mark it could not keep."""
        if not group_id.endswith(_WORK_ITEMS) or not entities.writes_values(self.c.connector_name) or not self.claims_on():
            return checkpoint
        if checkpoint.get(LISTED_WHOLE) and sync_window_start(self.c.sync_filters) is not None:
            # Before the sweep, so one that fails cannot leave the mark: the listing starts at the window (or from a
            # watermark behind one) and never reaches the issues last changed before it, so once the window is lifted
            # the repository is listed whole again before it counts.
            checkpoint = await self.drop_listed_whole(group_id, checkpoint)
        if self.found is None:
            if checkpoint.get(GitHubLiterals.LAST_SYNC_TIME.value) is not None or checkpoint.get(REREAD_OWED):
                return checkpoint
            change: dict[str, Any] = {REREAD_OWED: True, LISTED_WHOLE: None}
        elif not checkpoint.get(REREAD_OWED) and not self._paced(group_id, checkpoint):
            return checkpoint
        elif group_id.removesuffix(_WORK_ITEMS) in self.found.fetched:
            change = {REREAD_OWED: None, LISTED_WHOLE: None, GitHubLiterals.LAST_SYNC_TIME.value: None,
                      **resume_fields_to_clear(None)}
        else:
            change = {REREAD_OWED: None}  # past the fetched window: no read of its issues writes its values
        await self.c.record_sync_point.update_sync_point(IssuesSync._checkpoint_key(group_id), change)
        if GitHubLiterals.LAST_SYNC_TIME.value in change:
            self.owe_met.add(group_id)
            log_event(self.c.logger, "github.labels.reread_started", connector_id=self.c.connector_id,
                      repo_id=group_id.removesuffix(_WORK_ITEMS))
        return {**checkpoint, **change}

    async def drop_listed_whole(self, group_id: str, checkpoint: dict[str, Any]) -> dict[str, Any]:
        """``checkpoint`` without ``LISTED_WHOLE``, stored: the repository has issues whose values no sweep since the mark
        read, so it counts again only once a sweep lists it from its first issue."""
        if not checkpoint.get(LISTED_WHOLE):
            return checkpoint
        await self.c.record_sync_point.update_sync_point(IssuesSync._checkpoint_key(group_id), {LISTED_WHOLE: None})
        return {**checkpoint, LISTED_WHOLE: None}

    def _paced(self, group_id: str, checkpoint: dict[str, Any]) -> bool:
        """Whether this run starts listing from its first issue a fetched repository swept from a watermark that was
        never listed whole (see the module docstring), within this run's ``PACED_REREAD_PAGES``. Not under a sync
        window: its listing starts at the window, never lists the repository whole, and would be re-read every run."""
        if (self.found is None or checkpoint.get(LISTED_WHOLE) or sync_window_start(self.c.sync_filters) is not None
                or checkpoint.get(GitHubLiterals.LAST_SYNC_TIME.value) is None
                or group_id.removesuffix(_WORK_ITEMS) not in self.found.fetched):
            return False
        # The listing pages through pull requests too, while the total counts issues only; the highest number, which
        # issues and pull requests share, bounds both.
        counts = [n for n in (checkpoint.get(GitHubLiterals.ISSUE_TOTAL.value), checkpoint.get(GitHubLiterals.ISSUE_TOP.value))
                  if isinstance(n, int) and n > 0]
        pages = max(1, -(-max(counts) // ISSUE_PAGE_SIZE)) if counts else 1
        if self._paced_pages and self._paced_pages + pages > PACED_REREAD_PAGES:
            return False
        self._paced_pages += pages
        log_event(self.c.logger, "github.labels.reread_paced", connector_id=self.c.connector_id,
                  repo_id=group_id.removesuffix(_WORK_ITEMS), pages=pages)
        return True

    async def sweep_done(self, repo: GhObject, checkpoint: dict[str, Any], *, from_first: bool,
                         claims_written: bool) -> None:
        """A sweep of ``repo`` that started from ``checkpoint`` completed: listed from the first issue with this run's
        values and every claim of its own written (``claims_written``; another repository's failure is not its), it is
        marked listed whole; one that only read on from a watermark counts if an earlier sweep was."""
        if self.found is None or not self.claims_on():
            return
        repo_id = str(repo.id)
        if sync_window_start(self.c.sync_filters) is not None:
            # An issue the windowed listing never reaches may hold a value read before the window was set or narrowed
            # (``sweep_checkpoint`` already dropped the mark).
            return
        if not from_first:
            if checkpoint.get(LISTED_WHOLE):
                self.covered.add(repo_id)
            return
        self.listed_whole.add(repo_id)
        if claims_written and not checkpoint.get(LISTED_WHOLE):
            await self.c.record_sync_point.update_sync_point(
                IssuesSync._checkpoint_key(f"{repo_id}{_WORK_ITEMS}"), {LISTED_WHOLE: True})

    async def affordable(self, repos: Iterable[GhObject]) -> bool:
        """Whether the account can pay for one page of labels per repository without spending the calls GitHub sync
        already owes on it (an unreadable ledger counts as a full window, so the pass then waits). What is left over
        pays for the further pages, which only the read shows; the pass waits too once it runs out."""
        repos = list(repos)
        calls = sum(1 for r in repos if getattr(r, "has_issues", True) is not False)
        git = getattr(getattr(self.c, "repos", None), "git", None)
        if calls == 0 or git is None:
            return True
        window = git._account_window()
        spare = window.usable_now - await git._outstanding(window)
        if spare >= calls:
            self._spare_pages = spare - calls
            return True
        self._defer(repos=len(repos), calls=calls, spare=max(spare, 0))
        return False

    def _defer(self, *, repos: int, calls: int, spare: int) -> None:
        self.deferred = True
        log_event(self.c.logger, "github.labels.pass_deferred", level=logging.WARNING,
                  connector_id=self.c.connector_id, repos=repos, calls=calls, spare=spare)

    async def _read(self, repo: GhObject) -> list[Mapping[str, Any]] | None:
        c = self.c

        async def page(number: int) -> Any:  # noqa: ANN401
            if number > 1 and self._spare_pages is not None:
                if self._spare_pages <= 0:
                    raise _BudgetSpent
                self._spare_pages -= 1
            return await c.runtime.ds_call(c.data_source.list_labels, repo.owner.login, repo.name,
                                           per_page=issue_labels.LABELS_PAGE_SIZE, page=number)

        try:
            return await issue_labels.read_repository_labels(page)
        except ReconnectRequiredError:
            raise
        except (issue_labels.LabelsUnread, DefinitionsUnreadable) as e:
            error_class.log_failure(c.logger, "github.labels.unread", e, include_error_text=False,
                                    connector_id=c.connector_id, repo_id=repo.id)
            return None

    def values(self, repo: GhObject, issue_payload: Mapping[str, Any]) -> dict[str, Any] | None:
        """An issue's label values by catalog key; None leaves what the record holds (nothing read this run, or the
        repository past the fetched window)."""
        if not entities.writes_values(self.c.connector_name) or self.found is None:
            return None
        definition = self.found.fetched.get(str(repo.id))
        if definition is None or not issue_labels.labels_readable(issue_payload):
            return None
        return self.kit().values(issue_labels.issue_record(repo.id, issue_payload), {str(repo.id): definition})

    def values_owed(self, repo: GhObject, issue_payload: Mapping[str, Any]) -> bool:
        """Whether storing this issue leaves values unwritten that a later read must write: records are written with
        values, and this run has no definitions because the pass failed or saw an incomplete scope, or the issue's
        repository is fetched and its labels cannot be read. A repository past the fetched window owes nothing: no
        read of its issues would write its values. Nor does a pass that waited for budget: re-listing every repository
        next run would spend the budget it waited for."""
        if not entities.writes_values(self.c.connector_name):
            return False
        if self.found is None:
            return not self.deferred
        return str(repo.id) in self.found.fetched and not issue_labels.labels_readable(issue_payload)

    def claims_on(self) -> bool:
        try:
            return entities.writes_claims(Connectors(getattr(self.c.connector_name, "value", self.c.connector_name)))
        except ValueError:
            return False

    def set_values(self, repo: GhObject, issue_payload: Mapping[str, Any], ticket: TicketRecord) -> None:
        found = self.found
        values = self.values(repo, issue_payload)
        claims = entities.writes_claims(ticket.connector_name)
        self._read_under.pop(ticket.external_record_id, None)
        if values is None and claims:
            # The upsert then records this read's version and no claim follows: the values read as unknown.
            values = {}
            self._unvalued.add(ticket.external_record_id)
            self.unvalued_stored += 1
        elif values is not None and claims and found is not None:
            self._read_under[ticket.external_record_id] = found
        ticket.source_attributes = values

    async def write_claims(self, records: Iterable[Record]) -> bool:
        """Chunk 1 claims of the issues just upserted, at the version each was read at. False when the write failed:
        the issues' values are then unknown and the batch must be read again."""
        tickets = [r for r in records if isinstance(r, TicketRecord) and r.source_attributes is not None
                   and entities.writes_claims(r.connector_name)]
        read = [t for t in tickets if t.external_record_id not in self._unvalued]
        self._unvalued.difference_update(t.external_record_id for t in tickets)
        # Each issue with the keys and generation of the pass its values were read under, never the current one.
        by_pass: dict[int, tuple[DefinitionsPass, list[TicketRecord]]] = {}
        for ticket in read:
            found = self._read_under.pop(ticket.external_record_id, None)
            if found is not None:
                by_pass.setdefault(id(found), (found, []))[1].append(ticket)
        written = True
        for found, batch in by_pass.values():
            if not await self.kit().write_first_chunk(
                self.c.data_entities_processor.data_store_provider, found.fetched.values(),
                [ChunkRead(t.id, t.source_attributes or {}, int(t.source_version or t.source_updated_at or 0),
                           found.read_gen) for t in batch],
                self.c.logger,
            ):
                written = False
        if not written:
            self.claims_unwritten = True
            self.claim_write_failures += 1
        return written

    def await_reindex(self, ticket: Record) -> None:
        """A changed issue a reindex is about to store: its claims follow the upsert (``GitHubTeamsConnector.reindex_records``)."""
        if isinstance(ticket, TicketRecord) and entities.writes_claims(ticket.connector_name):
            self._reindexed[ticket.external_record_id] = ticket

    def take_reindexed(self, records: Iterable[Record]) -> list[TicketRecord]:
        found = (self._reindexed.pop(r.external_record_id, None) for r in records)
        return [t for t in found if t is not None]

    async def _demote_indexed(self) -> None:
        """Every ``indexed`` key back to ``building``, for a run under a sync window with no definitions to record
        coverage against (the pass waited, failed, or saw an incomplete scope)."""
        try:
            await CoverageStore(self.c.config_service).update(
                self.c.data_entities_processor.org_id, self.c.connector_id,
                lambda current: {k: BUILDING if v == INDEXED else v for k, v in current.items()})
        except Exception as e:
            error_class.log_failure(self.c.logger, "github.labels.coverage_failed", e, include_error_text=False,
                                    connector_id=self.c.connector_id)

    async def record_coverage(self) -> None:
        """Chunk 1's keys are ``indexed`` once every fetched repository was listed whole, in this run or an earlier
        one since its last retype, and this run wrote every claim; otherwise a key not read stays out of ``indexed``.
        Nothing is recorded without this run's definitions."""
        if not self.claims_on():
            return
        if self.found is None:
            if sync_window_start(self.c.sync_filters) is not None:
                await self._demote_indexed()
            return
        # A window set after the keys were indexed, or a relative one that moved since, leaves issues no run reads
        # again: their keys must not keep ``indexed`` through this run, as they would through a merely unfinished one.
        windowed = sync_window_start(self.c.sync_filters) is not None
        complete = (not windowed and not self.claims_unwritten
                    and set(self.found.fetched) <= self.listed_whole | self.covered)
        await self.kit().record_coverage(
            self.c.config_service, self.c.data_entities_processor.org_id, self.found.definitions,
            self.found.fetched.values(), complete=complete, log=self.c.logger, stale=windowed,
        )


class LabelValuesUnwrittenError(Exception):
    """A reindex stored changed issues and could not write their label values, which then read as unknown."""

    def __init__(self) -> None:
        super().__init__("The label values of reindexed issues could not be written; the next sync writes them")


async def load_labels_once(c: Any, logger: Logger) -> None:  # noqa: ANN401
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


class LabelValuesIssuesSync(IssuesSync):
    """``IssuesSync`` that also keeps each issue's labels as catalog attribute values, on both GitHub connectors."""

    def __init__(self, connector: Any) -> None:  # noqa: ANN401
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
