"""Withdrawing the GitLab users who left the configured projects.

A linked user whose GitLab id no configured project's own ``members/all`` lists any more has no access to anything
this connector stores. One read that looks complete is no proof of that: offset paging skips a row when the membership
changes mid-read, and GitLab answers ``200 []`` to a token below the required role. So a link goes, with its grants,
only when two complete reads in separate runs agree, the earlier one ended before the later one began, and many at
once wait for the mass hold (``absent_accounts_due``).

The withdrawal is connector-wide, so a run judges only when every configured project's members were read: judged
against the others, a member of an unread project would lose that project's records, which are kept. An earlier read
still counts after projects were taken out of the selection (absent from every project of a larger set is absent from
every project of the smaller one), not after one was added: the added project has been read once.
"""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from app.connectors.sources.atlassian.core.people import (
    WITHDRAW_CONFIRMATIONS,
    WITHDRAW_HOLD_KEY,
    absent_accounts_due,
)
from app.services.notification.types import (
    NotificationOutcome,
    NotificationSeverity,
    NotificationType,
)
from app.utils.error_class import log_failure, log_skipped_failure
from app.utils.logging_fields import log_event
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from app.connectors.sources.gitlab.users import UsersSync

ABSENCE_KEY = "gitlab-members-absent"
HOLD_TOLD_KEY = "gitlab-withdrawals-held-told"
SCOPE_NARROWED_KEY = "/services/connectors/{connector_id}/gitlabScopeNarrowed"
WITHDRAW_CHUNK = 1000
# Set on the absence record when the hold could not be cleared for it: the next run clears the hold first.
HOLD_STALE = "holdStale"
# Two runs' reads must be this far apart: their start and end times come from different replicas' clocks.
READ_GAP_MS = 60_000
ABSENCE_RECORD_MAX_AGE_MS = 7 * 24 * 60 * 60 * 1000
_CREATOR_PREFIX = "creator_"


def _covers(earlier: object, now: str) -> bool:
    """Whether an earlier read's projects (``,``-joined; a GitLab path holds no comma) include every project read now."""
    return isinstance(earlier, str) and set(now.split(",")) <= set(earlier.split(","))


def stand_in(link: Any) -> SimpleNamespace:  # noqa: ANN401
    """The link withdrawn under no source account: a user who may hold a creator stand-in on a token id must not be
    recorded as having held that account, or their own account listed later reads as the address changing hands."""
    return SimpleNamespace(id=link.id, source_user_id=f"{_CREATOR_PREFIX}stale_{link.id}", email=link.email)


class LeaverWithdrawal:
    """One run's withdrawal of the users the configured project no longer lists. Changes nothing unless every member
    read of the run returned rows, the token's account is known, and the remembered token ids were read."""

    def __init__(self, users: UsersSync, listed_ids: set[str]) -> None:
        self.users = users
        self.c = users.c
        self.logger = users.logger
        self.listed_ids = listed_ids

    async def run(self) -> None:
        c = self.c
        processor = c.data_entities_processor
        if await processor.skips_permission_writes(c.connector_id) or not self._guards_hold():
            return
        try:
            stand_in_keys, authenticator_key = await self._possible_creator_users()
            links = await processor.get_app_user_links(c.connector_id)
        except Exception as e:
            log_skipped_failure(self.logger, "gitlab.users.leavers_read_failed", e, include_error_text=False)
            c.note_sync_problem("members who left: the linked users could not be read")
            return
        tokens = c.current_token_ids()
        members = self.users._project_member_ids
        absent = [
            link for link in links
            if isinstance(link.source_user_id, str) and link.source_user_id
            and not link.source_user_id.startswith(_CREATOR_PREFIX)
            and link.source_user_id not in tokens
            # The creator who gets the token's view passes the gate to it through this link.
            and not (c._creator_token_view and link.id == authenticator_key)
            and link.source_user_id not in members
        ]
        narrowed = await self._narrow_scope_once(absent, stand_in_keys)
        if narrowed is None:
            return
        absent = [link for link in absent if link.id not in narrowed]
        await self._withdraw_confirmed(absent, len(links), stand_in_keys)

    def _guards_hold(self) -> bool:
        """Whether this run may judge leavers. A configured project's run that may not says why, so the step is never
        skipped silently."""
        u, c = self.users, self.c
        if u._configured_projects is None or c.run_state.rejected is not None:
            return False
        unknown = (
            "a configured project's member list was not read completely" if not (
                u._member_ids_complete and u._project_rows_complete and u._project_member_ids
                and u._project_read_started is not None and u._project_read_ended is not None)
            else "the account the connector signs in as could not be read" if not c._token_account_known
            else "the accounts the connector signed in as before could not be read" if c._remembered_token_ids is None
            else ""
        )
        if unknown and u._members_refused and not u._members_unread and c._token_account_known and (
                c._remembered_token_ids is not None):
            # Only configured projects GitLab refused for good (deleted, moved, no longer readable) went unread. The run
            # already names them to the admin and removes their content; failing every run until the filter changes
            # would also hold back that removal.
            self.logger.warning("Members who left are not checked this sync: a configured project was refused.")
            return False
        if unknown:
            c.note_sync_problem(f"members who left: not checked this sync, as {unknown}")
            return False
        return True

    async def _possible_creator_users(self) -> tuple[set[str], str | None]:
        """The user keys of whoever authenticated the connector and whoever created it: either may hold a creator
        stand-in on a token id this run cannot name. Raises when either cannot be read."""
        c = self.c
        processor = c.data_entities_processor
        authenticator = await processor.get_app_authenticator_user(c.connector_id, c.created_by) or {}
        authenticator_key = authenticator.get("_key") or authenticator.get("id")
        creator = (await processor.get_user_by_user_id(c.created_by, raise_on_error=True, org_id=processor.org_id)
                   if c.created_by else None)
        keys = {str(k) for k in (authenticator_key, getattr(creator, "id", None)) if k}
        return keys, str(authenticator_key) if authenticator_key else None

    async def _narrow_scope_once(self, absent: list, stand_in_keys: set[str]) -> set[str] | None:
        """Once per connector, unlink the users linked before only group walks linked them: they never read anything
        this connector stores, so they go as no account and are not leavers. Their grants stay: this one read cannot
        tell them from a member it missed, and the only per-user grants on these records, confidential issues', are
        judged by the re-check of those issues. Returns the user keys unlinked; None when the run must not judge
        leavers."""
        c = self.c
        path = SCOPE_NARROWED_KEY.format(connector_id=c.connector_id)
        try:
            done = await c.config_service.get_config(path, use_cache=False, raise_on_error=True)
        except Exception as e:
            log_skipped_failure(self.logger, "gitlab.users.scope_marker_read_failed", e, include_error_text=False)
            c.note_sync_problem("members who left: could not read whether the user scope was narrowed")
            return None
        if done:
            return set()
        outside = [link for link in absent if link.source_user_id in self.listed_ids]
        try:
            for i in range(0, len(outside), WITHDRAW_CHUNK):
                await c.data_entities_processor.withdraw_app_user_access(
                    c.connector_id, [stand_in(link) for link in outside[i:i + WITHDRAW_CHUNK]],
                )
        except Exception as e:
            log_skipped_failure(self.logger, "gitlab.users.scope_narrowing_failed", e, include_error_text=False)
            c.note_sync_problem("members who left: users linked through other GitLab groups could not be unlinked")
            return None
        if outside:
            log_event(self.logger, "gitlab.users.scope_narrowed", users=len(outside))
            # This run cannot tell who was linked only through other groups from a member who just left the project.
            users = "1 user" if len(outside) == 1 else f"{len(outside)} users"
            await self._notify(
                "unlinked users outside the project",
                f"{users} linked through GitLab groups but not members of project "
                f"{', '.join(self.users._configured_projects or [])} are no longer linked to this connector. Those "
                "who never were members could not open any of its records; anyone who just left it lost that access.",
            )
        try:
            # Set once, never rewritten: False only means another run has already set it.
            await c.config_service.create_config_if_absent(path, True)
        except Exception as e:
            log_failure(self.logger, "gitlab.users.scope_marker_write_failed", e, include_error_text=False)
            # The next run narrows again; whoever this one unlinked is no longer linked, so is not counted again.
            c.note_sync_problem("members who left: that the user scope was narrowed could not be saved")
        return {link.id for link in outside}

    async def _withdraw_confirmed(self, absent: list, linked: int, stand_in_keys: set[str]) -> None:
        c, u = self.c, self.users
        point = c.record_sync_point
        started, ended = u._project_read_started, u._project_read_ended
        project = ",".join(u._configured_projects or [])
        absent_now = {link.source_user_id for link in absent}
        try:
            prev = await point.read_sync_point(ABSENCE_KEY) or {}
        except Exception as e:
            log_skipped_failure(self.logger, "gitlab.users.absence_record_read_failed", e, include_error_text=False)
            c.note_sync_problem("members who left: the previous member read could not be loaded")
            return
        if prev and int(prev.get("readStarted") or 0) >= started:
            # A run that read later has already judged; this older read must not undo or repeat it.
            log_event(self.logger, "gitlab.users.absence_judged_by_later_run")
            return
        now = get_epoch_timestamp_in_ms()
        prev_counts = False
        overlapping = False
        expired = False
        if prev:
            prev_ended = int(prev.get("readEnded") or 0)
            if not _covers(prev.get("project"), project) or now - prev_ended > await self._max_record_age_ms():
                log_event(self.logger, "gitlab.users.absence_record_expired", level=logging.WARNING)
                prev, expired = {}, True
            elif prev_ended + READ_GAP_MS >= started:
                overlapping = True
            else:
                prev_counts = True
        try:
            prev_ids = {str(i) for i in json.loads(prev.get("ids") or "[]")}
        except (TypeError, ValueError):
            log_event(self.logger, "gitlab.users.absence_record_expired", level=logging.WARNING)
            prev, prev_ids, prev_counts, overlapping, expired = {}, set(), False, False, True
        confirmed = absent_now & prev_ids if prev_counts else set()
        # A read too close to the stored one is the same read: the stored one stays, less whoever this one lists, so
        # runs a minute apart still meet a read far enough back.
        record = {**prev, "ids": json.dumps(sorted(prev_ids & absent_now))} if overlapping else {
            "ids": json.dumps(sorted(absent_now)), "readStarted": started, "readEnded": ended, "project": project,
        }
        record[HOLD_STALE] = None  # a sync point's fields merge; None removes the field
        hold_reset_failed = False
        if expired or prev.get(HOLD_STALE) or (overlapping and prev_ids - absent_now):
            # The hold counted the reads behind a discarded record, or a run in a row missed members this one lists:
            # they count no more. Cleared before the record is written; if it cannot be, the record says so and the
            # next run clears it first.
            try:
                await point.update_sync_point(WITHDRAW_HOLD_KEY, {"accounts": "[]", "seen": 0, "since": 0})
            except Exception as e:
                log_failure(self.logger, "gitlab.users.withdrawal_hold_failed", e, include_error_text=False)
                c.note_sync_problem("members who left: not removed this sync, as whether too many are missing at "
                                    "once could not be saved")
                record[HOLD_STALE] = hold_reset_failed = True
        try:
            await point.update_sync_point(ABSENCE_KEY, record)
        except Exception as e:
            log_failure(self.logger, "gitlab.users.absence_record_write_failed", e, include_error_text=False)
            c.note_sync_problem("members who left: this member read could not be recorded")
            return
        if hold_reset_failed:
            return
        if overlapping:
            # Two reads that overlapped can miss the same member through one change: they are one read.
            log_event(self.logger, "gitlab.users.absence_reads_overlap")
            return
        try:
            due, _ = await absent_accounts_due(point, absent_now, linked, now)
        except Exception as e:
            log_failure(self.logger, "gitlab.users.withdrawal_hold_failed", e, include_error_text=False)
            c.note_sync_problem("members who left: not removed this sync, as whether too many are missing at once "
                                "could not be read")
            return
        await self._tell_hold(holding=bool(absent_now) and not due, absent=len(absent_now), linked=linked)
        gone = [link for link in absent if link.source_user_id in confirmed] if due else []
        if not gone:
            return
        retired = c.retired_token_ids() or set()

        def as_withdrawn(link: Any) -> Any:  # noqa: ANN401
            # A link on a former token id under an address GitLab never showed for that account is a stub the creator
            # was given, not the account's own user: no account is recorded as theirs.
            stub = link.source_user_id in retired and str(link.email or "").strip().lower() not in (
                c.retired_token_addresses(link.source_user_id))
            return stand_in(link) if stub or link.id in stand_in_keys else link

        try:
            for i in range(0, len(gone), WITHDRAW_CHUNK):
                await c.data_entities_processor.withdraw_app_user_access(
                    c.connector_id, [as_withdrawn(link) for link in gone[i:i + WITHDRAW_CHUNK]], drop_grants=True,
                )
        except Exception as e:
            log_failure(self.logger, "gitlab.users.leavers_withdraw_failed", e, include_error_text=False)
            c.note_sync_problem("members who left: their access could not be removed; the next sync tries again")
            return
        log_event(self.logger, "gitlab.users.leavers_withdrawn", users=len(gone))

    async def _max_record_age_ms(self) -> int:
        """How old the previous read may be: a week, or two schedule intervals for a connector that syncs less often."""
        c = self.c
        try:
            config = await c.config_service.get_config(f"/services/connectors/{c.connector_id}/config") or {}
            sync = config.get("sync") or {}
            minutes = int((sync.get("scheduledConfig") or {}).get("intervalMinutes") or 0)
            if str(sync.get("selectedStrategy", "")).upper() != "SCHEDULED":
                minutes = 0
        except Exception:
            minutes = 0
        return max(ABSENCE_RECORD_MAX_AGE_MS, 2 * minutes * 60_000)

    async def _tell_hold(self, *, holding: bool, absent: int, linked: int) -> None:
        """Tell the owner once per hold, however often the missing set changes while it lasts. Never raises."""
        point = self.c.record_sync_point
        try:
            told = bool((await point.read_sync_point(HOLD_TOLD_KEY) or {}).get("told"))
            if holding and not told:
                log_event(
                    self.logger, "gitlab.users.withdrawals_held", level=logging.WARNING,
                    accounts_missing=absent, accounts_linked=linked,
                )
                # Told once the broker takes it: a notice lost on the way is sent again by the next held run.
                outcome = await self.c.notify_and_wait(
                    type=NotificationType.CONNECTOR_WARNING,
                    severity=NotificationSeverity.WARNING,
                    title=self.c._notification_title("held back removing many users"),
                    message=(
                        f"{absent} of {linked} linked GitLab users are missing from the project's member list. They "
                        f"keep their access until {WITHDRAW_CONFIRMATIONS} syncs in a row agree: check that the "
                        "connector's account can list the project's members."
                    ),
                )
                if outcome is NotificationOutcome.SENT:
                    await point.update_sync_point(HOLD_TOLD_KEY, {"told": True})
            elif not holding and told:
                await point.update_sync_point(HOLD_TOLD_KEY, {"told": False})
        except Exception as e:
            log_failure(self.logger, "gitlab.users.hold_notice_failed", e, include_error_text=False)

    async def _notify(self, event: str, message: str) -> None:
        try:
            await self.c.notify(
                type=NotificationType.CONNECTOR_WARNING,
                severity=NotificationSeverity.WARNING,
                title=self.c._notification_title(event),
                message=message,
            )
        except Exception as e:
            self.logger.warning("Could not send the notice %r: %s", event, type(e).__name__)
