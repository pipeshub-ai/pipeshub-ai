# Copyright (c) 2026 PipesHub Inc.
# Licensed under the PipesHub Enterprise License. See the LICENSE file in this
# ee folder. Free for development, testing and evaluation. Production use needs
# a PipesHub licence key.

"""Google Drive for Workspace: reading who may see what from Google Workspace.

Google groups with their members, the groups a discoverable ("anyone" or domain) share reaches, and the
grants below a folder that turned limited. The free connector keeps listing and syncing drives and files and
calls these methods; without a licence key it reads no Google groups (the processor's licence gate).
"""

import asyncio
import copy
import hashlib
import json
import secrets
from collections.abc import Awaitable, Callable, Collection
from contextvars import ContextVar
from enum import Enum
from functools import partial
from typing import TYPE_CHECKING, Optional

from googleapiclient.errors import HttpError

from app.config.constants.arangodb import (
    FOLDER_MIME_TYPES,
    CollectionNames,
    MimeTypes,
)
from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    PERMISSION_HIERARCHY,
    ReindexSuperseded,
)
from app.connectors.core.base.data_processor.source_accounts import (
    SourceAccountModeUnread,
)
from app.connectors.core.base.data_store.graph_data_store import retry_on_deadlock
from app.connectors.core.base.sync_point.checkpoint_hold import MAX_HELD_RUNS
from app.connectors.sources.google.common.access_problems import (
    AccessProblem,
    classify_access_problem,
)
from app.connectors.sources.google.common.drive_file_fields import (
    DRIVE_WORKSPACE_FILE_GET_FIELDS,
)
from app.connectors.sources.google.common.impersonation import (
    MAX_IMPERSONATION_CANDIDATES,
)
from app.connectors.sources.google.drive.team.drive_access import (
    DrivePermissionBatch,
    item_inherits_parent,
)
from app.connectors.sources.google.drive.utils import drive_full_sync_reconciler
from app.connectors.sources.google.drive.utils.drive_pagination import (
    DrivePageWalk,
    iter_drive_pages,
)
from app.connectors.sources.google.drive.utils.drive_returned import (
    LISTED_IN_FOLDER,
    NOT_SHOWN,
    READ_BY_ID,
    read_returned,
)
from app.connectors.sources.google.drive.utils.folder_filter_utils import (
    APP_WIDE_403_REASONS,
    QUOTA_403_REASONS,
    drive_error_reasons,
    is_permission_denied_403,
    is_unrecognised_403,
    pass_folder_filter,
)
from app.models.entities import (
    AppUser,
    AppUserGroup,
    FileRecord,
    Record,
)
from app.models.permission import EntityType, Permission, PermissionType
from app.services.graph_db.common.record_visibility import (
    RecordVisibility,
    in_connector_trash,
)
from app.sources.external.google.drive.drive import GoogleDriveDataSource
from app.utils.error_class import error_text
from app.utils.time_conversion import get_epoch_timestamp_in_ms, parse_timestamp

if TYPE_CHECKING:
    pass


# Groups holding the enabled people a discoverable share is open to: everyone ("anyone" shares), and one per
# verified domain (domain shares). Ids have no "@", so they are never mistaken for a Workspace group.
ALL_MEMBERS_GROUP_ID = "workspace-members"

DOMAIN_MEMBERS_GROUP_PREFIX = "domain-members:"

# Google's answers, per verified domain D and each other verified domain E, to whether a share with D reaches the
# people of E, and how long one is trusted before it is asked again.
DOMAIN_REACH_SYNC_POINT_PREFIX = "domain_share_reach_"

DOMAIN_REACH_MAX_AGE_MS = 7 * 24 * 60 * 60 * 1000

# A check that learns nothing keeps the last answer; a yes not answered again for this long reaches D's own people only.
DOMAIN_REACH_KEEP_MAX_MS = 30 * 24 * 60 * 60 * 1000

# Files kept per domain to ask that with, and at most this many with the same owners.
REACH_CANDIDATES = 6

REACH_CANDIDATES_PER_OWNER = 2

# The membership digests of the audience groups as last written, so an unchanged group is not written again.
AUDIENCE_DIGESTS_SYNC_POINT_KEY = "audience_group_digests"

# All of them are written again once the last full write is this old: an edge removed in the store, not at the source
# (a person removed and added back), comes back.
AUDIENCE_REWRITE_MAX_AGE_MS = 24 * 60 * 60 * 1000

# On the connector's checkpoint: the shared drives every member has listed again once, so no grant an earlier
# version gave a reader of an item to stand in for their membership is left on the items they can see.
STAND_IN_CLEANUP_SYNC_POINT_KEY = "stand_in_grants_cleared"

STAND_IN_CLEANED_DRIVES = "drives"

# On the connector's checkpoint: the shared drives whose stored root items were compared with the drive once, and how
# far the drive that was stopped partway got.
ROOT_ITEMS_CHECK_SYNC_POINT_KEY = "root_items_checked"

# Items placed again per run; the rest wait for the next run.
ROOT_ITEMS_MAX_CHECKS = 2000

# Descendants checked per run; the rest wait for the next run.
LIMITED_SUBTREE_MAX_CHECKS = 2000


DRIVE_RESTRICTIONS_SYNC_POINT_PREFIX = "shared_drive_restrictions_"

# Stored beside the member groups' digests: the drive's direct members, whom a members-only drive's grants depend on.
DRIVE_DIRECT_MEMBERS_MARK = "drive-members"
# In place of a group's digest when its people are not the ones every item of the drive was written for. No digest equals it.
GROUP_CHANGED_MARK = "changed"
# With a restricted drive nobody synced belongs to: whether the people with a grant on its items are being asked if they
# still open them (absent: never yet, and its marks may be missing), the last item asked about, who needs no question, and
# the item that was the last one at the latest change, with whether the round has come back to the first item since.
# How far the holders of a drive's items were asked (`_ask_who_still_opens`), in a sync point that a full sync keeps: it
# would begin at the first item each time, and the last ones of a large drive would never be reached.
DRIVE_HOLDER_ROUND_SYNC_POINT_PREFIX = "shared_drive_holder_round_"
DRIVE_ASKING_HOLDERS, DRIVE_ASKED_AFTER, DRIVE_SURE_OF = "asking_holders", "asked_after", "sure_of"
DRIVE_ROUND_FROM, DRIVE_ROUND_TURNED, DRIVE_LIMITED_AT = "round_from", "round_turned", "limited_at"
HOLDER_QUESTIONS_A_RUN = 2000

# People of an audience asked whether they can still open a file. Everyone in an audience has the same access, so
# a clean "no" from each of them shows the share is gone; more than one allows for a person who cannot use Drive.
AUDIENCE_PROBES = 3

# Plain members of a shared drive asked for an item's folder when none of its Managers or writers can be, and people of a
# limited folder asked for what is stored below it. More than one allows for a person who just joined.
MEMBERS_ASKED_FOR_A_FOLDER = 3

# People asked at a time whether they can open an item whose stored grants are being settled.
HOLDER_CHECKS = 10

# Set when a drive's items were synced under assumed restrictions: the next answer that has them lists it in full.
DRIVE_RESTRICTIONS_ASSUMED = "assumed"

# On the connector's checkpoint: stored My Drive items whose permission list came back empty, with the runs in a
# row it did, as JSON text of {file id: runs}. After MAX_HELD_RUNS their grants are cut down to what is proven.
EMPTY_LIST_RUNS_SYNC_POINT_KEY = "empty_permission_list_runs"

# Per user: items below a folder they lost whose check of their own access failed, asked again on later runs. Not an
# undecided removal: nothing reported these items removed, so they are never settled as one.
# Items whose sharing nobody synced can read again and whose holders' check failed, asked again on later runs.
HOLDER_RECHECK_SYNC_POINT_KEY = "drive_holder_recheck"
# The kind of a listed check that a drive's round of questions left (`_ask_who_still_opens`): it keeps the round's rule.
ASKED_AS_IN_ROUND = "round"
# The kind of a check of an item whose sharing Drive refused to everybody asked who may read it (`_list_refused_sharing`).
SHARING_REFUSED = "sharing"
# Before the person of a listed check whose own grant could not be written, with the failed runs in a row: "=0=person".
OWED_GRANT = "="
# Items filed nowhere until their folder is known again: id -> its drive and who else to read it as (`_owe_place`).
PLACES_OWED_SYNC_POINT_KEY = "drive_places_owed"
# Among the people of such an entry: the drive the item was filed in before, whose people could not be asked.
WAS_IN = "was_in:"
# How deep folders can lie in a shared drive (Google's limit).
SHARED_DRIVE_MAX_DEPTH = 100
OWED_PLACES_AT_A_TIME = 4  # as many as one person's reads run at a time

# The ids of the items that failed in the listing this task is reading (each user's sync runs in its own task).
_failed_items: ContextVar[set[str] | None] = ContextVar("drive_failed_items", default=None)

FILTER_CLEANUP_PAGE_SIZE = 500


def _failure_summary(error: Exception) -> str:
    """What a failed source call said, safe to log: the HTTP status and Drive's reasons, never the request."""
    if isinstance(error, HttpError):
        reasons = ", ".join(sorted(drive_error_reasons(error))) or "no reason given"
        return f"HTTP {error.resp.status}: {reasons}"
    return type(error).__name__


def _is_audience_group(group_id: str | None) -> bool:
    return bool(group_id) and (group_id == ALL_MEMBERS_GROUP_ID or group_id.startswith(DOMAIN_MEMBERS_GROUP_PREFIX))


def _role_rank(permission: Permission | None, stored_role: str | None = None) -> int:
    """How much a grant (or, without one, a stored role) allows, to keep a person's highest."""
    return PERMISSION_HIERARCHY.get(permission.type.value if permission else stored_role or "", 0)


def _has_no_place_yet(stored: Record | None) -> bool:
    """Whether what is stored for an item says nothing of where it is."""
    return stored is None or stored.is_placeholder is True or in_connector_trash(stored)


class _NoFolder(Enum):
    """Why asking for an item's folder gave none (`_ask_for_parents`)."""

    NOT_SHOWN = "somebody answered, and nobody is shown it"
    REFUSED = "Google refuses the reads of everyone who was asked for good"
    NOBODY = "there is nobody to ask"


def _cannot_be_asked(error: Exception) -> bool:
    """Whether Google refuses every read of this person for good: their sign-in, the domain's policy, or Drive being
    switched off. A rate limit, a 5xx, a key that is not accepted or a failure not known here is not such an answer."""
    if isinstance(error, HttpError) and (reasons := drive_error_reasons(error)) and reasons <= APP_WIDE_403_REASONS:
        return True
    return "access_denied" in str(error) or classify_access_problem(
        error, personal=False, impersonating_admin=False
    ) in (AccessProblem.DELEGATION, AccessProblem.USER_UNAVAILABLE, AccessProblem.API_DISABLED)


class _EmptyPermissionList(RuntimeError):
    """A permission list with no entries where the item must have some: not an answer for it."""


class _RemovalUndecided(RuntimeError):
    """Whether anyone but the user who lost a file can still open it is not known yet."""


def _email_domain(email: str | None) -> str:
    return (email or "").lower().rpartition("@")[2]


def _sole_domain_share(permissions: list[dict]) -> tuple[str, list[str]] | None:
    """(domain, owner emails) when a file's only permissions are its owners and one discoverable domain share: then
    a person of another domain can open it only if that share reaches them. None otherwise."""
    live = [p for p in permissions if not p.get("deleted")]
    owners = [p for p in live if p.get("role") == "owner"]
    shares = [p for p in live if p.get("role") != "owner"]
    if not owners or any(p.get("type") != "user" or not p.get("emailAddress") for p in owners) or len(shares) != 1:
        return None
    share = shares[0]
    if share.get("type") != "domain" or share.get("allowFileDiscovery") is not True or not share.get("domain"):
        return None
    return share["domain"].lower(), [p["emailAddress"].lower() for p in owners]


def _add_reach_candidate(candidates: list[dict], candidate: dict) -> None:
    if (
        len(candidates) < REACH_CANDIDATES
        and all(c["file_id"] != candidate["file_id"] for c in candidates)
        and sum(c["owners"] == candidate["owners"] for c in candidates) < REACH_CANDIDATES_PER_OWNER
    ):
        candidates.append(candidate)


class GoogleDriveWorkspacePermissionsMixin:
    """The permission-reading half of ``GoogleDriveTeamConnector``. The list read itself (``_fetch_permissions``) stays in
    the connector: it also reads each shared drive's member list, which the free connector needs to decide what to keep."""

    async def _copies_no_source_access(self) -> bool:
        """Without a licence key a company-wide connector reads no access from Google Workspace. The processor then
        keeps every stored grant, inherit edge and group whatever it is handed (``skips_permission_writes``), so the
        answers here only keep the run whole: an item gets no grants, as one whose list came back empty, instead of a
        failure that would hold every feed; a drive's restrictions are not compared, so it is not listed again for
        them; and no grant is checked or dropped, so nothing is parked to be asked again."""
        return await self.data_entities_processor.skips_permission_writes(self.connector_id)

    async def _write_audience_groups(self) -> None:
        """The groups a discoverable share grants: every enabled person ("anyone" shares), and one group per domain
        (domain shares) holding the enabled people whose address is on that domain, and those of each other domain
        that Google has shown a share with it reaches (`_domain_reach`).

        Groups, not an organization grant, because an organization grant also reaches guests and accounts
        that cannot sign in. A domain whose people are all gone is written empty, so no one keeps its access, and
        a change in Google's answer changes who is in the groups, not the grants on each file. A group whose people
        are the same as when it was last written is not written again, until AUDIENCE_REWRITE_MAX_AGE_MS has passed
        since all of them were.
        """
        enabled = [u for u in self.synced_users if u.is_active and not self._is_inactive_email(u.email)]
        by_domain: dict[str, list[AppUser]] = {}
        for user in enabled:
            by_domain.setdefault(_email_domain(user.email), []).append(user)
        domains_read = True
        try:
            domains = await self._workspace_domains()
        except Exception as e:
            self.logger.warning(f"Workspace domains could not be read; the domain groups only narrow this run: {error_text(e)}")
            domains, domains_read = set(), False
        # Outside the try: a licence that cannot be read is never a reach answer, so the groups are not written.
        unlicensed = await self._copies_no_source_access()
        try:
            reach = await self._domain_reach(domains, enabled, unlicensed=unlicensed)
        except Exception as e:
            self.logger.warning(f"Could not settle how far domain shares reach; each reaches its own domain only: {error_text(e)}")
            reach = {}
        audiences = {ALL_MEMBERS_GROUP_ID: ("Workspace members", enabled)}
        audiences.update({
            DOMAIN_MEMBERS_GROUP_PREFIX + d: (
                f"Members of {d}", [u for e in sorted({d, *reach.get(d, ())}) for u in by_domain.get(e, [])]
            )
            for d in set(by_domain) | domains
        })
        # The domains whose people each group may hold (None: everyone).
        allowed: dict[str, set[str] | None] = {ALL_MEMBERS_GROUP_ID: None}
        allowed.update({DOMAIN_MEMBERS_GROUP_PREFIX + d: {d, *reach.get(d, ())} for d in set(by_domain) | domains})
        try:
            stored_groups = {}
            all_stored = await self.data_entities_processor.get_all_user_groups(self.connector_id, raise_on_error=True)
            for stored in all_stored:
                gone = stored.source_user_group_id or ""
                stored_groups[gone] = stored
                if gone.startswith(DOMAIN_MEMBERS_GROUP_PREFIX) and gone not in audiences:
                    audiences[gone] = (stored.name, [])
                    allowed[gone] = set()  # no longer a verified domain: nobody
            if not domains_read:
                # Unknown is not empty: who a domain's group reaches cannot be worked out without the domains, so
                # each keeps its stored people, less those who cannot sign in, until they are read.
                allowed.update({g: None for g in audiences if g.startswith(DOMAIN_MEMBERS_GROUP_PREFIX)})
                self._sync_ledger.note_incomplete()
            if self._listing_cut or not domains_read:
                await self._write_audience_groups_on_cut_listing(audiences, allowed, stored_groups)
                self._audience_groups = set(audiences)
                self._audience_loaded = True
                return
            digests: dict[str, str] = {}
            for group_id, (_, members) in audiences.items():
                people = {f"{(u.email or '').lower()}|{u.source_user_id}" for u in members}
                digests[group_id] = f"{group_id}|{self._people_digest(people)}"
            try:
                saved = await self.drive_delta_sync_point.read_sync_point(AUDIENCE_DIGESTS_SYNC_POINT_KEY) or {}
            except Exception as e:
                self.logger.warning(f"Could not read which discoverable-share groups are up to date; writing them all: {error_text(e)}")
                saved = {}
            now = get_epoch_timestamp_in_ms()
            full = now - int(saved.get("written_at") or 0) >= AUDIENCE_REWRITE_MAX_AGE_MS
            written = set() if full else set(saved.get("digests") or [])
            changed = sorted(g for g, digest in digests.items() if digest not in written or g not in stored_groups)
            # Not written, so a full sync in progress must be told they are kept, or the unlink after it removes
            # their members and every grant made to them.
            unchanged = set(digests) - set(changed)
            self.data_entities_processor.note_kept_user_groups(
                self.connector_id, [g for g in all_stored if g.source_user_group_id in unchanged],
                access_read=True,  # worked out above, and the same people as were written
            )
            if changed:
                # Forgotten first: a write that fails part way may have stored some of them, and none may then be
                # skipped as unchanged while the store holds other people than they should.
                await self.drive_delta_sync_point.update_sync_point(AUDIENCE_DIGESTS_SYNC_POINT_KEY, {
                    "digests": sorted(written - {e for e in written if e.rpartition("|")[0] in changed}),
                })
                await self.data_entities_processor.on_new_user_groups([
                    (
                        AppUserGroup(
                            source_user_group_id=group_id,
                            app_name=self.connector_name,
                            connector_id=self.connector_id,
                            name=audiences[group_id][0],
                            description="Enabled people a discoverable share is open to",
                        ),
                        audiences[group_id][1],
                    )
                    for group_id in changed
                ])
                # Without a licence the processor drops the groups without raising. Their digests stay forgotten,
                # so the first licensed run writes them, and an unlicensed run does not use up the timed rewrite.
                if not await self._copies_no_source_access():
                    await self.drive_delta_sync_point.update_sync_point(AUDIENCE_DIGESTS_SYNC_POINT_KEY, {
                        "digests": sorted(digests.values()),
                        "written_at": now if full else int(saved.get("written_at") or 0),
                    })
        except Exception as e:
            # Like a group that failed in the listing: the stored groups stay as they were, grants are still
            # written to them, and the run is reported incomplete so the write is tried again.
            self._sync_ledger.note_incomplete()
            self.logger.error(f"Error writing the discoverable-share groups; the stored ones are kept: {error_text(e)}", exc_info=True)
            return
        self._audience_groups = set(audiences)
        self._audience_members = {g: {(u.email or "").lower() for u in members} for g, (_, members) in audiences.items()}
        self._audience_loaded = True

    async def _write_audience_groups_on_cut_listing(
        self, audiences: dict[str, tuple[str, list[AppUser]]], allowed: dict[str, set[str] | None], stored_groups: dict
    ) -> None:
        """A cut user listing, or one read without the verified domains, may only narrow: a person it leaves out (or
        a domain group's person whose reach cannot be worked out) is unknown and keeps their place. Each group
        keeps its stored people, less those the listing shows unable to sign in and those on a domain the group may no
        longer hold (a narrower answer from Google applies at once), plus the listed people it should hold. Each group is
        then written in full again on the next complete listing."""
        # Forgotten first, so that write is not skipped as unchanged.
        await self.drive_delta_sync_point.update_sync_point(AUDIENCE_DIGESTS_SYNC_POINT_KEY, {"digests": [], "written_at": 0})
        self._audience_members = {}
        for group_id, (name, listed) in audiences.items():
            domains = allowed.get(group_id)
            held: set[str] = set()
            if group_id in stored_groups:
                for user in await self.data_entities_processor.get_users_with_permission_to_node(
                    stored_groups[group_id].id, CollectionNames.GROUPS.value, raise_on_error=True
                ):
                    email = (user.email or "").lower()
                    if not email:
                        continue
                    if self._is_inactive_email(email) or (domains is not None and _email_domain(email) not in domains):
                        await self.data_entities_processor.on_user_group_member_removed(group_id, email, self.connector_id)
                    else:
                        held.add(email)
            await self.data_entities_processor.on_new_user_groups([(
                AppUserGroup(
                    source_user_group_id=group_id,
                    app_name=self.connector_name,
                    connector_id=self.connector_id,
                    name=name,
                    description="Enabled people a discoverable share is open to",
                ),
                listed,
            )], replace_members=False)
            self._audience_members[group_id] = held | {(u.email or "").lower() for u in listed}

    async def _domain_reach(
        self, domains: set[str], enabled: list[AppUser], *, unlicensed: bool = False
    ) -> dict[str, set[str]]:
        """For each verified domain D, the other verified domains whose people Google has shown a share with D reaches.

        Google documents only that a domain permission refers to its domain, not whether it reaches the account's
        other domains, so each pair of domains is asked on its own (`_reach_pair`): one answer says nothing of
        another. A yes counts only once a later run, asking other people, says yes too; a no counts at once. An answer
        is kept with the domains it was asked for, until it is DOMAIN_REACH_MAX_AGE_MS old or the domains change; a
        pair without one is asked again on the next run that has a file to ask with. Until then the share reaches D's
        own people only. A check that learns nothing (an error, or no file or person to ask) leaves the stored answer
        as it is and asks again next run, but a yes not answered again within DOMAIN_REACH_KEEP_MAX_MS is dropped.
        Unlicensed, nothing is asked or written: the stored answers stand as they are, for a licensed run to check.
        """
        if len(domains) < 2:
            return {}
        now = get_epoch_timestamp_in_ms()
        # Stamped with the run's start, so "from an earlier run" is exact: two runs never start in the same millisecond,
        # but one may start in the millisecond the last one wrote its answers.
        stamp = self._run_started_at or now
        reach: dict[str, set[str]] = {}
        for domain in sorted(domains):
            key = f"{DOMAIN_REACH_SYNC_POINT_PREFIX}{domain}"
            stored = await self.drive_delta_sync_point.read_sync_point(key) or {}
            # JSON text: the graph stores refuse nested maps.
            state = json.loads(stored.get("state") or "{}") if stored.get("domains") == sorted(domains) else {}
            answers: dict[str, list] = state.get("answers") or {}
            found = self._reach_candidates.get(domain) or []
            candidates: list[dict] = list(state.get("candidates") or [])
            for candidate in found:
                _add_reach_candidate(candidates, candidate)
            ordered: list[dict] | None = None
            for other in sorted(domains - {domain}):
                # [answer, when asked, the people who last said yes, when they did]
                covered, checked_at, yes_by, yes_at = answers.get(other) or [None, 0, [], 0]
                if not unlicensed and (now - int(checked_at) >= DOMAIN_REACH_MAX_AGE_MS or (
                    covered is None and (int(checked_at) < self._run_started_at or found)
                )):
                    if ordered is None:
                        ordered, candidates = await self._reach_candidates_in_order(domain, candidates, enabled)
                    result, people = await self._reach_pair(domain, other, ordered, enabled, set(yes_by))
                    if result:
                        # Someone who can briefly share each file with the person asked could make one run say yes.
                        confirmed = bool(yes_at) and int(yes_at) < self._run_started_at and not people & set(yes_by)
                        covered = True if confirmed else None
                        answers[other] = [covered, stamp, sorted(people), stamp]
                    elif result is False:
                        covered = False
                        answers[other] = [False, stamp, [], 0]
                    elif covered is None:
                        answers[other] = [None, stamp, yes_by, yes_at]
                    elif covered and now - int(checked_at) >= DOMAIN_REACH_KEEP_MAX_MS:
                        covered = None
                        answers[other] = [None, stamp, [], 0]
                        self.logger.warning(
                            f"Could not check again for {DOMAIN_REACH_KEEP_MAX_MS // 86_400_000} days whether a share "
                            f"with {domain} reaches the people of {other}; it reaches {domain} only until it is"
                        )
                    # Otherwise nothing was learned: the stored answer stands and is asked again next run.
                    if result is not None:
                        self.logger.debug(
                            f"A share with {domain} {'does not reach' if result is False else 'reaches'} the people of "
                            f"{other}{'' if result is False or covered else '; asked again next run, of other people'}"
                        )
                if covered:
                    reach.setdefault(domain, set()).add(other)
            if not unlicensed and (ordered is not None or candidates != list(state.get("candidates") or [])):
                await self.drive_delta_sync_point.update_sync_point(key, {
                    "domains": sorted(domains), "state": json.dumps({"answers": answers, "candidates": candidates}),
                })
        return reach

    async def _owner_view(self, source: GoogleDriveDataSource, file_id: str) -> tuple[str, tuple | None, list[str]] | None:
        """A My Drive file as its owner reads it now: a digest of everything the check depends on (its folder and
        every permission), its sole domain share as (domain, owners), and its folders. None in a shared drive or with
        more permissions than one page holds."""
        meta = await source.files_get(fileId=file_id, fields="id, driveId, parents, trashed", supportsAllDrives=True)
        listed = await source.permissions_list(
            fileId=file_id, supportsAllDrives=True, pageSize=100,
            fields="nextPageToken, permissions(id, type, role, domain, emailAddress, deleted, allowFileDiscovery)",
        )
        if meta.get("driveId") or meta.get("trashed") or listed.get("nextPageToken"):
            return None
        permissions = listed.get("permissions") or []
        sole = _sole_domain_share(permissions)
        parents = sorted(meta.get("parents") or [])
        state = json.dumps([parents, sorted(json.dumps(p, sort_keys=True) for p in permissions)])
        return hashlib.sha256(state.encode()).hexdigest()[:16], (sole[0], sorted(sole[1])) if sole else None, parents

    async def _reach_candidates_in_order(
        self, domain: str, candidates: list[dict], enabled: list[AppUser]
    ) -> tuple[list[dict], list[dict]]:
        """The candidates to ask with: still shared with the domain alone, outside a shared drive, and looking as
        they did on an earlier run, those at the top of the owner's My Drive first. And the candidates to keep, with
        how each looks now; only those found no longer fit to ask with (deleted, in the trash, shared otherwise) are
        left out, and one that could not be read for another reason is kept."""
        ranked: list[tuple[bool, dict]] = []
        keep: list[dict] = []
        for candidate in candidates:
            owner = next((u for u in enabled if (u.email or "").lower() in candidate["owners"]), None)
            if owner is None:
                continue
            try:
                source = await self._build_user_drive_data_source(owner)
                view = await self._owner_view(source, candidate["file_id"])
                if view is None or view[1] != (domain, candidate["owners"]):
                    continue
                root = (await source.files_get(fileId="root", fields="id")).get("id")
            except Exception as e:
                if isinstance(e, HttpError) and e.resp.status == HttpStatusCode.NOT_FOUND.value:
                    continue  # deleted, or no longer the owner's: it makes room for another file
                self.logger.warning(f"Could not read file {candidate['file_id']} to check how far a share with {domain} reaches: {error_text(e)}")
                keep.append(candidate)
                continue
            if candidate.get("view") != view[0]:
                # New, or changed since: asked with only once a later run finds it the same.
                keep.append({**candidate, "view": view[0], "seen_at": self._run_started_at or get_epoch_timestamp_in_ms()})
                continue
            keep.append(candidate)
            if int(candidate.get("seen_at") or 0) < self._run_started_at:
                ranked.append((root not in view[2], candidate))
        return [c for _, c in sorted(ranked, key=lambda r: r[0])], keep

    async def _reach_pair(
        self, domain: str, other: str, ordered: list[dict], enabled: list[AppUser], exclude: set[str]
    ) -> tuple[bool | None, set[str]]:
        """Whether a share with `domain` reaches the people of `other`, asking no one in `exclude`: no as soon as a
        file says so, yes only once files of two different owners say so, as one owner can open a single file to the
        person being asked. None (unknown) otherwise. With the people who said yes."""
        covered_by: list[set[str]] = []
        people: set[str] = set()
        for candidate in ordered:
            answer, person = await self._probe_domain_reach(candidate, domain, other, enabled, exclude)
            if answer is False:
                return False, set()
            if answer and all(owners.isdisjoint(candidate["owners"]) for owners in covered_by):
                covered_by.append(set(candidate["owners"]))
                people.add(person)
                if len(covered_by) == 2:
                    return True, people
        return None, set()

    async def _probe_domain_reach(
        self, candidate: dict, domain: str, other: str, enabled: list[AppUser], exclude: set[str]
    ) -> tuple[bool | None, str]:
        """Open a My Drive file whose only permissions are its owners and one discoverable share with `domain`, as an
        enabled person of `other` with no address on `domain` and not in `exclude`, picked at random each time: found
        means the share reaches them, "not found" that it does not. The owner reads the file before and after, and it
        must look as it did on the earlier run and the same both times, or a share or move made in between could
        answer. None (unknown) for anything else: no such file or person any more, a change, or another error. With
        the person asked."""
        file_id, owners = candidate["file_id"], candidate["owners"]
        owner = next((u for u in enabled if (u.email or "").lower() in owners), None)
        people = [
            u for u in enabled
            if _email_domain(u.email) == other and (u.email or "").lower() not in owners
            and (u.email or "").lower() not in exclude
            and domain not in self._alias_domains.get((u.email or "").lower(), set())
        ]
        if owner is None or not people:
            return None, ""
        person = secrets.choice(people)
        email = (person.email or "").lower()
        try:
            owner_source = await self._build_user_drive_data_source(owner)
            before = await self._owner_view(owner_source, file_id)
            if before is None or before[1] != (domain, owners) or before[0] != candidate.get("view"):
                return None, email
            source = await self._build_user_drive_data_source(person)
            try:
                await source.files_get(fileId=file_id, fields="id", supportsAllDrives=True)
                answer = True
            except HttpError as e:
                if e.resp.status != HttpStatusCode.NOT_FOUND.value:
                    raise
                answer = False
            if await self._owner_view(owner_source, file_id) != before:
                self.logger.debug(f"File {file_id} changed while checking how far a share with {domain} reaches; asked again later")
                return None, email
        except Exception as e:
            self.logger.warning(f"Could not check how far a share with {domain} reaches with file {file_id}: {error_text(e)}")
            return None, email
        return answer, email

    async def _sync_user_groups(self) -> None:
        """Sync user groups and their members from Google Workspace Admin API."""
        if await self._copies_no_source_access():
            return
        self._stale_groups = set()
        try:
            if not self.admin_data_source:
                self.logger.error("Admin data source not initialized. Call init() first.")
                raise ValueError("Admin data source not initialized")

            self.logger.info("Fetching all groups from Google Workspace Admin API...")
            page_token: Optional[str] = None
            total_groups_processed = 0
            listed_group_ids: set[str] = set()

            while True:
                try:
                    # Fetch groups with pagination
                    result = await self.admin_data_source.groups_list(
                        customer="my_customer",
                        orderBy="email",
                        pageToken=page_token,
                        maxResults=200  # Maximum allowed by Google Admin API
                    )

                    groups_data = result.get("groups", [])

                    # Process each group
                    for group in groups_data:
                        if group.get("email"):
                            listed_group_ids.add(group["email"].lower())
                        try:
                            await self._process_group(group)
                            total_groups_processed += 1
                        except Exception as e:
                            # The group keeps its stored members, and the run is not a complete read.
                            self._stale_groups.add(str(group.get("email")).lower())
                            self._sync_ledger.note_incomplete()
                            self.logger.error(
                                f"Error processing group {group.get('id', 'unknown')}: {error_text(e)}",
                                exc_info=True
                            )
                            continue

                    # Check for next page
                    page_token = result.get("nextPageToken")
                    if not page_token:
                        break

                    self.logger.debug(f"Processed {len(groups_data)} groups (total so far: {total_groups_processed})")

                except Exception as e:
                    self.logger.error(f"Error fetching groups page: {error_text(e)}", exc_info=True)
                    raise

            self.logger.info(f"Successfully synced {total_groups_processed} user groups")
            await self._remove_deleted_groups(listed_group_ids)

        except Exception as e:
            self.logger.error(f"Error syncing user groups: {error_text(e)}", exc_info=True)
            raise

    async def _remove_deleted_groups(self, listed_group_ids: set[str]) -> None:
        """Delete the stored groups a complete listing no longer has, once the directory confirms each is gone.

        A deleted Workspace group keeps its members in PipesHub otherwise, and with them every grant made to
        the group. The directory documents no error answers for members.list
        (https://developers.google.com/workspace/admin/directory/reference/rest/v1/members/list), so its "not
        found" is confirmed with groups.get for that exact group. A group members.list answers for is written
        with the membership it lists now (none when the answer is empty), read the way a listed group's is; a
        group whose members cannot all be read, or whose answer is neither, is kept as stored for the next run.
        """
        stored = await self.data_entities_processor.get_all_user_groups(self.connector_id, raise_on_error=True)
        kept: list[AppUserGroup] = []
        for group in stored:
            group_id = (group.source_user_group_id or "").lower()
            if not group_id or "@" not in group_id or group_id in listed_group_ids:
                continue
            state = await self._unlisted_group_state(group_id)
            if state in ("empty", "members"):
                if not await self._write_unlisted_group(group, state):
                    kept.append(group)
                continue
            if state != "gone":
                kept.append(group)
                continue
            self.logger.debug(f"Group {group_id} was deleted in Google Workspace; removing it and its access")
            await self.data_entities_processor.on_user_group_deleted(group.source_user_group_id, self.connector_id)
        self._stale_groups.update((g.source_user_group_id or "").lower() for g in kept)
        # A kept group was not rewritten this run, so the full sync's unlink would otherwise drop its members.
        self.data_entities_processor.note_kept_user_groups(self.connector_id, kept)

    async def _stale_group_over(self, record: Record, grants: list[Permission]) -> bool:
        """Whether a group would open this record with members stored in an earlier run: one of these grants, or one on
        its folder, a folder above it or its drive when it inherits. One that is not stored
        counts as such a group, as nobody knows who it lets in; one in our trash is found. A failed read raises."""
        if not self._stale_groups:
            return False
        processor, over = self.data_entities_processor, []

        async def look(node_id: str, collection: str) -> None:
            over.extend(await processor.get_groups_with_permission_to_node(node_id, collection, raise_on_error=True))

        named = {p.external_id.lower(): p.external_id for p in grants if p.entity_type == EntityType.GROUP and p.external_id}
        above, seen = record.parent_external_record_id if record.inherit_permissions else None, set()
        while above and above not in seen:
            seen.add(above)
            folder = await processor.get_record_by_external_id(self.connector_id, above, raise_on_error=True)
            if folder is None:
                return True
            await look(folder.id, CollectionNames.RECORDS.value)
            above = folder.parent_external_record_id
        if record.inherit_permissions and (drive_id := record.external_record_group_id):
            drive = await processor.get_record_group_by_external_id(self.connector_id, drive_id)
            if drive is None:
                return True
            await look(drive.id, CollectionNames.RECORD_GROUPS.value)
        stored = {(g.source_user_group_id or "").lower(): g.id for g in over}
        for group in (named.keys() | stored.keys()) & self._stale_groups:
            if group not in stored:
                node = await processor.get_user_group_by_external_id(self.connector_id, named[group], raise_on_error=True)
                stored[group] = node.id if node else None
            if stored[group] and await processor.get_users_with_permission_to_node(
                stored[group], CollectionNames.GROUPS.value, raise_on_error=True
            ):
                return True
        return False

    async def _unlisted_group_state(self, group_id: str) -> str:
        """What the directory says of a group missing from the listing: "gone" only when members.list and
        groups.get both answer 404, "empty" when members.list answers that it has no members, "members" when it
        lists members, else "kept"."""
        try:
            answer = await self.admin_data_source.members_list(groupKey=group_id, maxResults=1)
        except HttpError as e:
            if e.resp.status != HttpStatusCode.NOT_FOUND.value:
                self.logger.warning(f"Could not confirm that group {group_id} was deleted; keeping it: {error_text(e)}")
                return "kept"
            try:
                await self.admin_data_source.groups_get(groupKey=group_id)
            except HttpError as again:
                if again.resp.status != HttpStatusCode.NOT_FOUND.value:
                    self.logger.warning(f"Could not confirm that group {group_id} was deleted; keeping it: {error_text(again)}")
                    return "kept"
                return "gone"
            self.logger.warning(f"Group {group_id} is missing from the listing but still exists; keeping it")
            return "kept"
        if self._is_empty_members_answer(answer):
            return "empty"
        if isinstance(answer, dict) and isinstance(answer.get("members"), list) and answer["members"]:
            return "members"
        self.logger.warning(f"Group {group_id} is missing from the listing but still exists; keeping it")
        return "kept"

    async def _write_unlisted_group(self, group: AppUserGroup, state: str) -> bool:
        """Write a stored group the listing left out with the membership the directory gives it now ("empty":
        none; "members": every page read, nested members included), so a user who left it loses the access
        granted to it. False when the members cannot all be read, or the write fails (the run is then
        incomplete); the group is then kept as stored."""
        group_id = group.source_user_group_id
        app_users: list[AppUser] = []
        if state == "members":
            try:
                app_users = await self._group_app_users(group_id, conclusive=True)
            except Exception as e:
                self.logger.warning(f"Could not read all members of group {group_id}; keeping it as stored: {error_text(e)}")
                return False
        try:
            await self.data_entities_processor.on_new_user_groups([(group, app_users)])
        except Exception as e:
            self._sync_ledger.note_incomplete()
            self.logger.error(f"Could not write the members of group {group_id}: {error_text(e)}", exc_info=True)
            return False
        self.logger.debug(f"A group is missing from the listing; wrote its {len(app_users)} current members")
        return True

    async def _process_group(self, group: dict) -> None:
        """
        Process a single group: fetch members and create AppUserGroup with AppUser objects.

        Args:
            group: Group dictionary from Google Admin API
        """
        try:
            group_id = group.get("email")
            if not group_id:
                self.logger.warning("Skipping group without ID")
                return

            # Create AppUserGroup object
            group_name = group.get("name", "")
            if not group_name:
                group_name = group.get("email", group_id)

            # Convert creation time to epoch milliseconds
            source_created_at = None
            creation_time = group.get("creationTime")
            if creation_time:
                try:
                    source_created_at = parse_timestamp(creation_time)
                except Exception as e:
                    self.logger.warning(f"Failed to parse creation time for group {group_id}: {error_text(e)}")

            user_group = AppUserGroup(
                source_user_group_id=group_id,
                app_name=self.connector_name,
                connector_id=self.connector_id,
                name=group_name,
                description=group.get("description"),
                source_created_at=source_created_at
            )

            self.logger.debug(f"Fetching members for group: {group.get('name', group_id)}")
            app_users = await self._group_app_users(group_id)

            # Stored even with no direct user members: a group of groups still needs its
            # node, or a file shared with it gets no grant edge and a synced user who
            # reaches it through a nested group is never asked before a delete.
            await self.data_entities_processor.on_new_user_groups([(user_group, app_users)])
            self.logger.debug(f"Processed group '{group_name}' with {len(app_users)} direct user members")

        except Exception as e:
            self.logger.error(f"Error processing group {group.get('id', 'unknown')}: {error_text(e)}", exc_info=True)
            raise

    async def _group_app_users(self, group_id: str, *, conclusive: bool = False) -> list[AppUser]:
        """The group's users as the directory lists them now, every page and nested group read; raises when
        any page cannot be read, so a partial membership is never taken as the whole. With conclusive, it also
        raises when a page is neither a members list nor the directory's empty answer, or when a member stands
        for a whole domain (CUSTOMER), whose users the directory does not list."""
        # Drive gives the members of a nested group the outer group's access, so the group's users are
        # read with their nested memberships, not only its direct members.
        members = await self._fetch_group_members(group_id, include_derived=True, conclusive=conclusive)
        if conclusive and any(str(m.get("type", "")).upper() == "CUSTOMER" for m in members):
            raise ValueError(f"group {group_id} holds every user of a domain; its users are not listed")

        # Filter to only include user members (skip groups and customers), each once: a user can be a
        # member directly and through a nested group.
        seen_emails: set[str] = set()
        user_members = []
        for m in members:
            email_key = (m.get("email") or "").lower()
            if m.get("type") == "USER" and email_key not in seen_emails and not self._is_inactive_email(email_key):
                seen_emails.add(email_key)
                user_members.append(m)

        # Create AppUser objects for each member
        app_users: list[AppUser] = []
        for member in user_members:
            try:
                member_email = member.get("email", "")
                if not member_email:
                    self.logger.warning(f"Skipping member without email: {member.get('id')}")
                    continue

                # For group members, we may not have full user details
                # Use email as fallback for full_name if not available
                member_id = member.get("id", "")

                # Try to find user in synced users list for full details
                full_name = member_email  # Default to email
                source_created_at_user = None

                # Look up user in synced users if available
                if self.synced_users:
                    for synced_user in self.synced_users:
                        if synced_user.source_user_id == member_id or synced_user.email.lower() == member_email.lower():
                            full_name = synced_user.full_name
                            source_created_at_user = synced_user.source_created_at
                            break

                app_user = AppUser(
                    app_name=self.connector_name,
                    connector_id=self.connector_id,
                    source_user_id=member_id,
                    email=member_email,
                    full_name=full_name,
                    source_created_at=source_created_at_user
                )
                app_users.append(app_user)

                # Directory API reports an out-of-domain member as type USER (its
                # EXTERNAL type is documented "not currently used"), so external
                # members arrive through the same filter as everyone else and are
                # only distinguishable against the synced workspace set.
                self._track_external_collaborator(EntityType.USER, member_email)

            except Exception as e:
                self.logger.error(f"Error processing group member {member.get('id', 'unknown')}: {error_text(e)}", exc_info=True)
                continue
        return app_users

    async def _clear_cut_out_grants_below_limited_folders(self) -> None:
        """For every folder that turned limited, this run or an earlier one not finished, settle the grants its
        stored descendants hold for members of the drive, who now reach them only if a grant names them: a limit cuts
        the members' access through the drive, and a grant of a member's own could have stood in for it.

        First, at once and for the whole subtree, the members' own grants on the descendants go, in batches on the
        store (Managers', who keep access through limits, stay). Then each descendant's list is read as a member who
        can read sharing, and the members it names directly get their grants back, at most
        LIMITED_SUBTREE_MAX_CHECKS descendants a run: until a descendant is read, a member it names directly cannot
        open it here (a short under-admit, never an over-admit). The rest, and a folder whose step failed, wait on
        the checkpoint for the next run."""
        if await self._copies_no_source_access():
            return
        pending = await self._load_limited_pending()
        read = copy.deepcopy(pending)  # the states change as the folders are settled
        left: list[dict[str, object]] = []
        budget = [LIMITED_SUBTREE_MAX_CHECKS]  # spent in place, so a check that raises still counts
        children_by_drive: dict[str, dict[str, list[Record]]] = {}
        for (drive_id, folder_id), state in sorted(pending.items(), key=lambda kv: kv[0]):
            if self._shared_drives_listed and drive_id not in self._listed_shared_drive_ids:
                # A listing can come back short, so only a drive confirmed gone, or one with no record group (another
                # organization's, which an earlier version queued), is dropped. One that still exists is settled.
                group = await self.data_entities_processor.get_record_group_by_external_id(self.connector_id, drive_id)
                exists = await self._shared_drive_exists(drive_id) if group is not None else False
                if exists is False:
                    self.logger.debug(f"Shared drive {drive_id} is gone or not this Workspace's; folder {folder_id} is dropped")
                    continue
                if exists is None:  # unknown this run: kept, and its members are not read
                    if state.get("stripped"):  # grants to give back are waiting on it
                        self._sync_ledger.note_incomplete()
                    left.append({"drive": drive_id, "folder": folder_id, **state})
                    continue
            try:
                if drive_id not in children_by_drive:
                    children_by_drive[drive_id] = await self._stored_children_of_drive(drive_id)
                done = await self._clear_cut_out_grants_below(
                    drive_id, folder_id, state, budget, children_by_drive[drive_id]
                )
            except Exception as e:
                self.logger.warning(
                    f"The items below limited folder {folder_id} could not be settled ({type(e).__name__}: {e}); "
                    "they are settled next run"
                )
                self._sync_ledger.note_incomplete()
                done = False
            if not done:  # kept with the progress made, whether or not it raised
                left.append({"drive": drive_id, "folder": folder_id, **state})
        if pending:
            async with self._limited_pending_lock:
                await self._save_limited_pending(left, read=read)
        if self._upgrade_drives:
            marker = await self.drive_delta_sync_point.read_sync_point(STAND_IN_CLEANUP_SYNC_POINT_KEY) or {}
            done = sorted(set(marker.get(STAND_IN_CLEANED_DRIVES) or []) | self._upgrade_drives)
            await self.drive_delta_sync_point.update_sync_point(STAND_IN_CLEANUP_SYNC_POINT_KEY, {STAND_IN_CLEANED_DRIVES: done})

    async def _stored_children_of_drive(self, drive_id: str) -> dict[str, list[Record]]:
        """The stored records of a shared drive by their parent's external id. A failed read raises."""
        children: dict[str, list[Record]] = {}
        group = await self.data_entities_processor.get_record_group_by_external_id(self.connector_id, drive_id)
        if group is None or not getattr(group, "id", None):
            return children
        page_after: str | None = None
        page_size = drive_full_sync_reconciler.RECONCILE_PAGE_SIZE
        while True:
            page = await self.data_entities_processor.get_records_by_status(
                self.connector_id, None, limit=page_size, record_group_id=group.id, after_key=page_after
            )
            if not isinstance(page, list):
                raise TypeError("the stored record listing was not readable")
            for record in page:
                if record.parent_external_record_id:
                    children.setdefault(record.parent_external_record_id, []).append(record)
            if len(page) < page_size or not getattr(page[-1], "id", None):
                return children
            page_after = page[-1].id

    async def _clear_cut_out_grants_below(
        self, drive_id: str, folder_id: str, state: dict[str, object], budget: list[int],
        children: dict[str, list[Record]],
    ) -> bool:
        """Settle the stored descendants of one limited folder, recording progress in `state` and spending `budget`
        as it goes, so a failure keeps both. Returns whether it is finished. A failed read raises."""
        below: list[Record] = []
        todo, seen = [folder_id], {folder_id}
        while todo:
            for child in children.get(todo.pop(), ()):
                if child.external_record_id not in seen:
                    seen.add(child.external_record_id)
                    below.append(child)
                    todo.append(child.external_record_id)
        members = set(await self._drive_member_email_list(drive_id))
        managers = set(await self._drive_manager_emails(drive_id))
        if drive_id in self._drive_members_unread or drive_id in self._drive_sharers_unread:
            # Unknown, not empty: anyone could be a member or a Manager through the group, so nothing is decided.
            raise RuntimeError(f"A member group of shared drive {drive_id} could not be listed")
        cut = members - managers
        below.sort(key=lambda r: r.id)
        if not state.get("stripped"):
            await self.data_entities_processor.remove_user_grants_from_records(
                [r.id for r in below if r.id], cut, self.connector_id
            )
            if await self._copies_no_source_access():
                return False  # the licence lapsed and the removal was skipped: the folder waits for a licensed run
            state.update(after=None, stripped=True, retry=[])
        read_as = {"inherited_permissions_disabled": False, "inherits_from_drive": True, "item_drive_id": drive_id}

        async def give_back(record: Record) -> bool:
            """Give back the direct grants the descendant's list names. False when its read failed: it waits in
            the retry list, and the descendants after it are still read.

            shortcut: with no Manager to list it, nothing is given back, so a member's own share below the folder
            (a writer's too) is lost; asking each member as themselves cannot tell their own share from a group's or
            the folder's, and a user grant written from that would outlast those. An active Manager avoids it."""
            try:
                # Raises when someone who can read sharing got no list: nothing is decided from it.
                managed = await self._permissions_as_drive_manager(record.external_record_id, drive_id, None, read_as)
                # No one can read it: a member reaches it through the drive only (decision for such drives).
                named = [
                    p for p in (managed[0] if managed is not None else ())
                    if p.entity_type == EntityType.USER and (p.email or "").lower() in cut
                ]
                if named:
                    await self.data_entities_processor.add_permission_to_record(record, named)
            except Exception as e:
                self.logger.warning(
                    f"The grants of {record.external_record_id} below limited folder {folder_id} could not be given "
                    f"back yet ({type(e).__name__}: {e}); it is read again next run"
                )
                self._sync_ledger.note_incomplete()
                return False
            return True

        by_id = {r.id: r for r in below}
        retry = [i for i in state.get("retry") or [] if i in by_id]  # one no longer stored is not read
        state["retry"] = retry
        for record_id in list(retry):
            if budget[0] <= 0:
                return False
            budget[0] -= 1
            if await give_back(by_id[record_id]):
                retry.remove(record_id)
        for record in below:
            after = state.get("after")
            if after is not None and record.id <= after:
                continue
            if budget[0] <= 0:
                return False
            budget[0] -= 1
            if not await give_back(record):
                retry.append(record.id)
            state["after"] = record.id
        return not retry

    async def _drive_manager_emails(self, drive_id: str) -> list[str]:
        """Active Workspace users who are Managers of a shared drive; they keep access through limited folders."""
        return (await self._drive_members_by_role(drive_id))[0]
    async def _permissions_as_owner(
        self, file_id: str, metadata: dict, user_email: str | None, *, limited_access: bool
    ) -> tuple[list[Permission], bool, list[str]] | None:
        """A My Drive item's list read as its owner, for a reader who got an empty one: the owner can always read
        its sharing ("Can access detailed file permissions", owner: Yes,
        https://developers.google.com/workspace/drive/api/guides/ref-roles). None when the owner is the reader, is
        not an active user of this Workspace, or cannot be asked."""
        owner = next(
            (o.get("emailAddress", "").lower() for o in metadata.get("owners") or [] if o.get("emailAddress")), ""
        )
        by_email = {u.email.lower(): u for u in self.synced_users if u.email and u.is_active}
        if not owner or owner == (user_email or "").lower() or owner not in by_email:
            return None
        source = await self._build_user_drive_data_source(by_email[owner])
        try:
            read = await self._fetch_permissions(
                file_id, is_drive=False, user_email=user_email, drive_data_source=source,
                inherited_permissions_disabled=limited_access, can_share=True, item_is_stored=True,
            )
        except _EmptyPermissionList:
            return None
        except HttpError as e:
            if e.resp.status == HttpStatusCode.NOT_FOUND.value or is_permission_denied_403(e):
                return None
            raise
        return None if read[1] else read

    async def _proven_grants_after_held_runs(
        self, file_id: str, metadata: dict, user_email: str | None
    ) -> tuple[list[Permission], bool, list[str]] | None:
        """Count a run in which a stored My Drive item's list came back empty (once per run). After MAX_HELD_RUNS
        such runs its list is what can be proven, its owner and the reader who opened it, so a grant removed
        meanwhile does not stay for good. None until then: the item fails and keeps what is stored."""
        async with self._empty_list_lock:
            runs = await self._load_empty_list_runs()
            if file_id not in self._empty_list_counted:
                self._empty_list_counted.add(file_id)
                runs[file_id] = runs.get(file_id, 0) + 1
                await self._save_empty_list_runs(runs)
            if runs.get(file_id, 0) < MAX_HELD_RUNS:
                return None
        # A suspended owner keeps no grant: their access was taken off when they were suspended.
        proven = [
            # The owner as the metadata names it (``owners[].permissionId``): an earlier account of a re-used address
            # then fails closed instead of taking the current holder's id.
            Permission(email=o["emailAddress"], external_id=o.get("permissionId") or None, type=PermissionType.OWNER,
                       entity_type=EntityType.USER)
            for o in metadata.get("owners") or []
            if o.get("emailAddress") and not self._is_inactive_email(o["emailAddress"])
        ]
        # Every reader who opened it this run, not only this one: each read replaces the stored list.
        readers = self._empty_list_readers.setdefault(file_id, set())
        # A limited folder its reader cannot list the children of shows them its name, not its content
        # (https://developers.google.com/workspace/drive/api/guides/limited-expansive-access): no grant.
        metadata_only = bool(metadata.get("inheritedPermissionsDisabled")) and not (
            (metadata.get("capabilities") or {}).get("canListChildren")
        )
        if user_email and not metadata_only:
            readers.add(user_email.lower())
        owners = {(p.email or "").lower() for p in proven}
        proven += [
            Permission(email=email, external_id=self._listed_id(email), type=PermissionType.READ, entity_type=EntityType.USER)
            for email in sorted(readers - owners)
        ]
        self.logger.warning(
            f"The permission list of {file_id} came back empty {MAX_HELD_RUNS} runs in a row; only its owner and its "
            "reader keep access until a list can be read"
        )
        # Read again by id next run, until a real list is read; not a failure, so the feed moves on.
        if (failed := _failed_items.get()) is not None:
            failed.add(file_id)
        return DrivePermissionBatch(proven, saw_permission_details=False), False, []

    async def _load_empty_list_runs(self) -> dict[str, int]:
        if self._empty_list_runs is None:
            stored = await self.drive_delta_sync_point.read_sync_point(EMPTY_LIST_RUNS_SYNC_POINT_KEY) or {}
            try:
                runs = json.loads(stored.get("runs") or "{}")
            except ValueError:
                runs = {}
            self._empty_list_runs = {str(k): int(v) for k, v in runs.items()} if isinstance(runs, dict) else {}
        return self._empty_list_runs

    async def _save_empty_list_runs(self, runs: dict[str, int]) -> None:
        await self.drive_delta_sync_point.update_sync_point(
            EMPTY_LIST_RUNS_SYNC_POINT_KEY, {"runs": json.dumps(runs, sort_keys=True)}
        )

    async def _forget_empty_list_runs(self, file_id: str) -> None:
        async with self._empty_list_lock:
            # A later empty list in this run counts again, from nothing.
            self._empty_list_counted.discard(file_id)
            self._empty_list_readers.pop(file_id, None)
            runs = await self._load_empty_list_runs()
            if runs.pop(file_id, None) is not None:
                await self._save_empty_list_runs(runs)

    async def _reconcile_drive_restrictions(self, drive: dict) -> None:
        """A drive whose restrictions differ from the ones its items were last synced under is listed again in
        full for every user: a change feed reports no change on an item whose share a restriction now cuts
        or restores. The new restrictions are remembered only once that is done, so a failure repeats it.

        Assumed restrictions (an answer without them) are never saved. The first run that assumes them reads the
        drive again under them, so they reach every item, and marks it; later runs that still assume them keep the
        tokens. The first answer that has them lists the drive again because of the mark."""
        drive_id = drive.get("id")
        if not drive_id:
            return
        if isinstance(drive.get("restrictions"), dict):
            self._drive_restrictions[drive_id] = self._restriction_flags(drive["restrictions"])
        if await self._copies_no_source_access():
            return
        now = await self._drive_restrictions_of(drive_id)
        key = f"{DRIVE_RESTRICTIONS_SYNC_POINT_PREFIX}{drive_id}"
        stored = await self.drive_delta_sync_point.read_sync_point(key)
        assumed = bool((stored or {}).get(DRIVE_RESTRICTIONS_ASSUMED))
        if drive_id in self._assumed_restrictions:
            if not assumed:
                await self._read_drive_again(drive_id, reseed=True)
                # Marked only once the tokens are gone, so a failure in between reads it again next run.
                await self.drive_delta_sync_point.update_sync_point(key, {DRIVE_RESTRICTIONS_ASSUMED: True})
            return
        hidden = [str(g) for g in ((stored or {}).get("hidden_groups") or [])]
        seen = dict(str(e).rpartition("|")[::2] for e in ((stored or {}).get("group_hashes") or []))
        relist = assumed or now != self._restriction_flags(stored)
        for group in hidden:
            if relist:
                break
            # Relist only when it can help: a group hidden earlier can be read now.
            relist = await self._group_member_emails(group) is not None
        # The limits changed or a hidden group can be read: a file shared out of the drive with someone who is not a
        # member reaches them only through their own shared-with-me listing, which no change feed reports again.
        reseed = relist
        # Who is a member at all: a person who leaves a members-only drive keeps no access through a share of their
        # own ("Whether access to items inside this shared drive is restricted to its members",
        # https://developers.google.com/workspace/drive/api/reference/rest/v3/drives), and the drive's change log
        # records only "removal of a member", not its items
        # (https://developers.google.com/workspace/drive/api/guides/about-changes). The member list read here, users
        # and member groups, is the one remembered, so a change after it is caught by the next run; a drive without a
        # remembered list (written before it was kept) is read again once.
        membership = None
        if now.get("driveMembersOnly"):
            users, groups = await self._drive_direct_members(drive_id)
            membership = self._people_digest(users | {f"group:{g}" for g in groups})
            relist = relist or seen.get(DRIVE_DIRECT_MEMBERS_MARK) != membership
        for group, digest in seen.items():
            if relist:
                break
            if group == DRIVE_DIRECT_MEMBERS_MARK:
                continue
            # The grants written for the drive depend on who is in these groups. One that cannot be read now has
            # changed too: the relist hides it, and it is then remembered as hidden, so this happens once.
            people = await self._group_member_emails(group)
            relist = people is None or self._people_digest(people) != digest
        round_key = f"{DRIVE_HOLDER_ROUND_SYNC_POINT_PREFIX}{drive_id}"
        asked = await self.drive_delta_sync_point.read_sync_point(round_key) or {}
        asking = asked.get(DRIVE_ASKING_HOLDERS)
        if not relist and any(now.values()) and asking is None:
            relist = not await self._sharing_is_read(drive_id)
        if not relist:
            if (
                not asking and self.data_entities_processor.full_sync_running(self.connector_id) is True
                and await self._drive_has_synced_member(drive_id) and not await self._drive_sharing_readers(drive_id)
            ):
                # No list replaces the grants people hold on its items: a full sync starts a round of asking them. With no
                # synced member the full sync asks about those no listing shows (`_still_open_by_asking`).
                asking, asked = True, {
                    DRIVE_ASKING_HOLDERS: True, DRIVE_ASKED_AFTER: "", DRIVE_SURE_OF: [], DRIVE_ROUND_FROM: "",
                    DRIVE_ROUND_TURNED: False, "keepOnFullSync": True,
                }
                await self.drive_delta_sync_point.update_sync_point(round_key, asked)
            if asking:
                if asked.get(DRIVE_SURE_OF) and (not any(now.values()) or "driveMembersOnly" not in (stored or {})):
                    # No mark tells when one of these leaves a group from now on, so they are asked as well.
                    fresh = {DRIVE_SURE_OF: [], DRIVE_ROUND_FROM: asked.get(DRIVE_ASKED_AFTER) or "", DRIVE_ROUND_TURNED: False}
                    await self.drive_delta_sync_point.update_sync_point(round_key, fresh)
                    asked = {**asked, **fresh}
                await self._ask_who_still_opens(drive_id, asked)
            self._hidden_groups[drive_id] = set(hidden)
            self._group_digests[drive_id] = seen
            return
        await self._read_drive_again(drive_id, reseed=reseed)
        self._hidden_groups[drive_id] = set()
        self._group_digests[drive_id] = {DRIVE_DIRECT_MEMBERS_MARK: membership} if membership else {}
        self._rebuilding_marks.add(drive_id)
        ask: dict[str, object] = {}
        try:
            if any(now.values()) and not await self._sharing_is_read(drive_id):
                # Nobody reads its items' sharing again, so what is stored gets the new limits here; a failure raises
                # before the new restrictions, and the groups read for them, are saved, so the next run tries again.
                await self._apply_limits_to_stored_items(drive_id)
                # A group split into its people is on no item any more, and its next change is still to be seen.
                for group in {*hidden, *seen} - {DRIVE_DIRECT_MEMBERS_MARK}:
                    people = await self._group_member_emails(group)
                    if people is None:
                        self._hidden_groups[drive_id].add(group)
                    else:
                        self._group_digests[drive_id][group] = self._people_digest(people)
                # A full sync drops the marks: what changed since they were made is not known.
                unmarked = asking is None or "driveMembersOnly" not in (stored or {})
                sure_of = set() if unmarked else await self._people_of_changed_groups(seen, hidden)
                if sure_of is not None:
                    after = ""
                    if asking:  # who an earlier change left to ask is still to be asked, from where that stopped
                        sure_of &= set(asked.get(DRIVE_SURE_OF) or [])
                        after = asked.get(DRIVE_ASKED_AFTER) or ""
                    ask = {
                        DRIVE_ASKING_HOLDERS: True, DRIVE_ASKED_AFTER: after, DRIVE_SURE_OF: sorted(sure_of),
                        DRIVE_ROUND_FROM: after, DRIVE_ROUND_TURNED: False, "keepOnFullSync": True,
                    }
                    # Before the marks: should they not be saved, the next run finds the change again.
                    await self.drive_delta_sync_point.update_sync_point(round_key, ask)
            await self.drive_delta_sync_point.update_sync_point(
                key, {**now, **self._group_marks(drive_id), DRIVE_RESTRICTIONS_ASSUMED: False}
            )
        except BaseException:
            del self._hidden_groups[drive_id], self._group_digests[drive_id]
            raise
        finally:
            self._rebuilding_marks.discard(drive_id)
        if ask:
            await self._ask_who_still_opens(drive_id, ask)

    async def _people_of_changed_groups(self, seen: dict[str, str], hidden: list[str]) -> set[str] | None:
        """The people every group that changed since its mark still holds: whatever one of these groups gave them, it
        gives them now. None: no group changed. Nobody when one that was hidden can be read again: who left it since is
        not known."""
        for group in hidden:
            if await self._group_member_emails(group) is not None:
                return set()
        changed = [
            people for group, digest in seen.items() if group != DRIVE_DIRECT_MEMBERS_MARK
            and self._people_digest(people := await self._group_member_emails(group) or set()) != digest
        ]
        return set.intersection(*changed) if changed else None

    async def _sharing_is_read(self, drive_id: str) -> bool:
        """Whether the listings of a shared drive replace what is stored on its items: a synced user belongs to it, and an
        active Manager, Content manager or Contributor can read their sharing. Its Commenters and Viewers cannot."""
        return await self._drive_has_synced_member(drive_id) and bool(await self._drive_sharing_readers(drive_id))

    async def _ask_who_still_opens(self, drive_id: str, state: dict) -> None:
        """A group the limits split is stored as grants of its people, which don't tell that they came from it. So each
        synced person with a grant of their own on an item of the drive is asked, but for those the changed groups still
        hold. One Google refuses keeps the grant while nobody asked opens the item. About HOLDER_QUESTIONS_A_RUN a run;
        the next run goes on from there, also after another change, until every item was asked about since the latest
        one. One without an answer is asked again by later runs too (`_recheck_parked_holders`). A rate limit ends the questions of the run; where a run meets one at the item the last
        one stopped at for it, that item is left to those later runs."""
        by_email = {u.email.lower(): u for u in self.synced_users if u.email}
        sure_of, asked = set(state.get(DRIVE_SURE_OF) or []), 0
        after, round_from = state.get(DRIVE_ASKED_AFTER) or None, state.get(DRIVE_ROUND_FROM) or None
        turned, limited_at = bool(state.get(DRIVE_ROUND_TURNED)), state.get(DRIVE_LIMITED_AT) or None
        key = f"{DRIVE_HOLDER_ROUND_SYNC_POINT_PREFIX}{drive_id}"
        done = False
        while not done and asked < HOLDER_QUESTIONS_A_RUN:
            page = await self.data_entities_processor.get_records_in_record_group(
                self.connector_id, drive_id, limit=FILTER_CLEANUP_PAGE_SIZE, after_key=after
            )
            unanswered: set[str] = set()
            limited = False
            for record in page:
                holders = () if record.is_placeholder else (await self.data_entities_processor.get_roles_on_record(record.id))[0]
                refused: list[str] = []
                opens = False
                for email in sorted(holders, key=lambda e: e in sure_of):
                    # Those the groups still hold are asked only when a refusal needs somebody who opens the item.
                    if email not in by_email or (email in sure_of and (opens or not refused)):
                        continue
                    asked += 1
                    try:
                        answer = await self._file_state_for(record, by_email[email], self._holder_sources)
                        if answer == "not_found":
                            await self.data_entities_processor.delete_permission_from_record(record.id, email, self.connector_id)
                        elif answer == "refused":
                            refused.append(email)
                        else:
                            opens = True
                    except Exception as e:
                        if limited := isinstance(e, HttpError) and (
                            e.resp.status == HttpStatusCode.TOO_MANY_REQUESTS.value
                            or bool(drive_error_reasons(e) & QUOTA_403_REASONS)
                        ):
                            break
                        unanswered.add(f"{record.external_record_id}::{ASKED_AS_IN_ROUND}")
                        self.logger.debug(f"Not known who can open item {record.external_record_id}: {_failure_summary(e)}")
                # A refusal does not say the item is gone: it takes a grant once somebody opens the item, as in
                # `_settle_stored_grants`. An item left without any grant would count as gone.
                for email in refused if opens else ():
                    try:
                        await self.data_entities_processor.delete_permission_from_record(record.id, email, self.connector_id)
                    except Exception as e:
                        unanswered.add(f"{record.external_record_id}::{ASKED_AS_IN_ROUND}")
                        self.logger.debug(f"A grant on item {record.external_record_id} stays for now: {_failure_summary(e)}")
                if limited and record.id == limited_at:
                    limited = False
                    unanswered.add(f"{record.external_record_id}::{ASKED_AS_IN_ROUND}")
                elif limited:
                    limited_at = record.id
                    break  # the next run goes on with this item
                after = record.id
                # Only compared for being the same: how a store orders its keys is its own.
                done = turned and after == round_from
                if done or asked >= HOLDER_QUESTIONS_A_RUN:
                    break
            if unanswered:
                # They came to be owed in this run, also where the run began with the same entry (see `_recheck_parked_holders`).
                self._owed_at_start -= unanswered
                await self._change_owed_checks(owed=unanswered)
            if not done and not limited and len(page) < FILTER_CLEANUP_PAGE_SIZE and (not page or after == page[-1].id):
                # The last item. The round is whole when it began at the first one, or came by here before.
                done = turned or round_from is None
                after, turned = None, True
            await self.drive_delta_sync_point.update_sync_point(key, {
                DRIVE_ASKING_HOLDERS: False, DRIVE_ASKED_AFTER: "", DRIVE_SURE_OF: [], DRIVE_ROUND_FROM: "", DRIVE_ROUND_TURNED: False,
                DRIVE_LIMITED_AT: "",
            } if done else {
                DRIVE_ASKED_AFTER: after or "", DRIVE_ROUND_TURNED: turned, DRIVE_LIMITED_AT: limited_at if limited else "",
            })
            if limited:
                break
        if not done:
            self.logger.info(f"Shared drive {drive_id}: {asked} grants were checked with Google, the rest is checked by the next runs")

    async def _apply_limits_to_stored_items(self, drive_id: str) -> None:
        """Apply a shared drive's limits to the stored grants of each of its items (`_drop_grants_the_drive_keeps_out`),
        for a drive no synced user lists again."""
        after: str | None = None
        while True:
            page = await self.data_entities_processor.get_records_in_record_group(
                self.connector_id, drive_id, limit=FILTER_CLEANUP_PAGE_SIZE, after_key=after
            )
            for record in page:
                if not record.is_placeholder:
                    await self._drop_grants_the_drive_keeps_out(record, drive_id)
            if len(page) < FILTER_CLEANUP_PAGE_SIZE:
                break
            after = page[-1].id

    async def _drop_grants_the_drive_keeps_out(self, record: Record, drive_id: str | None) -> None:
        """An item whose sharing the reader cannot see keeps its stored grants, but its drive's limits still apply to
        them, as `_restriction_filter` applies them to a list read in full: a person the drive keeps out loses their
        grant, and a group or audience it keeps out loses its grant, a group being replaced by grants for those of its
        people who pass, each with the group's stored role. When the source-account setting cannot be read, all of that
        is still done, and then it raises: what the accounts hold waits for the next try."""
        if not drive_id or drive_id not in self._listed_shared_drive_ids:
            return
        if not any((await self._drive_restrictions_of(drive_id)).values()):
            return
        restrict, may_stay = await self._restriction_filter(drive_id, is_drive=False)
        unread: SourceAccountModeUnread | None = None
        user_roles, group_roles = await self.data_entities_processor.get_roles_on_record(record.id)
        for email in list(user_roles):
            if not may_stay(email):
                try:
                    await self.data_entities_processor.delete_principal_permission_from_record(
                        record.id, email, self.connector_id
                    )
                except SourceAccountModeUnread as e:
                    unread = e
                del user_roles[email]
        held = [
            Permission(external_id=group_id, email=group_id, type=PermissionType(role), entity_type=EntityType.GROUP)
            for group_id, role in group_roles.items()
        ]
        kept = await restrict(held)
        kept_groups = {p.external_id for p in kept if p.entity_type == EntityType.GROUP}
        # A person has one edge and a grant replaces it, so each gets only their highest role from the split groups,
        # and only when it is above the role they already hold.
        best: dict[str, Permission] = {}
        for p in kept:
            email = (p.email or "").lower()
            if p.entity_type != EntityType.GROUP and _role_rank(p) > _role_rank(best.get(email), user_roles.get(email)):
                best[email] = p
        if best:
            await self.data_entities_processor.add_permission_to_record(record, list(best.values()))
        for group in held:
            if group.external_id not in kept_groups:
                await self.data_entities_processor.delete_group_permission_from_record(
                    record.id, group.external_id, self.connector_id
                )
        if unread is not None:
            raise unread
        await self.data_entities_processor.drop_withdrawn_grants(
            record.id, self.connector_id, lambda email: not may_stay(email)
        )

    async def _drop_reporters_grant(
        self,
        record: Record,
        user: AppUser | None,
        sources: dict[str, GoogleDriveDataSource],
        drive_id: str | None,
        *,
        own_feed: bool = False,
        ask_place: bool = True,
    ) -> None:
        """The user who reported a file removed can no longer open it, whatever the others can: their own grant goes
        now. A failure raises, so the change is held and the grant is removed when it is read again, also when the
        file itself is kept. A user no longer in the directory lost every direct grant then (`_apply_user_status`).

        A My Drive item stores its folders' grants as its own, and Drive promises a change entry for each item below a
        changed one only in a shared drive ("When permissions change on a shared drive or an item inside a shared
        drive, ... The change log records a separate entry for the modified item and for each affected descendant",
        https://developers.google.com/workspace/drive/api/guides/about-changes#syncing_permissions_and_capabilities).
        So for a My Drive item, and each stored item below a My Drive folder, this user is asked whether they can still
        open it (`_drop_grants_of_people_who_cannot_open`). An item whose check fails is listed with the other parked
        items and asked about again on later runs, for all its holders and groups (`_recheck_parked_holders`), so the
        retry needs neither this user still synced nor still in the groups; the others, and the change, go on.
        In a shared drive only the stored items below that are filed elsewhere are asked about: the folder came into the
        drive with them, and Drive may name the folder alone.

        Without ``ask_place`` only the grant goes: the caller checks a shared drive item's place without this user
        (`_place_is_settled_without_the_reporter`)."""
        if await self._copies_no_source_access():
            return
        if user is None:
            return
        await self.data_entities_processor.delete_permission_from_record(
            record_id=record.id, user_email=user.email, connector_id=record.connector_id
        )
        if not ask_place:
            return
        try:
            await self._forget_place_the_reporter_contradicts(record, user, sources, drive_id)
        except _RemovalUndecided as e:
            item_drive_id = drive_id or record.external_record_group_id
            if not own_feed or (item_drive_id, (user.email or "").lower()) not in self._drives_walked:
                raise
            # Held here, one item Google keeps failing for would keep the user's drives from being read. Their pass
            # over the drive asks again, each run until it is answered, whatever its checkpoint is.
            self.logger.warning(f"{e}; it is checked again with the user's pass over the drive")
            await self._park_undecided_removal(
                self._undecided_key(user, item_drive_id), f"{record.external_record_id}:{item_drive_id}"
            )
        items = [] if drive_id else [record]
        pending, seen = [record.external_record_id], set()
        while pending and record.mime_type in FOLDER_MIME_TYPES:
            parent_id = pending.pop()
            if parent_id in seen:
                continue
            seen.add(parent_id)
            # Trashed ones too: restored, they would come back still granting this user.
            for child in await self.data_entities_processor.get_records_by_parent(
                self.connector_id, parent_id, visibility=RecordVisibility.ALL
            ):
                if drive_id and child.external_record_group_id == drive_id:
                    continue
                if child.mime_type in FOLDER_MIME_TYPES:
                    pending.append(child.external_record_id)
                items.append(child)
        for item in items:
            try:
                await self._drop_grants_of_people_who_cannot_open(item, sources, only=user)
            except Exception as e:
                self.logger.warning(
                    f"Could not tell whether a user removed from {record.record_name} can still open "
                    f"{item.record_name} ({_failure_summary(e)}); it is checked again on later runs"
                )
                await self._park_holder_recheck(item.external_record_id, None)

    async def _forget_place_the_reporter_contradicts(
        self,
        record: Record,
        user: AppUser,
        sources: dict[str, GoogleDriveDataSource],
        drive_id: str | None,
    ) -> None:
        """A shared drive item inherits from where it is stored. When the user who reported it removed gets "not found"
        for it but still opens the folder it is stored in (or, for one at the root, the drive), it is not there any
        more: it leaves that place and inherits nothing until a reader who is shown its folder places it. One who lost
        the folder or the drive as well says nothing about the item. Any other answer leaves the removal undecided:
        its change is read again, and past the limit the item is listed and checked again on later runs."""
        drive_id = drive_id or record.external_record_group_id
        if not drive_id or not (
            drive_id in self._listed_shared_drive_ids
            or any(reached == drive_id for reached, _ in self._foreign_drives_reached)
        ):
            return
        try:
            stored = await self._stored_in_its_place(record, drive_id)
            if stored is None:  # also what a second report of a proven item finds, so it asks Google nothing
                return
            contradicted = await self._opens_the_place_but_not_the_item(stored, user, sources, drive_id)
        except Exception as e:
            raise _RemovalUndecided(
                f"Whether {record.record_name} is still where it is stored is not known ({_failure_summary(e)})"
            ) from e
        if contradicted:
            self._manager_parents.pop(stored.external_record_id, None)
            await self.data_entities_processor.forget_record_place(stored)

    async def _stored_in_its_place(self, record: Record, drive_id: str) -> Record | None:
        """The record as stored in this drive while it inherits from where it is stored; None when it does not. A
        failed read raises: read as "does not inherit", it would settle a place nobody checked."""
        stored = await self.data_entities_processor.get_record_by_external_id(
            connector_id=self.connector_id, external_record_id=record.external_record_id, raise_on_error=True
        )
        if stored is None or stored.external_record_group_id != drive_id:
            return None
        if await self.data_entities_processor.inheritance_when_unreadable(
            CollectionNames.RECORDS.value, stored.id, raise_on_error=True, written_back=False
        ):
            return stored
        if not stored.parent_external_record_id:  # out of its place already: the cached lists may not be dropped yet
            await self.data_entities_processor._access_changed([self.connector_id])
        return None

    async def _place_is_settled_without_the_reporter(
        self, record: Record, source: GoogleDriveDataSource | None, drive_id: str
    ) -> bool:
        """For a removal on the undecided list whose reporter is no longer synced, or suspended, so cannot be asked about
        the place any more: the item's folder as the member who opens it is shown it (``source``), or as a synced Manager is.
        Where that is not the stored one, the item leaves its place. False when neither is shown a folder: the item
        stays listed. A failed read raises."""
        if await self._copies_no_source_access():
            return True
        stored = await self._stored_in_its_place(record, drive_id)
        if stored is None:
            return True
        parents: list[str] | None = None
        if source is not None:
            seen = await source.files_get(
                fileId=stored.external_record_id, supportsAllDrives=True, fields="driveId,parents"
            )
            parents = seen.get("parents")
            if seen.get("driveId") != drive_id:
                parents = [""]  # in another drive: no folder of this one
        parents = parents or await self._ask_managers_for_parents(stored.external_record_id, drive_id)
        if not parents:
            return False
        if (stored.parent_external_record_id or drive_id) not in parents:
            self._manager_parents.pop(stored.external_record_id, None)
            await self.data_entities_processor.forget_record_place(stored)
        return True

    async def _opens_the_place_but_not_the_item(
        self, stored: Record, user: AppUser, sources: dict[str, GoogleDriveDataSource], drive_id: str
    ) -> bool:
        """Whether Google answers the user "not found" for the item and opens its stored folder, or its drive for one
        at the root. An answer that is not definite raises."""
        source = sources.get(user.email)
        if source is None:
            source = sources[user.email] = await self._build_user_drive_data_source(user)
        try:
            await source.files_get(fileId=stored.external_record_id, supportsAllDrives=True, fields="id")
            return False
        except HttpError as e:
            if is_permission_denied_403(e):
                return False
            if e.resp.status != HttpStatusCode.NOT_FOUND.value:
                raise
        folder_id = stored.parent_external_record_id
        try:
            if folder_id:
                place = await source.files_get(fileId=folder_id, supportsAllDrives=True, fields="id,driveId")
                return place.get("id") == folder_id and place.get("driveId") == drive_id
            return (await source.drives_get(driveId=drive_id, fields="id")).get("id") == drive_id
        except HttpError as e:
            if e.resp.status == HttpStatusCode.NOT_FOUND.value or is_permission_denied_403(e):
                return False
            raise

    async def _park_holder_recheck(
        self, file_id: str, reader_email: str | None, *, changed_drive: bool = False, groups: Collection[str] = (),
    ) -> None:
        """List an item whose holders' check failed (see `_process_drive_item` and `_drop_reporters_grant`), with the
        reader the check left out, so the retry asks the same people. A failed write raises, so the item or the change
        that found it fails and is read again. With ``changed_drive`` the retry keeps only the grants Drive confirms: the
        item is stored where it is now, and nothing else says they are of another drive, so a full sync keeps the list.
        ``groups``: those whose grant such an item loses before all their people have answered. No grant names these
        people any more, so the retry finds them through the group.

        shortcut: one list for the connector, read and rewritten whole; split it if it ever holds many thousands."""
        entry = f"{file_id}:{(reader_email or '').lower()}{':moved' if changed_drive else ''}"  # Drive ids never contain ":"
        await self._change_owed_checks(owed={entry}, groups={f"{file_id}:{group_id}" for group_id in groups})

    def _list_stored_by_sync(self, file_id: str) -> object | None:
        """The sync, if any, whose notes say that it read this file's list and stored it."""
        return self._sync_notes if file_id in self._sync_notes.sharing_read else None

    async def _owe_check_of_refused_write(self, file_id: str) -> None:
        """A sync, or a pass that links new users, has run beside this re-index, so what it asked about a file whose list
        nobody can read is not written. That run may not have met the file, and no feed may report it again: the next run
        asks Drive anew who can open it. A plain check, where who can't be asked stays, or the one owed for a sharing Drive
        refused (`_note_refused_sharing`), which this asking met. None is owed for another file, whose
        list a sync reads when it changes (a member who has left a group must not cost the group its grant there), nor
        when a sync has stored the file's list since the asking began. Its entry differs from the one before it, which it
        replaces: a check answered meanwhile must not take it off the list too.

        shortcut: one that can't be listed waits on this connector for its next round or write, and a restart loses it."""
        asked, stored = self._notes.holders_asked, self._list_stored_by_sync(file_id)
        if file_id not in asked or (stored is not None and stored is not asked[file_id]):
            return
        noted = self._checks_to_list.get(file_id, "").endswith(f":{SHARING_REFUSED}") or file_id in self._notes.sharing_refused
        entry = self._checks_to_list[file_id] = f"{file_id}::{secrets.token_hex(4)}{f':{SHARING_REFUSED}' if noted else ''}"
        try:
            await self._change_owed_checks(owed={entry}, unless_synced=False)
        except Exception as e:
            self.logger.warning(f"The check owed for item {file_id} of a re-index is not listed yet ({type(e).__name__})")

    @retry_on_deadlock()
    async def _change_owed_checks(
        self, *, owed: set[str] | None = None, answered: set[str] | None = None, unless_synced: bool = True,
        groups: Collection[str] = (),
    ) -> None:
        """Every write of the list, on what it holds now: a check that came to be owed meanwhile stays on it. None
        leaves it while no access is written: what was answered, or read, is then not in the stored grants, and what is
        ``owed`` in place of the answered ones is not added beside them. A re-index and a sync may write it from two
        processes, so it is locked before it is read. ``groups`` ("file:group") stay as long as a check of their file
        after a move does."""
        if answered and await self._copies_no_source_access():
            answered = owed = None
        async with self._holder_recheck_lock:
            if owed or answered:
                # One that was answered replaces nothing: a later one may be listed by now.
                refused = {f: e for f, e in self._checks_to_list.items() if e not in (answered or ())}

                def others(stored: dict) -> set[str]:
                    """The list without the earlier checks of these files that leave out nobody: the new one asks the same."""
                    items = (str(x).partition(":") for x in stored.get("items") or [])
                    return {f"{f}:{rest}" for f, _, rest in items if f not in refused or rest == ":moved" or rest[:1] not in ("", ":")}

                def changed(stored: dict) -> dict:
                    items = sorted({*others(stored), *refused.values(), *(owed or ())} - (answered or set()))
                    moved = {x.partition(":")[0] for x in items if x.endswith(":moved")}
                    lost = {*(str(x) for x in stored.get("groups") or []), *groups}
                    return {
                        "items": items,
                        "groups": sorted(x for x in lost if x.partition(":")[0] in moved),
                        "keepOnFullSync": True,
                    }

                point = await self.drive_delta_sync_point.rewrite_sync_point(
                    HOLDER_RECHECK_SYNC_POINT_KEY, changed, unless_synced=unless_synced,
                )
                done = {*refused.values(), *(answered or ())}
                self._checks_to_list = {f: e for f, e in self._checks_to_list.items() if e not in done}
            else:
                point = await self.drive_delta_sync_point.read_sync_point(HOLDER_RECHECK_SYNC_POINT_KEY) or {}
            self._owed_after_move = {str(x) for x in point.get("items") or [] if str(x).endswith(":moved")}

    def _sharing_known(self, file_id: str) -> bool:
        """Whether somebody read this file's list in this run, stored or not."""
        return file_id in self._notes.sharing_read or file_id in self._notes.sharing_not_stored

    async def _note_refused_sharing(self, file_id: str) -> None:
        """Owe a check of all who hold a grant on this file: Drive refused its sharing to who may read it. A sync lists
        the checks of a page together (`_list_refused_sharing`), a re-index each at once. The token keeps a check that is
        answered meanwhile from taking this one off the list."""
        if file_id in self._notes.sharing_refused:
            return
        entry = self._checks_to_list[file_id] = f"{file_id}::{secrets.token_hex(4)}:{SHARING_REFUSED}"
        if self._notes is not self._sync_notes:
            await self._change_owed_checks(owed={entry})
        self._notes.sharing_refused.add(file_id)

    async def _list_refused_sharing(self) -> None:
        """List the checks noted while a page was read, in one write before its checkpoint. When that fails, their files
        are read again by id, or the page is."""
        noted = {f: e for f, e in self._checks_to_list.items() if f in self._sync_notes.sharing_refused}
        if not noted:
            return
        try:
            await self._change_owed_checks(owed=set(noted.values()))
        except Exception as e:
            if (failed := _failed_items.get()) is None:
                raise
            self.logger.warning(f"The checks owed for {len(noted)} item(s) could not be listed ({type(e).__name__})")
            failed.update(noted)

    async def _checks_owed_at_start(self) -> frozenset[str]:
        """The checks owed before this run reads any list. Unknown is none: each is then asked about."""
        try:
            stored = await self.drive_delta_sync_point.read_sync_point(HOLDER_RECHECK_SYNC_POINT_KEY) or {}
            return frozenset(str(x) for x in stored.get("items") or [])
        except Exception as e:
            self.logger.warning(f"The checks owed before this run could not be read ({type(e).__name__})")
            return frozenset()

    async def _checks_owed_after_move(self, file_ids: set[str]) -> set[str]:
        """The listed checks of these files that came with a change of drive. The list is read once a run."""
        if self._owed_after_move is None:
            await self._change_owed_checks()
        return {entry for entry in self._owed_after_move or () if entry.partition(":")[0] in file_ids}

    async def _recheck_parked_holders(self) -> None:
        """Ask again about each item `_park_holder_recheck` listed: every holder and group but the reader the first
        try left out (an item below a lost folder leaves out nobody). One that is gone or answered leaves the list; one
        whose check fails again stays. Nothing here holds a checkpoint."""
        if await self._copies_no_source_access():
            return
        stored = await self.drive_delta_sync_point.read_sync_point(HOLDER_RECHECK_SYNC_POINT_KEY) or {}
        items = [str(x) for x in stored.get("items") or []]
        lost_groups: dict[str, list[str]] = {}
        for lost in stored.get("groups") or []:
            lost_file, _, group_id = str(lost).partition(":")
            lost_groups.setdefault(lost_file, []).append(group_id)
        answered: set[str] = set()
        again: set[str] = set()
        questions = 0
        entries = list(dict.fromkeys([*items, *self._checks_to_list.values()]))
        # In no order, and last: those the run has no questions left for are not the same ones each time.
        late = [x for x in entries if x.endswith(f":{SHARING_REFUSED}")]
        secrets.SystemRandom().shuffle(late)
        for entry in [*(x for x in entries if not x.endswith(f":{SHARING_REFUSED}")), *late]:
            file_id, _, rest = entry.partition(":")
            reader_email, _, kind = rest.partition(":")
            runs, owed_to, named = 0, None, None
            if reader_email.startswith(OWED_GRANT):
                failed, owed_to = reader_email[1:].split(OWED_GRANT, 1)
                runs, reader_email = int(failed), ""
            changed_drive = kind == "moved"
            # A list read in this run and not stored names people Drive cannot be asked about: they stay, and so does the entry.
            not_stored = changed_drive and file_id in self._notes.sharing_not_stored
            try:
                record = await self.data_entities_processor.get_record_by_external_id(
                    connector_id=self.connector_id, external_record_id=file_id
                )
                # A list read and stored in this run is newer than what was asked before the run. One that came to be owed
                # in the run may know more than the list, so it is still asked about.
                settled = not changed_drive and entry in self._owed_at_start and file_id in self._notes.sharing_read
                if kind.endswith(f":{SHARING_REFUSED}"):
                    settled = file_id in self._notes.sharing_read  # somebody else read the list in this run
                    if record is not None and not settled:
                        if questions >= HOLDER_QUESTIONS_A_RUN:
                            continue  # it stays listed
                        # Only who holds a grant on the item itself: asking the others could take nothing away.
                        named = await self.data_entities_processor.get_roles_on_record(record.id)
                        questions += len(named[0]) + AUDIENCE_PROBES * len(named[1])
                if kind == ASKED_AS_IN_ROUND:
                    if record is not None and not settled:
                        await self._ask_holders_again(record)
                elif record is not None and not settled and (not changed_drive or not_stored):
                    await self._drop_grants_of_people_who_cannot_open(
                        record, self._holder_sources, skip_email=None if not_stored else reader_email or None, named=named
                    )
                elif record is not None and changed_drive and file_id not in self._notes.sharing_read:  # its grants are the list read
                    await self._settle_moved_item(
                        record, met_by=reader_email or None, owed_to=owed_to,
                        lost_groups=() if owed_to else lost_groups.get(file_id, ()))  # the check listed with them asks their people
                if not not_stored:
                    answered.add(entry)
            except Exception as e:
                self.logger.warning(f"Still not known who can open item {file_id}: {_failure_summary(e)}")
                if owed_to:  # it only ever adds a grant, so it need not wait for good: a read of the item's list gives it too
                    answered.discard(f"{file_id}::moved")  # this try may have listed it anew, with a group that went
                    answered.add(entry)
                    if runs + 1 < MAX_HELD_RUNS:
                        again.add(f"{file_id}:{OWED_GRANT}{runs + 1}{OWED_GRANT}{owed_to}:moved")
        owed = again | (set(self._checks_to_list.values()) - answered)  # one noted outside a page is not listed yet
        if answered or owed:
            await self._change_owed_checks(owed=owed, answered=answered)

    async def _ask_holders_again(self, record: Record) -> None:
        """The questions of `_ask_who_still_opens` about one item, for all its holders. Raises while one has no answer."""
        by_email = {u.email.lower(): u for u in self.synced_users if u.email}
        holders = () if record.is_placeholder else (await self.data_entities_processor.get_roles_on_record(record.id))[0]
        refused: list[str] = []
        opens = False
        failure: Exception | None = None
        for email in holders:
            if email not in by_email:
                continue
            try:
                answer = await self._file_state_for(record, by_email[email], self._holder_sources)
                if answer == "not_found":
                    await self.data_entities_processor.delete_permission_from_record(record.id, email, self.connector_id)
                elif answer == "refused":
                    refused.append(email)
                else:
                    opens = True
            except Exception as e:
                failure = failure or e
        for email in refused if opens else ():
            try:
                await self.data_entities_processor.delete_permission_from_record(record.id, email, self.connector_id)
            except Exception as e:
                failure = failure or e
        if failure is not None:
            raise failure

    async def _drop_grants_of_people_who_cannot_open(
        self,
        record: Record,
        sources: dict[str, GoogleDriveDataSource],
        *,
        only: AppUser | None = None,
        skip_email: str | None = None,
        named: tuple[dict[str, str], dict[str, str]] | None = None,
        before_losing: Callable[[Collection[str]], Awaitable[None]] | None = None,
    ) -> None:
        """Remove the grant of each synced user the graph says can open the record (``only``: that user) who Drive
        says cannot: files.get answers 404 notFound when "the user doesn't have read access to a file, or the file
        doesn't exist" (https://developers.google.com/workspace/drive/api/guides/handle-errors#not-found). A file in
        the trash still opens: "other users can still access the file in the owner's trash until it's permanently
        deleted" (`trashed`, https://developers.google.com/workspace/drive/api/reference/rest/v3/files).

        A group's grant goes when one of its members gets that 404: a group permission grants "members of a specific
        group" (https://developers.google.com/workspace/drive/api/guides/manage-sharing), so a member who cannot open
        the item shows the group no longer grants it. Members who can open it another way keep their own grants. An
        audience grant (a discoverable share) is checked the same way: the people it always holds decide, and those of
        other domains it may reach only show it is still open.
        With ``only`` the groups asked about are that user's, and when that user still opens the item (perhaps through a
        share of their own) up to AUDIENCE_PROBES of the group's other members are asked too; otherwise up to
        AUDIENCE_PROBES members of each group, picked at random. With ``named`` (as `get_roles_on_record` answers) only
        those people and groups are asked about, and a refusal takes a person's grant only once somebody asked opens the
        item (as in `_ask_holders_again`): it does not say the item is gone. Until then it raises, so the check stays
        listed. Without ``named`` a person whom Google refuses the item loses their own grant like one who gets the 404.
        For a group, a refusal or other error on a member's check decides nothing: a group whose asked members all failed
        to answer is undecided. Every holder and group is tried; then the first failure, or an
        undecided group, raises, so the item, change or parked item is read again rather than taken as kept. A group the
        directory will not list keeps its grant. ``before_losing`` is told of a group before its grant goes; where that fails, the grant stays.

        shortcut: a holder outside this deployment's synced users (an external collaborator) cannot be asked and keeps
        their grant; ask through another source if one appears. A group none of whose asked members is cut off keeps
        its grant; ask more members if that proves too few."""
        synced = await self._synced_user_emails()
        by_email = {u.email.lower(): u for u in self.synced_users if u.email}
        holders = await self.data_entities_processor.get_users_with_permission_to_node(
            record.id, CollectionNames.RECORDS.value, raise_on_error=True
        )
        failure: Exception | None = None  # the first; every other holder and group is still tried
        refused: list[str] = []
        opens = False
        for holder in holders:
            email = (holder.email or "").lower()
            if (
                not email
                or email == (skip_email or "").lower()
                or (only is not None and email != only.email.lower())
                or email not in synced
                or email not in by_email
                or (named is not None and email not in named[0])
            ):
                continue
            try:
                state = await self._file_state_for(record, by_email[email], sources)
                if state in ("open", "trashed"):
                    opens = True
                elif state == "refused" and named is not None:
                    refused.append(holder.email)
                else:
                    self.logger.debug(f"Removing a grant on {record.record_name}: its holder can no longer open it")
                    await self.data_entities_processor.delete_permission_from_record(
                        record_id=record.id, user_email=holder.email, connector_id=record.connector_id
                    )
            except ReindexSuperseded:
                raise
            except Exception as e:
                failure = failure or e
        groups = await self.data_entities_processor.get_groups_with_permission_to_node(
            record.id, CollectionNames.RECORDS.value, raise_on_error=True
        )
        answers: dict[str, bool | None] = {}
        undecided = False

        async def answer(email: str) -> bool | None:
            if email not in answers:
                answers[email] = await self._audience_member_can_open(
                    record, by_email[email], sources, trashed_opens=True
                )
            return answers[email]

        for group in groups:
            group_id = group.source_user_group_id
            if not group_id or (named is not None and group_id not in named[1]):
                continue
            if _is_audience_group(group_id):
                # An audience (a discoverable share): the people it always holds decide, those of other domains it
                # may reach only show it is still open, as for a stored record (`_another_synced_user_can_open`).
                own, more = (set(people) for people in self._audience_people(group_id))
            else:
                # A group the directory will not list cannot be asked about; its grant stays, as for a stored record
                # whose group members cannot be read (`_another_synced_user_can_open`).
                own, more = await self._synced_group_members(group_id) or set(), set()

            def pool_of(people: set[str]) -> list[str]:
                return sorted(e for e in people if e in by_email and e in synced and e != (skip_email or "").lower())

            asked: list[str] = []
            if only is not None:
                if only.email.lower() not in own:
                    continue
                asked.append(only.email.lower())
                # The reporting user still opening it may be through a share of their own: the group's other
                # people answer for the group then.
                if await answer(only.email.lower()) is not True:
                    asked_more: list[list[str]] = []
                else:
                    asked_more = [[e for e in pool_of(own) if e != only.email.lower()], pool_of(more - own)]
            else:
                asked_more = [pool_of(own), pool_of(more - own)]
            for pool in asked_more:
                asked += secrets.SystemRandom().sample(pool, min(max(AUDIENCE_PROBES - len(asked) + (only is not None), 0), len(pool)))
            found = [await answer(e) for e in asked]
            if any(answers[e] is False for e in asked if e in own):
                self.logger.debug(f"Removing a group's grant on {record.record_name}: a member can no longer open it")
                try:
                    if before_losing:
                        await before_losing([group_id])
                    await self.data_entities_processor.delete_group_permission_from_record(
                        record.id, group_id, record.connector_id
                    )
                except ReindexSuperseded:
                    raise
                except Exception as e:
                    failure = failure or e
            elif found and all(f is None for f in found):
                undecided = True  # nobody asked answered: retried, never taken as kept
        if refused and not (opens or any(answers.values())):
            raise failure or _RemovalUndecided(f"Drive refuses {record.record_name} to everybody asked about it")
        for email in refused:
            try:
                await self.data_entities_processor.delete_permission_from_record(record.id, email, record.connector_id)
            except ReindexSuperseded:
                raise
            except Exception as e:
                failure = failure or e
        if failure is not None:
            raise failure
        if undecided:
            # The item fails (and is read again by id), or the change or parked item stays listed.
            raise _RemovalUndecided(f"Whether a member of a group granted on {record.record_name} can open it is unknown")

    async def _settles_stored_grants(self) -> bool:
        """Whether this run is a full sync that can lift the connector's access limit: what is stored on an item whose
        sharing nobody can read is then settled person by person (`_settle_stored_grants`)."""
        processor = self.data_entities_processor
        return (
            processor.full_sync_running(self.connector_id)
            and bool(await processor.get_access_limit(self.connector_id))
            and not await self._copies_no_source_access()
        )

    async def _settle_moved_item(
        self, record: Record, *, reader: str | None = None, met_by: str | None = None, owed_to: str | None = None,
        lost_groups: Collection[str] = (),
    ) -> None:
        """`_settle_stored_grants` for an item that changed drive. Where that fails, for any reason, what Drive answers
        still takes grants away as for an item that stayed: at once by the answers there are, then by a plain check, which
        leaves out who met the item. The failure is raised all the same, so the item is asked about again, and with it the
        people of each group that goes here: they are listed before it does."""

        async def before_losing(groups: Collection[str]) -> None:
            await self._park_holder_recheck(record.external_record_id, met_by, changed_drive=True, groups=groups)

        try:
            await self._settle_stored_grants(
                record, reader=reader, moved=True, owed_to=owed_to, lost_groups=lost_groups, before_losing=before_losing)
        except ReindexSuperseded:
            raise
        except Exception:
            try:
                await self._drop_grants_of_people_who_cannot_open(
                    record, self._holder_sources, skip_email=met_by, before_losing=before_losing)
            except ReindexSuperseded:
                raise
            except Exception as e:
                self.logger.debug(f"Not known who else can open item {record.external_record_id}: {_failure_summary(e)}")
            raise

    async def _settle_stored_grants(
        self, record: Record, *, reader: str | None = None, moved: bool = False, owed_to: str | None = None,
        lost_groups: Collection[str] = (), before_losing: Callable[[Collection[str]], Awaitable[None]] | None = None,
    ) -> bool:
        """Replace an item's stored grants by those Drive confirms now, by asking everyone they name or reach. Returns
        whether someone opens it (in the trash, nobody does, though its grants stay).

        A few of a group's people opening the item does not show that the group still grants it: the group may have been
        replaced at the source by shares to most of them. So a group keeps its grant only when every person in it was
        asked and opens the item. Otherwise it goes, and each of its people who opens the item gets a read grant of
        their own. A person's own grant stays, with its role, only when they open the item. Someone who cannot be asked
        (outside the synced users, or refused by Google) confirms nothing. ``reader`` just read the
        item. A check that fails for another reason raises, so the item is checked again. So does an item nobody opens
        while someone was refused or a group's people are unknown: that is no "it is gone". Before it raises, only
        own grants go: those of the people Drive clearly said cannot open it, and, once someone opens the item, of
        those Google refused. No other answer can change that. Everything else stays as stored, groups included; with
        ``moved`` the grants of those Drive refuses the item go as well, and the groups of who cannot open it, once
        ``before_losing`` was told of them; their people who open it then hold a read grant of their own. One such grant
        that can't be written is listed for a later run, whose ``owed_to`` is asked as well, though nothing stored names
        them any more: only "it is open" then gives them a read grant. ``lost_groups`` went in an earlier try: their people
        are asked too, and get a grant of their own when they open the item. What is found is stored, and then it raises,
        so they are asked again, while such a group's people cannot be listed or Google's answer about one of them may
        still change.

        shortcut: one files.get per person and item, HOLDER_CHECKS at a time, and a client kept per person for the run;
        batch them per person if a large group on many such items makes this full sync too slow."""
        processor = self.data_entities_processor
        synced = await self._synced_user_emails()
        by_email = {u.email.lower(): u for u in self.synced_users if u.email}
        reader = (reader or "").lower()
        holders = await processor.get_users_with_permission_to_node(
            record.id, CollectionNames.RECORDS.value, raise_on_error=True
        )
        person_roles, group_roles = await processor.get_roles_on_record(record.id)
        # Per group: everyone it holds; None when that is not known.
        people: dict[str, set[str] | None] = {}
        for group_id in group_roles:
            if _is_audience_group(group_id):
                own, more = self._audience_people(group_id)
                people[group_id] = {*own, *more}
            else:
                await self._synced_group_members(group_id)
                people[group_id] = self._group_people.get(group_id)
        named = {(h.email or "").lower() for h in holders} | set(person_roles)
        known_people = named.union(*(p for p in people.values() if p))
        counted = known_people | ({owed_to} if owed_to else set())
        everyone = set(counted)
        unlisted = False
        for group_id in set(lost_groups) - set(people):
            if _is_audience_group(group_id):
                everyone.update(*self._audience_people(group_id))
                known = group_id in self._audience_members  # not when its write failed in this run
            else:
                await self._synced_group_members(group_id)
                members = self._group_people.get(group_id)
                everyone |= members or set()
                known = members is not None
            # One that is no longer stored was deleted at the source (`_remove_deleted_groups`): it holds nobody.
            unlisted |= not known and await processor.get_user_group_by_external_id(
                self.connector_id, group_id, raise_on_error=True) is not None
        opened = {reader} & everyone
        ask = sorted(e for e in everyone - opened if e in synced and e in by_email)

        async def state_of(email: str) -> str:
            try:
                return await self._file_state_for(record, by_email[email], self._holder_sources)
            except Exception as e:
                # Refused for this person (Drive is off for them, say), or no such account: asking again answers the same.
                if (isinstance(e, HttpError) and is_unrecognised_403(e)) or (
                    classify_access_problem(e, personal=False, impersonating_admin=False) is AccessProblem.USER_UNAVAILABLE
                ):
                    return "unavailable"
                raise

        states: dict[str, str] = {}

        async def give_read(keep: list[str]) -> None:
            try:
                await processor.add_permission_to_record(record, [
                    Permission(email=e, external_id=self._listed_id(e), type=PermissionType.READ, entity_type=EntityType.USER)
                    for e in keep
                ])
            except ReindexSuperseded:
                raise
            except Exception:
                # One write for all of them. ``owed_to`` is listed already, with its failed runs.
                if owed := {
                    f"{record.external_record_id}:{OWED_GRANT}0{OWED_GRANT}{email}:moved" for email in keep if email != owed_to
                }:
                    await self._change_owed_checks(owed=owed)
                raise

        async def drop_answered() -> None:
            # Once someone opens the item, no missing answer can keep the grant of a person who was refused.
            known = opened or reader
            answers = {"not_found", *(("refused",) if known or moved else ()), *(("unavailable",) if known else ())}
            changes = [
                partial(processor.delete_permission_from_record,
                        record_id=record.id, user_email=holder.email, connector_id=record.connector_id)
                for holder in holders if states.get((holder.email or "").lower()) in answers
            ]
            going = {
                group_id for group_id, members in people.items() if moved and any(
                    states.get(e) == "not_found"
                    for e in (self._audience_people(group_id)[0] if _is_audience_group(group_id) else members) or ()
                )
            }
            if going and before_losing:
                await before_losing(going)
            through_others = set().union(*(members or () for group_id, members in people.items() if group_id not in going))
            for group_id, members in people.items():
                if group_id in going:
                    # Who opens the item keeps it when the group goes.
                    if keep := sorted((members & opened) - set(person_roles) - through_others):
                        changes.append(partial(give_read, keep))
                    changes.append(partial(
                        processor.delete_group_permission_from_record, record.id, group_id, record.connector_id))
            if found := sorted(opened - known_people):
                changes.append(partial(give_read, found))
            # One that fails stops no other, and hides nothing: the caller raises why it could not settle.
            for change in changes:
                try:
                    await change()
                except ReindexSuperseded:
                    raise
                except Exception as e:
                    self.logger.warning(f"Could not change a grant on item {record.external_record_id}: {_failure_summary(e)}")

        failure: BaseException | None = None
        for start in range(0, len(ask), HOLDER_CHECKS):
            batch = ask[start:start + HOLDER_CHECKS]
            answers = await asyncio.gather(*(state_of(e) for e in batch), return_exceptions=True)
            states.update((e, a) for e, a in zip(batch, answers, strict=True) if isinstance(a, str))
            # The others are asked all the same: one who never answers must not keep the grants of those after them.
            failure = failure or next((a for a in answers if isinstance(a, BaseException)), None)
        opened |= {e for e, state in states.items() if state == "open" or (state == "trashed" and (e in known_people or e not in counted))}
        if failure:
            await drop_answered()
            raise failure
        if not opened and not reader:
            unknown = [
                g for g, members in people.items()
                if members is None or (_is_audience_group(g) and g not in self._audience_members)
            ]
            try:
                if unknown or {"refused", "unavailable"} & {states[e] for e in counted & states.keys()}:
                    raise _RemovalUndecided(f"Nobody asked said whether {record.record_name} is still there")
                self._raise_if_cut_listing_left_out(record, everyone, None)
            except _RemovalUndecided:
                await drop_answered()
                raise

        kept_groups = {g for g, members in people.items() if members and members <= opened}
        through_groups = set().union(*(people[g] for g in kept_groups))
        confirmed = [
            *(Permission(external_id=g, email=g, type=PermissionType(group_roles[g]), entity_type=EntityType.GROUP)
              for g in sorted(kept_groups)),
            *(Permission(email=e, external_id=self._listed_id(e), type=PermissionType(person_roles.get(e, PermissionType.READ.value)),
                         entity_type=EntityType.USER)
              for e in sorted(opened) if e in person_roles or e not in through_groups),
        ]
        try:
            await processor.replace_record_grants(record, confirmed)
        except ReindexSuperseded:
            raise
        except Exception:
            if moved:
                await drop_answered()
            raise
        if gone := (len(group_roles) - len(kept_groups)) + len(set(person_roles) - opened):
            self.logger.debug(f"{gone} stored grant(s) on {record.record_name} were not confirmed and were removed")
        if unlisted or "unavailable" in {state for e, state in states.items() if e not in counted}:
            raise _RemovalUndecided(f"Whether a member of a group {record.record_name} lost can open it is unknown")
        return bool(reader) or "open" in states.values()

    async def _queue_limited_subtree(self, drive_id: str, folder_id: str) -> None:
        """Note a folder that turned limited on the checkpoint at once: the user's feed checkpoint can move past
        the change before the run settles the folder's descendants, and nothing would report it again. A folder
        already waiting starts over: it turned limited again."""
        async with self._limited_pending_lock:
            await self._rewrite_limited_pending(lambda stored: [
                {"drive": d, "folder": f, **state}
                for (d, f), state in {**stored, (drive_id, folder_id): {"after": None, "stripped": False, "retry": []}}.items()
            ])

    async def _drive_role_of(self, drive_id: str, email: str) -> str | None:
        """The highest role (a PermissionType value) a shared drive's member list gives a person, directly or through
        a member group; None when it names them nowhere. A member group the directory cannot list adds nothing."""
        email, best = email.lower(), None
        for permission in await self._drive_acl(drive_id):
            if permission.entity_type == EntityType.USER:
                named = (permission.email or "").lower() == email
            elif permission.entity_type == EntityType.GROUP and permission.external_id:
                named = email in (await self._group_member_emails(permission.external_id) or ())
            else:
                named = False
            if named and PERMISSION_HIERARCHY.get(permission.type.value, 0) > PERMISSION_HIERARCHY.get(best or "", 0):
                best = permission.type.value
        return best

    async def _drive_members_by_role(self, drive_id: str) -> tuple[list[str], list[str]]:
        """Active Workspace users who are a shared drive's Managers, and those who are its Content managers or
        Contributors, directly or through a member group, this run. Not only those this deployment syncs: reading an
        item's sharing as one syncs nothing of theirs. A member group the directory cannot list adds nobody."""
        if drive_id not in self._drive_managers:
            by_type: dict[PermissionType, list[str]] = {PermissionType.OWNER: [], PermissionType.WRITE: []}
            for permission in await self._drive_acl(drive_id):
                if permission.type not in by_type:
                    continue
                if permission.entity_type == EntityType.USER and permission.email:
                    by_type[permission.type].append(permission.email.lower())
                elif permission.entity_type == EntityType.GROUP and permission.external_id:
                    people = await self._group_member_emails(permission.external_id)
                    if people is None:  # unknown, not empty: who can read sharing is not known
                        self._drive_sharers_unread.add(drive_id)
                    by_type[permission.type].extend(sorted(people or ()))
            active = {u.email.lower() for u in self.synced_users if u.email and u.is_active}
            managers = [e for e in dict.fromkeys(by_type[PermissionType.OWNER]) if e in active]
            writers = [e for e in dict.fromkeys(by_type[PermissionType.WRITE]) if e in active and e not in managers]
            self._drive_managers[drive_id] = (managers, writers)
            if not managers and not writers:
                self.logger.warning(
                    f"Shared drive {drive_id} has no active member who can read its items' sharing, so its members "
                    "reach them through the drive only. Adding an active Manager to the drive restores exact sharing"
                )
        return self._drive_managers[drive_id]

    async def _drive_sharing_readers(self, drive_id: str) -> list[str]:
        """Who can read a shared drive item's sharing, Managers first: "Can access detailed file permissions" is Yes
        for Managers, Content managers and Contributors, No for Commenters and Viewers
        (https://developers.google.com/workspace/drive/api/guides/ref-roles). Only Managers keep access through a
        limited folder (https://developers.google.com/workspace/drive/api/guides/limited-expansive-access), so a
        Content manager or Contributor a limit cuts out is passed over when their read is refused."""
        managers, writers = await self._drive_members_by_role(drive_id)
        return [*managers, *writers]

    async def _permissions_as_drive_manager(
        self, file_id: str, drive_id: str, user_email: str | None, read_as: dict
    ) -> tuple[list[Permission], bool, list[str]] | None:
        """The item's permission list read as a member of its shared drive who can read sharing (Managers first,
        then Content managers and Contributors), for a reader who cannot. None when none could read it: the
        reader's own grant is all that is known then.

        `user_email` stays the reader, so a link share still grants the reader as their own full read would. The
        list is the same for every member of the drive, so it is read once per item and run for all of them, the
        members' syncs that run side by side included."""
        member = (user_email or "").lower() in await self._drive_member_email_list(drive_id)
        # Read with its Managers' grants for a reader who is not shown its folder, without them for one who is.
        key = (file_id, None if member else (user_email or "").lower(), bool(read_as.get("keep_managers")))
        async with self._manager_read_locks.setdefault(key, asyncio.Lock()):
            if key not in self._manager_reads:
                self._manager_reads[key] = await self._read_as_drive_manager(file_id, drive_id, user_email, read_as)
        read = self._manager_reads[key]
        if read is None:
            return None
        permissions, is_fallback, shared = read
        return DrivePermissionBatch(
            list(permissions),
            saw_permission_details=getattr(permissions, "saw_permission_details", False),
            user_grants=getattr(permissions, "user_grants", None),
            grant_details_seen=getattr(permissions, "grant_details_seen", False),
            allowed_email=getattr(permissions, "allowed_email", None),
        ), is_fallback, list(shared)

    async def _read_as_drive_manager(
        self, file_id: str, drive_id: str, user_email: str | None, read_as: dict
    ) -> tuple[list[Permission], bool, list[str]] | None:
        by_email = {u.email.lower(): u for u in self.synced_users if u.email and u.is_active}
        tried, unanswered = 0, False
        for email in await self._drive_sharing_readers(drive_id):
            if email == (user_email or "").lower() or email not in by_email:
                continue
            if tried >= MAX_IMPERSONATION_CANDIDATES:
                break
            tried += 1
            source = self._manager_sources.get(email)
            if source is None:
                source = self._manager_sources[email] = await self._build_user_drive_data_source(by_email[email])
            try:
                # can_share: an empty list from one who can read sharing is not an answer; the next is asked.
                read = await self._fetch_permissions(
                    file_id, is_drive=False, user_email=user_email, drive_data_source=source, can_share=True, **read_as
                )
            except _EmptyPermissionList:
                unanswered = True
                continue
            except HttpError as e:
                if e.resp.status == HttpStatusCode.NOT_FOUND.value or is_permission_denied_403(e):
                    continue
                raise
            if not read[1]:
                return read
        if unanswered:
            # One who can read sharing got no entries, which is not a list: nothing is decided from it.
            raise _EmptyPermissionList(f"No one who can read the sharing of {file_id} got a list")
        if drive_id in self._drive_sharers_unread:
            raise RuntimeError(f"Who can read the sharing of shared drive {drive_id} is unknown: a group was not listed")
        return None

    async def _parents_as_drive_manager(
        self, metadata: dict, user_email: str | None = None, stored: Record | None = None, *, asks_left: int = 2
    ) -> list[str] | None:
        """The item's folder as somebody who is shown it sees it now, for a reader Drive leaves ``parents`` out for:
        members of its shared drive (Managers first), then the reader who was shown it last in this run. None when no
        one asked is shown it, nobody is known to ask in a drive that is not of this Workspace, or only what the reader
        is told speaks for its place (`_contradicts_open_place`). Any other failure raises, so the item is read again
        rather than placed on a guess."""
        file_id, drive_id = metadata.get("id"), metadata.get("driveId")
        if not drive_id:
            self._manager_parents.pop(file_id, None)
            return None
        if await self._copies_no_source_access():
            return None
        if metadata.get("parents"):
            # Drive names the folder the item is in or none, to a member and to anyone else: for those not shown it,
            # this reader is asked again, as the item may have moved since. Not when asking gave that same folder.
            seen_in, parents, asked, shown_to = self._manager_parents.get(file_id) or (None, None, False, None)
            if (seen_in, parents, shown_to) != (drive_id, metadata["parents"], None):
                self._manager_parents[file_id] = (
                    drive_id, list(metadata["parents"]), asked and seen_in == drive_id, (user_email or "").lower()
                )
            return None
        async with self._manager_read_locks.setdefault((file_id, "parents"), asyncio.Lock()):
            known = self._manager_parents.get(file_id)
            seen_in, _, asked, shown_to = known or (None, None, False, None)
            if seen_in != drive_id or not asked or shown_to is not None:
                people = await self._who_is_shown_folders(drive_id)
                if not people and seen_in != drive_id and drive_id not in self._listed_shared_drive_ids:
                    return None
                answer, failure = await self._ask_or_failure(file_id, drive_id, people)
                shown_by = None
                if isinstance(answer, _NoFolder) and seen_in == drive_id and shown_to and shown_to not in people:
                    # The reader who was shown it last in this run, asked again: it may have moved since.
                    again, failed = await self._ask_or_failure(file_id, drive_id, await self._active_people([shown_to]))
                    if not isinstance(again, _NoFolder):
                        answer, failure, shown_by = again, None, shown_to
                    elif again is _NoFolder.NOT_SHOWN:
                        answer = again
                    failure = failure or failed
                if shown_by or failure:
                    place = answer[0] if shown_by else stored and stored.parent_external_record_id
                    if (shown_by or stored) and await self._contradicts_open_place(drive_id, user_email, place, failure):
                        # It is filed nowhere now, and read again: by id as this reader, and as the people of that place.
                        await self._owe_place(
                            file_id, drive_id, [shown_by] if shown_by else await self._people_of_folders_above(stored))
                        answer = _NoFolder.NOT_SHOWN
                    elif failure:
                        raise failure
                parents = None if isinstance(answer, _NoFolder) else answer
                if self._manager_parents.get(file_id) is known:
                    # With a member group not listed, having nobody to ask is no answer either.
                    told = answer is not _NoFolder.REFUSED and not (
                        answer is _NoFolder.NOBODY and drive_id in self._drive_members_unread)
                    self._manager_parents[file_id] = (drive_id, parents, told, None)
                    return parents
            else:
                return known[1]
        # Another reader was told a folder while these were asked: asked again, that reader too, or it is filed nowhere.
        if not asks_left:
            return None
        return await self._parents_as_drive_manager(metadata, user_email, stored, asks_left=asks_left - 1)

    async def _ask_or_failure(
        self, file_id: str, drive_id: str, people: list[str]
    ) -> tuple[list[str] | _NoFolder, Exception | None]:
        try:
            return await self._ask_for_parents(file_id, drive_id, people), None
        except Exception as e:
            return _NoFolder.REFUSED, e

    async def _active_people(self, emails: list[str]) -> list[str]:
        active = {u.email.lower() for u in self.synced_users if u.email and u.is_active}
        return [email for email in emails if email in active]

    async def _contradicts_open_place(
        self, drive_id: str, user_email: str | None, folder_id: str | None, failure: Exception | None
    ) -> bool:
        """Whether a reader who is told no folder is a member of the drive, and this folder is open as stored. A member
        is told every folder but those behind a limited one: the item left it, or the folder is limited since, and its
        stored access would still let in those it keeps out now. With ``failure``, nobody answered for now."""
        if failure is not None and _failed_items.get() is None:
            return False  # nothing would read it again
        try:
            member = await self._reads_as_drive_member(drive_id, user_email)
        except Exception:
            return False  # a member group cannot be listed
        return member and await self._limited_from(folder_id) is None

    async def _owe_place(self, file_id: str, drive_id: str, people: list[str], *, was_in: str | None = None) -> None:
        """Have an item read again until it is filed: by id as the present reader, as an item whose read failed but
        without holding the feed, and at the end of this run or a later one as somebody of the drive or one of these
        people (`_place_owed_items`). Past MAX_FAILED_ITEMS items the drive is listed again in full instead, as for the
        other lists of ids: its members' listings file them, and until then they inherit nothing. ``was_in``: the drive it
        was filed in before, while nobody there could say whether it left."""
        from app.connectors.sources.google.drive.team.connector import MAX_FAILED_ITEMS

        async with self._places_owed_lock:
            owed, whole = await self._owed_places()
            before = [f"{WAS_IN}{was_in}"] if was_in else [x for x in owed.get(file_id, [])[1:] if x.startswith(WAS_IN)]
            entry = [drive_id, *before, *people]
            if self._drives_of_owed(entry) <= whole:
                return
            if file_id not in owed and len(owed) >= MAX_FAILED_ITEMS:
                await self._save_owed_places(owed, whole | self._drives_of_owed(entry))
                return
            if owed.get(file_id) != entry:
                await self._save_owed_places({**owed, file_id: entry}, whole)
        if (failed := _failed_items.get()) is not None:
            failed.add(file_id)

    @staticmethod
    def _drives_of_owed(entry: list[str]) -> set[str]:
        """The shared drives whose full listing would file this item: the one it is listed for, and the one it was in."""
        return {d for d in (entry[0], *(x[len(WAS_IN):] for x in entry[1:] if x.startswith(WAS_IN))) if d}

    async def _owed_places(self) -> tuple[dict[str, list[str]], set[str]]:
        """The items to file, and the drives to list again in full because there are too many. Read once a run."""
        if self._places_owed is None:
            stored = await self.drive_delta_sync_point.read_sync_point(PLACES_OWED_SYNC_POINT_KEY) or {}
            self._places_owed = json.loads(stored.get("items") or "{}"), set(json.loads(stored.get("whole") or "[]"))
        return self._places_owed

    async def _save_owed_places(self, owed: dict[str, list[str]], whole: set[str]) -> None:
        await self.drive_delta_sync_point.update_sync_point(
            PLACES_OWED_SYNC_POINT_KEY,
            {"items": json.dumps(owed, sort_keys=True), "whole": json.dumps(sorted(whole))},
        )
        self._places_owed = owed, whole

    async def _place_owed_items(self) -> None:
        """Read each item `_owe_place` listed as somebody who is shown its folder, and file it there. It leaves the list
        when it is filed or gone, or when somebody was asked and nobody is shown it. With nobody to ask it stays, also in
        later runs: what bounds the list is that its drive is listed again in full."""
        owed, whole = await self._owed_places()
        if not (owed or whole) or await self._copies_no_source_access():
            return  # nothing to do, or nothing would be written
        listed: set[str] = set()
        for drive_id in sorted(whole):
            try:
                await self._read_drive_again(drive_id, reseed=False)
                listed.add(drive_id)
            except Exception as e:
                self.logger.warning(f"A shared drive could not be set to be listed again ({_failure_summary(e)}); next run")
        items = [file_id for file_id, entry in sorted(owed.items()) if not self._drives_of_owed(entry) <= whole]
        done = {file_id for file_id, entry in owed.items() if self._drives_of_owed(entry) <= listed}

        async def place(file_id: str) -> None:
            drive_id, *people = owed[file_id]
            was_in = next((x[len(WAS_IN):] for x in people if x.startswith(WAS_IN)), None)
            try:
                back = await self._file_back(file_id, was_in) if was_in else False
                if back or (
                    (not drive_id or await self._place_owed_item(file_id, drive_id, await self._active_people(people)))
                    and (back is False or await self._is_filed(file_id))
                ):
                    done.add(file_id)
            except Exception as e:
                self.logger.warning(f"An item could not be filed again ({_failure_summary(e)}); next run")

        for start in range(0, len(items), OWED_PLACES_AT_A_TIME):
            await asyncio.gather(*(place(file_id) for file_id in items[start:start + OWED_PLACES_AT_A_TIME]))
        if items and await self._copies_no_source_access():
            done -= set(items)  # the licence ended meanwhile, so what they were given may not be written
        if done or listed:
            async with self._places_owed_lock:  # what was listed meanwhile, or listed anew, stays
                now, whole = await self._owed_places()
                await self._save_owed_places(
                    {f: entry for f, entry in now.items() if f not in done or entry != owed[f]}, whole - listed)

    async def _file_back(self, file_id: str, was_in: str) -> bool | None:
        """Whether an item is filed in the drive it was in before, or gone: the people of that drive are asked, and who is
        shown it there files it. False when they say it is not there, None while they can't be asked."""
        record = await self.data_entities_processor.get_record_by_external_id(
            connector_id=self.connector_id, external_record_id=file_id, raise_on_error=True
        )
        if record is None or (record.external_record_group_id == was_in and await self._is_filed(file_id)):
            return True
        members = await self._who_is_shown_folders(was_in)
        if not members and was_in not in self._listed_shared_drive_ids and (
            await self._admin_sees_drive(was_in) is False and not await self._foreign_drive_members(was_in)
        ):
            return False  # that drive is gone
        unknown = not members
        for email in members:
            shown, _ = await self._ask_or_failure(file_id, was_in, [email])
            if not isinstance(shown, _NoFolder):
                # Shown there just now: if this read says otherwise, the next run asks again.
                return await self._place_as_manager(
                    record, was_in, email, self._manager_sources[email], unshown=False) or None
            unknown = unknown or shown is not _NoFolder.NOT_SHOWN
        return None if unknown else False

    async def _is_filed(self, file_id: str) -> bool:
        """Whether an item inherits from a place, or is gone."""
        record = await self.data_entities_processor.get_record_by_external_id(
            connector_id=self.connector_id, external_record_id=file_id, raise_on_error=True
        )
        return record is None or await self.data_entities_processor.inheritance_when_unreadable(
            CollectionNames.RECORDS.value, record.id, raise_on_error=True, written_back=False)

    async def _place_owed_item(self, file_id: str, drive_id: str, people: list[str]) -> bool:
        """Whether that needs no other try. The drive's own people are asked first and believed, as in any read of theirs.
        What the others are shown waits while that folder is open as stored: what tells the drive's other members apart
        is not known yet."""
        record = await self.data_entities_processor.get_record_by_external_id(
            connector_id=self.connector_id, external_record_id=file_id, raise_on_error=True
        )
        if record is None or record.external_record_group_id not in (None, drive_id):
            return True
        if await self.data_entities_processor.inheritance_when_unreadable(
            CollectionNames.RECORDS.value, record.id, raise_on_error=True, written_back=False
        ):
            return True
        members = await self._who_is_shown_folders(drive_id)
        failure, asked, waits = None, False, False
        if not members and drive_id not in self._listed_shared_drive_ids:
            if await self._admin_sees_drive(drive_id) is False and not await self._foreign_drive_members(drive_id):
                return True  # the drive is gone, or nobody here is a member of it any more
            waits = True  # a listing that left the drive out, or members who are not synced now
        elif not members and drive_id in self._drive_members_unread:
            waits = True
        for email in dict.fromkeys([*members, *people]):
            shown, failed = await self._ask_or_failure(file_id, drive_id, [email])
            failure = failure or failed
            if isinstance(shown, _NoFolder):
                asked, waits = asked or shown is _NoFolder.NOT_SHOWN, waits or shown is _NoFolder.REFUSED
            elif email in members or await self._limited_from(shown[0]) is not None:
                return await self._place_as_manager(record, drive_id, email, self._manager_sources[email])
            else:
                waits = True
        if failure:
            raise failure
        return asked and not waits

    async def _who_is_shown_folders(self, drive_id: str) -> list[str]:
        """The active Workspace users to ask for an item's folder: the drive's Managers and writers, else a few of its
        other members, who are shown every folder but those behind a limited one (its Managers may be of another
        account, or suspended). Of another organization's drive, a few of the members kept for it, those who listed it
        in this run first."""
        active = {u.email.lower() for u in self.synced_users if u.email and u.is_active}
        if drive_id not in self._listed_shared_drive_ids:
            if await self._admin_sees_drive(drive_id) is not False:
                return []
            members = active & await self._foreign_drive_members(drive_id)
            return sorted(members, key=lambda e: ((drive_id, e) not in self._foreign_drives_reached, e))[:MEMBERS_ASKED_FOR_A_FOLDER]
        if readers := [email for email in await self._drive_sharing_readers(drive_id) if email in active]:
            return readers[:MAX_IMPERSONATION_CANDIDATES]
        members = dict.fromkeys(await self._drive_member_email_list(drive_id))
        return [email for email in members if email in active][:MEMBERS_ASKED_FOR_A_FOLDER]

    async def _ask_managers_for_parents(self, file_id: str, drive_id: str) -> list[str] | None:
        answer = await self._ask_for_parents(file_id, drive_id, await self._who_is_shown_folders(drive_id))
        return None if isinstance(answer, _NoFolder) else answer

    async def _ask_for_parents(self, file_id: str, drive_id: str, emails: list[str]) -> list[str] | _NoFolder:
        """The item's folder as the first of these people who is shown it sees it, or why there is none. When nobody is
        shown it and one of them could not be asked for now, that failure raises. One who does not read the drive's
        sharing, and whom Google refuses for good, is passed over, for the rest of the run too."""
        sharing_readers = (
            await self._drive_sharing_readers(drive_id) if drive_id in self._listed_shared_drive_ids else ()
        )
        by_email = {u.email.lower(): u for u in self.synced_users if u.email and u.is_active}
        failure: Exception | None = None
        answered = False
        for email in emails:
            if email in self._not_asked_for_folders and email not in sharing_readers:
                continue
            try:
                source = self._manager_sources.get(email)
                if source is None:
                    source = self._manager_sources[email] = await self._build_user_drive_data_source(by_email[email])
                seen = await source.files_get(fileId=file_id, supportsAllDrives=True, fields="driveId,parents")
            except Exception as e:
                if not isinstance(e, HttpError) or not (
                    e.resp.status == HttpStatusCode.NOT_FOUND.value or is_permission_denied_403(e)
                ):
                    if email not in sharing_readers and _cannot_be_asked(e):
                        self._not_asked_for_folders.add(email)
                    else:
                        failure = failure or e
                else:
                    answered = True
                continue
            answered = True
            if seen.get("parents") and seen.get("driveId") == drive_id:
                return list(seen["parents"])
        if failure is not None:
            raise failure
        if answered:
            return _NoFolder.NOT_SHOWN
        return _NoFolder.REFUSED if emails else _NoFolder.NOBODY

    async def _stored_item_as_it_is_now(
        self, stored: Record, metadata: dict, source: GoogleDriveDataSource, *, moved: bool
    ) -> dict | None:
        """The metadata to go on with for a stored item that a list or a change names in another drive (``moved``) or
        folder than the stored one: the list may be behind Drive. None: it stays as it is stored.

        That is what this reader is shown by id now. When they are not shown it, or it is in a third place, somebody of the
        stored place is asked. If nobody is shown it there, what it holds from there must not stay: the item goes on
        without a folder, so it inherits nothing, its reader is given nothing, its holders are asked, and it is read again
        until it is filed: in the drive it was in too, when its people gave no answer now."""
        file_id, drive_id, stored_in = stored.external_record_id, metadata.get("driveId"), stored.external_record_group_id
        folder = stored.parent_external_record_id or stored_in  # an item at the top of a drive is stored without one
        failure: Exception | None = None
        try:
            now = await source.files_get(fileId=file_id, supportsAllDrives=True, fields=DRIVE_WORKSPACE_FILE_GET_FIELDS)
            if not now.get("trashed") and (now.get("driveId") == drive_id or (
                # Back in the drive it is stored in, in another folder.
                stored_in and now.get("driveId") == stored_in and now.get("parents") and folder not in now["parents"]
            )):
                return {**now, READ_BY_ID: True, LISTED_IN_FOLDER: metadata.get(LISTED_IN_FOLDER, False)}
            if (stored_in and now.get("driveId") == stored_in) or (not moved and now.get("driveId") == drive_id):
                return None
        except Exception as e:
            failure = e
        place = await self._place_shown_in_stored_drive(stored)
        if isinstance(place, list) and folder in place:
            if failure and not (isinstance(failure, HttpError) and (
                failure.resp.status == HttpStatusCode.NOT_FOUND.value or is_permission_denied_403(failure)
            )):
                raise failure
            if failure and is_permission_denied_403(failure):
                self._read_item_again(file_id)  # a list named it to them, so the refusal may not last
            return None
        self._read_item_again(file_id)
        on = {**{k: v for k, v in metadata.items() if k != "parents"}, READ_BY_ID: True, NOT_SHOWN: True}
        if isinstance(place, list):
            return {**on, "driveId": stored_in, "parents": place}
        was_in = stored_in if moved and place is _NoFolder.REFUSED and stored_in not in self._my_drive_root_ids else None
        if was_in or drive_id in self._listed_shared_drive_ids:
            await self._owe_place(file_id, drive_id or "", [], was_in=was_in)
        return on

    async def _place_shown_in_stored_drive(self, stored: Record) -> list[str] | _NoFolder:
        """The folders somebody of the drive an item is stored in is shown it in, there and now: those who are shown the
        shared drive's folders. In a My Drive its owner says whether it is there; no folder of one gives anybody
        anything, so the stored one stands. ``REFUSED``: who could say cannot be asked now."""
        file_id, stored_in = stored.external_record_id, stored.external_record_group_id
        if not stored_in:
            return _NoFolder.NOBODY
        try:
            if stored_in not in self._listed_shared_drive_ids:
                roles = (await self.data_entities_processor.get_roles_on_record(stored.id))[0]
                owners = {email.lower() for email, role in roles.items() if role == PermissionType.OWNER.value}
                for user in self.synced_users:
                    if not user.is_active or (user.email or "").lower() not in owners:
                        continue
                    try:
                        source = self._holder_sources.get(user.email) or await self._build_user_drive_data_source(user)
                        self._holder_sources[user.email] = source
                        seen = await source.files_get(
                            fileId=file_id, supportsAllDrives=True, fields="driveId,owners(emailAddress)")
                    except Exception as e:
                        self.logger.debug(f"Its owner was not shown item {file_id}: {_failure_summary(e)}")
                        continue
                    if not seen.get("driveId") and user.email.lower() in {
                        (o.get("emailAddress") or "").lower() for o in seen.get("owners") or []
                    }:
                        return [stored.parent_external_record_id or stored_in]
            return await self._ask_for_parents(file_id, stored_in, await self._who_is_shown_folders(stored_in))
        except Exception as e:
            self.logger.debug(f"Not known whether item {file_id} is still in its drive: {_failure_summary(e)}")
            return _NoFolder.REFUSED

    def _read_item_again(self, file_id: str) -> None:
        """This run goes on with the item, and a later one reads it again by id as the present reader."""
        self._sync_ledger.fail_item(file_id)
        if (failed := _failed_items.get()) is not None:
            failed.add(file_id)

    async def _moved_between_drives(self, metadata: dict, existing_record: Record | None) -> bool:
        """Moved into its shared drive from another drive, or out of a listed shared drive into a My Drive. A record a grantee
        stored is filed under no group: when the reader is not shown its folder, one stored under a folder that is not
        stored in this drive counts as moved."""
        drive_id = metadata.get("driveId")
        if existing_record is None:
            return False
        if not drive_id:
            return existing_record.external_record_group_id in self._listed_shared_drive_ids
        if existing_record.external_record_group_id is not None:
            return existing_record.external_record_group_id != drive_id
        if metadata.get("parents") or not existing_record.parent_external_record_id:
            return False
        folder = await self.data_entities_processor.get_record_by_external_id(
            connector_id=self.connector_id, external_record_id=existing_record.parent_external_record_id
        )
        return folder is None or folder.external_record_group_id != drive_id

    async def _folder_is_unknown(self, metadata: dict, existing_record: Record | None, user_email: str | None) -> bool:
        """Whether the place of an item in a shared drive, or of one that left it, is not known: the reader is not shown
        its folder (Drive leaves out ``parents``) and what is stored does not tell. One stored as inheriting without a folder sits at the drive's
        root, but a stand-in made for a child was never placed there, and one that comes back from the trash may have been
        moved while nobody read it. A member of the drive is shown every folder but those behind a limited one, and the
        drive's members were asked (`_parents_as_drive_manager`). So what is stored can hold only below a limited folder,
        and only while one of that folder's own people is shown the item there. Where Google refuses all those members for
        good, a reader who is no member learns nothing from a hidden folder: the people of the folders it is stored in
        are asked, and it holds when Google refuses them too. It also holds in another organization's drive with nobody
        known to ask."""
        drive_id = metadata.get("driveId")
        if metadata.get("parents"):
            return False
        if metadata.get(NOT_SHOWN):
            return True
        if not drive_id:
            # A personal drive's item inherits nothing (`item_inherits_parent`), so a record that does was stored in a
            # shared drive, and its folder there is not the item's any more. One from the trash may have been moved.
            return existing_record is not None and (
                in_connector_trash(existing_record)
                or await self.data_entities_processor.inheritance_when_unreadable(
                    CollectionNames.RECORDS.value, existing_record.id, raise_on_error=True, written_back=False
                )
            )
        if _has_no_place_yet(existing_record):
            return True
        if await self._moved_between_drives(metadata, existing_record):
            return True
        asked_in, _, answered, _ = self._manager_parents.get(metadata["id"]) or (None, None, False, None)
        answered, refused = asked_in == drive_id and answered, asked_in == drive_id and not answered
        if answered and not await self._copies_no_source_access() and await self._limited_folder_above(existing_record) is None:
            return True  # whether this reader is a member adds nothing, and may not be known (a group not listed)
        if not await self._copies_no_source_access() and (
            (tells := await self._reads_as_drive_member(drive_id, user_email) or answered) or refused
        ):
            limited = await self._limited_folder_above(existing_record)
            if limited is None and tells:
                return True
            if answered or refused or drive_id in self._listed_shared_drive_ids:
                # They would keep their access through the stored place. A group that cannot be listed names nobody to
                # ask, in this run or a later one: the place below a limited folder is not known then, and the first of
                # its people who is shown the folder files the item back.
                people = await (self._people_of_folder(limited) if limited else self._people_of_folders_above(existing_record))
                shown = await self._ask_for_parents(metadata["id"], drive_id, people)
                if not isinstance(shown, _NoFolder):
                    return existing_record.parent_external_record_id not in shown
                if answered or shown is _NoFolder.NOT_SHOWN or (limited and shown is _NoFolder.NOBODY):
                    return True
        return not existing_record.parent_external_record_id and not (
            await self.data_entities_processor.inheritance_when_unreadable(
                CollectionNames.RECORDS.value, existing_record.id, written_back=False
            )
        )

    async def _check_stored_root_items_once(self) -> None:
        """Once per shared drive of this Workspace: a stored item without a folder counts as sitting at the drive's root
        and may inherit from the drive. Each one that a synced Manager's full listing of the root does not have stops
        inheriting, all of them first, and is then read as that Manager and stored where they see it.

        Nothing is decided from a listing that failed or came back short. A drive is marked done only when every such
        item was read; one stopped partway goes on after the last item read, and one with an item whose read failed is
        compared again from the start next run. A drive without a synced Manager is not compared and stays unmarked."""
        if await self._copies_no_source_access() or not self._shared_drives_listed:
            return
        stored = await self.drive_delta_sync_point.read_sync_point(ROOT_ITEMS_CHECK_SYNC_POINT_KEY) or {}
        done, after = set(json.loads(stored.get("drives") or "[]")), json.loads(stored.get("after") or "{}")
        budget = ROOT_ITEMS_MAX_CHECKS
        for drive_id in sorted((self._synced_drive_ids & self._listed_shared_drive_ids) - done):
            if budget <= 0:
                return
            try:
                managers = (await self._drive_members_by_role(drive_id))[0]
                if not managers:
                    continue
                misplaced, manager, source = await self._stored_root_items_not_at_the_root(drive_id, managers)
                for record in misplaced:
                    await self.data_entities_processor.stop_inheriting_permissions(record.id, self.connector_id)
                if misplaced:  # an earlier run may have stopped between such a write and its drop of the cached lists
                    await self.data_entities_processor._access_changed([self.connector_id])
                left = [r for r in misplaced if r.id > after.get(drive_id, "")]
                batch = left[:budget]
                budget -= len(batch)
                placed = [await self._place_as_manager(r, drive_id, manager, source) for r in batch]
            except Exception as e:
                self.logger.warning(
                    f"The root items of shared drive {drive_id} could not be compared ({type(e).__name__}: {e}); "
                    "they are compared next run"
                )
                continue
            after.pop(drive_id, None)
            if all(placed):
                if len(batch) < len(left):
                    after[drive_id] = batch[-1].id
                else:
                    done.add(drive_id)
            await self.drive_delta_sync_point.update_sync_point(
                ROOT_ITEMS_CHECK_SYNC_POINT_KEY,
                {"drives": json.dumps(sorted(done)), "after": json.dumps(after, sort_keys=True)},
            )

    async def _stored_root_items_not_at_the_root(
        self, drive_id: str, managers: list[str]
    ) -> tuple[list[Record], str, GoogleDriveDataSource]:
        """The drive's stored records without a folder, stand-ins included, that its root does not have, by id, and the
        Manager who listed it with their source: the first of them whose listing is whole. With none it raises."""
        asked = managers[:MAX_IMPERSONATION_CANDIDATES]
        for manager in asked:
            try:
                source, at_root = await self._root_as_manager(drive_id, manager)
                break
            except Exception as e:
                if manager == asked[-1]:
                    raise
                self.logger.warning(f"A Manager of drive {drive_id} could not list its root ({_failure_summary(e)}); the next is asked")
        group = await self.data_entities_processor.get_record_group_by_external_id(self.connector_id, drive_id)
        misplaced: list[Record] = []
        page_after, page_size = None, drive_full_sync_reconciler.RECONCILE_PAGE_SIZE
        while group is not None and group.id:
            records = await self.data_entities_processor.get_records_by_status(
                self.connector_id, None, limit=page_size, record_group_id=group.id, after_key=page_after
            )
            misplaced += [
                r for r in records if not r.parent_external_record_id and r.external_record_id not in at_root
            ]
            if len(records) < page_size:
                break
            page_after = records[-1].id
        return sorted(misplaced, key=lambda r: r.id), manager, source

    async def _root_as_manager(self, drive_id: str, manager: str) -> tuple[GoogleDriveDataSource, set[str]]:
        """The Manager's source and the ids at the drive's root as they list it. A failed or short listing raises."""
        source = self._manager_sources.get(manager)
        if source is None:
            user = next(u for u in self.synced_users if u.email and u.email.lower() == manager and u.is_active)
            source = self._manager_sources[manager] = await self._build_user_drive_data_source(user)

        async def root_page(**params: object) -> dict:
            page = await source.files_list(**params)
            if not isinstance(page, dict) or not isinstance(page.get("files"), list):
                raise TypeError("a page of the root was not a list of files")  # not an empty root
            return page

        walk, at_root = DrivePageWalk(), {drive_id}
        async for page in iter_drive_pages(
            root_page,
            {"q": f"'{drive_id}' in parents", "corpora": "drive", "driveId": drive_id, "supportsAllDrives": True,
             "includeItemsFromAllDrives": True, "pageSize": 1000, "fields": "nextPageToken, incompleteSearch, files(id)"},
            "files", self.logger, walk,
        ):
            at_root.update(f["id"] for f in page)
        if walk.incomplete:
            raise RuntimeError("the root was not listed in full")
        return source, at_root

    async def _place_as_manager(
        self, record: Record, drive_id: str, manager: str, source: GoogleDriveDataSource, *, unshown: bool = True
    ) -> bool:
        """Read one item as the Manager and store it where they see it; whether that needs no other try. One the
        Manager cannot open, or that left the drive, stays as it is, inheriting nothing, and the
        answer is ``unshown``. One that is outside the selected folders now goes, as its feed would have removed it had
        its folder been known; a folder above them stays."""
        try:
            metadata = await source.files_get(
                fileId=record.external_record_id, supportsAllDrives=True, fields=DRIVE_WORKSPACE_FILE_GET_FIELDS
            )
            if metadata.get("trashed"):
                return True
            if metadata.get("driveId") != drive_id or not metadata.get("parents"):
                return unshown
            selected = not self._folder_seed_ids or pass_folder_filter(metadata, self._tracked_folder_ids) or (
                await self._is_below_a_selected_folder(metadata["parents"][0], drive_id, source))
            if not selected:
                if selected is None:
                    return False
                if in_connector_trash(record):
                    return True
                if not await self._is_above_a_selected_folder(record):
                    await self._delete_outside_selection(record)
                    return True
            update = await self._process_drive_item(
                metadata, "", manager, drive_id, is_shared_drive=True, drive_data_source=source,
                bypass_folder_filter=True, raise_on_failure=True,
            )
            if update is not None and update.is_new:  # it comes back from our trash
                await self._store_new_records([(update.record, update.new_permissions)])
            elif update is not None:
                await self._handle_record_updates(update)
            else:  # nothing was written: settled only for one the date or file type filter leaves out
                return not (self._pass_date_filters(metadata) and self._pass_extension_filter(metadata))
        except HttpError as e:
            if e.resp.status == HttpStatusCode.NOT_FOUND.value or is_permission_denied_403(e):
                return unshown
            self.logger.warning(f"Item {record.external_record_id} could not be placed ({_failure_summary(e)}); next run")
            return False
        except Exception as e:
            self.logger.warning(f"Item {record.external_record_id} could not be placed ({_failure_summary(e)}); next run")
            return False
        return True

    async def _settle_unfiled_outside_selection(
        self, metadata: dict, reader: str, source: GoogleDriveDataSource
    ) -> None:
        """An item somebody's removal took out of its stored folder (`_forget_place_the_reporter_contradicts`), now shown
        outside the selected folders. No folder is stored to tell that it left them, so its removal here is settled as
        for an item still to be filed: at once when this reader is asked for folders, else at the end of a run."""
        if await self._copies_no_source_access():
            return
        drive_id = metadata.get("driveId")
        record = await self.data_entities_processor.get_record_by_external_id(
            connector_id=self.connector_id, external_record_id=metadata["id"], raise_on_error=True
        )
        if (
            record is None or in_connector_trash(record) or record.parent_external_record_id
            or record.external_record_group_id != drive_id
            or await self.data_entities_processor.inheritance_when_unreadable(
                CollectionNames.RECORDS.value, record.id, raise_on_error=True, written_back=False
            )  # filed at the drive's root
        ):
            return
        if not (
            reader in await self._who_is_shown_folders(drive_id)
            and await self._place_as_manager(record, drive_id, reader, source)
        ):
            await self._owe_place(record.external_record_id, drive_id, [])

    async def _is_below_a_selected_folder(
        self, folder_id: str, drive_id: str, source: GoogleDriveDataSource
    ) -> bool | None:
        """Whether this folder is a selected one or lies below one, read up to the drive's root: one that nobody listed in
        this run is not among the tracked ones. None when that is not known: a folder that cannot be read, or a selected one
        that nobody listed in this run, which may be a shortcut to a folder passed on the way."""
        for _ in range(SHARED_DRIVE_MAX_DEPTH + 1):
            if folder_id in self._tracked_folder_ids:
                return True
            if folder_id == drive_id:
                return None if self._pending_folder_expansions() else False
            if folder_id not in self._folders_above_read:
                try:
                    folder = await source.files_get(fileId=folder_id, supportsAllDrives=True, fields="driveId,parents")
                except Exception as e:
                    self.logger.warning(f"Where a folder lies could not be read ({_failure_summary(e)}); next run")
                    return None
                if folder.get("driveId") != drive_id or not folder.get("parents"):
                    return None
                self._folders_above_read[folder_id] = folder["parents"][0]
            folder_id = self._folders_above_read[folder_id]
        return None

    async def _reaches_through_drive(
        self, metadata: dict, existing_record: Record | None, user_email: str, *, told_its_folder: bool
    ) -> bool:
        """Whether the reader reaches the item from its drive, through the folders above. Their own read tells: a member
        is told every folder but those behind a limited one, so one who is not told it has a share of their own, unless
        it is stored below a limited folder. What another reader was shown says where the item is, not how this one
        reaches it."""
        if told_its_folder:
            return await self._is_drive_member(metadata["driveId"], user_email)
        if _has_no_place_yet(existing_record) or await self._moved_between_drives(
            {**metadata, "parents": None}, existing_record
        ):
            return False
        return (
            await self._is_drive_member(metadata["driveId"], user_email)
            and await self._limited_folder_above(existing_record) is not None
        )

    async def _reads_as_drive_member(self, drive_id: str, user_email: str | None) -> bool:
        """Whether the reader is a member of the item's drive: by its member list, or, for another organization's drive,
        because their own drive listing has it this run."""
        if not user_email:
            return False
        if drive_id in self._listed_shared_drive_ids or await self._admin_sees_drive(drive_id) is True:
            return await self._is_drive_member(drive_id, user_email)
        return (drive_id, user_email.lower()) in self._foreign_drives_reached

    async def _limited_folder_above(self, record: Record) -> Record | None:
        return await self._limited_from(record.parent_external_record_id)

    async def _limited_from(self, folder_id: str | None) -> Record | None:
        """The nearest folder, from this one up, that does not inherit as stored. A stand-in's place is not known."""
        seen: set[str] = set()
        while folder_id and folder_id not in seen:
            seen.add(folder_id)
            folder = await self.data_entities_processor.get_record_by_external_id(
                connector_id=self.connector_id, external_record_id=folder_id
            )
            if folder is None or folder.is_placeholder is True:
                return None
            if not await self.data_entities_processor.inheritance_when_unreadable(
                CollectionNames.RECORDS.value, folder.id, written_back=False
            ):
                return folder
            folder_id = folder.parent_external_record_id
        return None

    async def _people_of_folder(self, folder: Record) -> list[str]:
        """A few of the active Workspace users a folder's own stored grants name, directly or through a group."""
        people, groups = await self.data_entities_processor.get_roles_on_record(folder.id)
        named = [email.lower() for email in people]
        for group in groups:
            if not _is_audience_group(group):
                named.extend(sorted(await self._group_member_emails(group) or ()))
        active = {u.email.lower() for u in self.synced_users if u.email and u.is_active}
        return [email for email in dict.fromkeys(named) if email in active][:MEMBERS_ASKED_FOR_A_FOLDER]

    async def _people_of_folders_above(self, record: Record) -> list[str]:
        """A few of the people the grants of the folders above the record name, as stored, those of the nearest first."""
        people: list[str] = []
        folder_id, seen = record.parent_external_record_id, set()
        while folder_id and folder_id not in seen and len(people) < MEMBERS_ASKED_FOR_A_FOLDER:
            seen.add(folder_id)
            folder = await self.data_entities_processor.get_record_by_external_id(
                connector_id=self.connector_id, external_record_id=folder_id
            )
            if folder is None or folder.is_placeholder is True:
                break
            people.extend(email for email in await self._people_of_folder(folder) if email not in people)
            folder_id = folder.parent_external_record_id
        return people[:MEMBERS_ASKED_FOR_A_FOLDER]

    async def _read_item_access(
        self,
        file_id: str,
        metadata: dict,
        file_record: FileRecord,
        existing_record: Record | None,
        user_email: str,
        drive_data_source: GoogleDriveDataSource | None,
        owner_emails: set[str],
        *,
        folder_unknown: bool = False,
        told_its_folder: bool = True,
    ) -> tuple[list[Permission], list[str], bool, bool, bool]:
        """An item's grants as Drive lists them, for ``_process_drive_item``: (the grants, the synced people given it
        on the item itself, whether the grants are the item's list, whether the record changed, whether its metadata
        did). Sets whether the record takes its parent's access. A failure raises: the item is not written without
        its grants, and the caller counts it as failed and holds the checkpoint.

        Without a licence key nothing is read: no grants, and the record's inherit flag is left alone; the processor
        keeps the stored grants and edges whatever it is handed (``skips_permission_writes``)."""
        new_permissions = []
        individually_shared_emails: list[str] = []
        permissions_changed = is_updated = metadata_changed = False
        if await self._copies_no_source_access():
            return new_permissions, individually_shared_emails, True, existing_record is not None, False
        try:
            # Fetch permissions for this file using the provided drive_data_source
            # If drive_data_source is provided, use it; otherwise fall back to service account
            limited_access = bool(metadata.get("inheritedPermissionsDisabled"))
            item_drive_id = metadata.get("driveId")
            if item_drive_id:
                # Before the first question whose drive it is, or a re-index on a fresh instance takes a folder of ours
                # for another organization's, and what is below it is never checked.
                await self._load_listed_shared_drives()
            if (
                limited_access and item_drive_id and existing_record is not None
                # Another organization's drive is not the admin's to list, as in the reader's read below.
                and item_drive_id in self._listed_shared_drive_ids
                and metadata.get("mimeType") == MimeTypes.GOOGLE_DRIVE_FOLDER.value
                and file_id not in self._limited_subtrees.get(item_drive_id, ())
                and (
                    item_drive_id in self._upgrade_drives
                    or await self.data_entities_processor.inheritance_when_unreadable(
                        CollectionNames.RECORDS.value, existing_record.id
                    )
                )
            ):
                # It turned limited (it still inherits as stored): the changes feed reports it alone, so what
                # its descendants hold for members it now cuts out is checked once the run has written it.
                # Noted once it is listed: a re-index whose write is refused must not keep a sync from listing it.
                await self._queue_limited_subtree(item_drive_id, file_id)
                self._limited_subtrees.setdefault(item_drive_id, set()).add(file_id)
            elif (
                # Another organization's folder that turned limited: no Manager of it lists the members it now
                # cuts out, so each member's own grant below it is checked with Google once the run is written.
                # Its stored inheritance cannot tell (a folder only Viewers wrote has none), so the folders known
                # to be limited are stored: one newly limited is queued, before its inheritance changes, so a run
                # that stops first leaves the check to the next one; a failed save fails the item.
                item_drive_id and existing_record is not None
                and item_drive_id not in self._listed_shared_drive_ids
                and metadata.get("mimeType") == MimeTypes.GOOGLE_DRIVE_FOLDER.value
                and await self._note_foreign_folder_limited(item_drive_id, str(file_id), limited=limited_access)
            ):
                self._foreign_limited_folders.add((item_drive_id, str(file_id)))
            moved_between_drives = await self._moved_between_drives(metadata, existing_record)
            read_as = {
                "inherited_permissions_disabled": limited_access,
                "inherits_from_drive": not item_drive_id or file_record.external_record_group_id == item_drive_id,
                "item_drive_id": item_drive_id,
                # Taken off the drive's group below, so the grants stored keep its Managers, who reach it through the
                # drive.
                "keep_managers": folder_unknown,
            }
            try:
                new_permissions, is_fallback_permissions, individually_shared_emails = await self._fetch_permissions(
                    file_id,
                    is_drive=False,
                    user_email=user_email,
                    drive_data_source=drive_data_source,
                    can_list_children=bool((metadata.get("capabilities") or {}).get("canListChildren")),
                    can_share=bool((metadata.get("capabilities") or {}).get("canShare")),
                    item_is_stored=existing_record is not None,
                    **read_as,
                )
                list_read = True
            except Exception as e:
                if metadata.get(NOT_SHOWN) and not isinstance(e, ReindexSuperseded):
                    # What it holds from the place it left goes all the same; it is read again.
                    new_permissions, is_fallback_permissions, individually_shared_emails, list_read = [], True, [], False
                elif not isinstance(e, _EmptyPermissionList) or item_drive_id:
                    raise
                else:
                    read = await self._permissions_as_owner(file_id, metadata, user_email, limited_access=limited_access)
                    list_read = read is not None
                    if read is None:
                        read = await self._proven_grants_after_held_runs(file_id, metadata, user_email)
                    if read is None:
                        raise
                    new_permissions, is_fallback_permissions, individually_shared_emails = read
            if (
                list_read and is_fallback_permissions and existing_record is not None and not item_drive_id
                and (metadata.get("capabilities") or {}).get("canShare") and not self._sharing_known(file_id)
            ):
                # Refused, though Drive says that this reader may share it: its owner can always read the list.
                try:
                    read = await self._permissions_as_owner(file_id, metadata, user_email, limited_access=limited_access)
                except ReindexSuperseded:
                    raise
                except Exception as e:
                    read = None  # its holders are asked below
                    self.logger.debug(f"The owner of item {file_id} could not read its sharing: {_failure_summary(e)}")
                if read is not None:
                    new_permissions, is_fallback_permissions, individually_shared_emails = read
            if list_read and not is_fallback_permissions:  # a new item may have been counted too
                await self._forget_empty_list_runs(file_id)
            member_reads_through_drive = keeps_own_grant = False
            # A drive this Workspace does not hold is not the admin's to list: its reader's own result stands.
            in_scope = bool(item_drive_id) and item_drive_id in self._listed_shared_drive_ids
            reader_lists = bool((metadata.get("capabilities") or {}).get("canShare")) or (
                in_scope and (user_email or "").lower() in await self._drive_sharing_readers(item_drive_id)
            )
            if in_scope and (is_fallback_permissions or not reader_lists):
                # Commenters and Viewers "can't access detailed file permissions", so whatever list they get is
                # not the item's (https://developers.google.com/workspace/drive/api/guides/ref-roles); a member
                # who can read sharing reads it instead.
                try:
                    managed = await self._permissions_as_drive_manager(file_id, item_drive_id, user_email, read_as)
                except Exception as e:
                    if not metadata.get(NOT_SHOWN) or isinstance(e, ReindexSuperseded):
                        raise
                    managed = None
                if managed is not None:
                    new_permissions, is_fallback_permissions, individually_shared_emails = managed
                elif not is_fallback_permissions:
                    # Nobody can read it: only the reader's own access is known.
                    restrict = (await self._restriction_filter(item_drive_id, is_drive=False))[0]
                    own = [Permission(email=user_email, external_id=self._listed_id(user_email), type=PermissionType.READ,
                                      entity_type=EntityType.USER)]
                    new_permissions = await restrict(own) if user_email else []
                    is_fallback_permissions, individually_shared_emails = True, []
                if managed is None and not folder_unknown and read_as["inherits_from_drive"] and user_email and (
                    await self._reaches_through_drive(
                        metadata, existing_record, user_email, told_its_folder=told_its_folder
                    )
                ):
                    # No Manager can list it: a member reaches it from the drive through the folders above, as in
                    # Drive, so a limited folder cuts them out; a grant of their own would outlast that. One who
                    # edits it while the drive makes them less than a writer holds a share of their own (or a
                    # group's) that gives more than the drive: their stored grant stays.
                    # shortcut: a member cut out by a limited folder whose own grant on this item is no more than
                    # their drive role loses it here, and a folder turning limited takes every member's own grant
                    # below it whatever its role (`_clear_cut_out_grants_below`), since only a Manager can list
                    # them; an active Manager on the drive avoids both.
                    new_permissions, member_reads_through_drive = [], True
                    keeps_own_grant = bool((metadata.get("capabilities") or {}).get("canEdit")) and (
                        PERMISSION_HIERARCHY.get(await self._drive_role_of(item_drive_id, user_email) or "", 0)
                        < PERMISSION_HIERARCHY[PermissionType.WRITE.value]
                    )

            if is_fallback_permissions:
                permissions_changed = False

                async def holders_to_ask() -> tuple[bool, bool]:
                    """Whether the stored file comes from another place, and whether its holders are to be asked."""
                    stored_in_no_drive = existing_record.external_record_group_id is None
                    # The grants stored are those of the drive it was in: only what Drive confirms now stays, whatever
                    # was asked earlier in this run, while it was still there.
                    changes_drive = (moved_between_drives and not stored_in_no_drive) or (
                        # A grantee stored it, in no drive: it joins this one now, or its folder is not known here.
                        stored_in_no_drive and self._notes.asked_in.get(file_id, "") != item_drive_id
                        and (moved_between_drives or (item_drive_id and file_record.external_record_group_id == item_drive_id))
                    )
                    return changes_drive, changes_drive or (existing_record.id not in self._holders_checked and (
                        folder_unknown if item_drive_id else not owner_emails & await self._synced_user_emails()))

                asks_holders = existing_record is not None and (await holders_to_ask())[1]
                # Somebody who may read its sharing (the reader, or a member of its drive asked instead) was refused it:
                # what is stored may be out of date, and nothing reports the item again. Its holders are asked at the end
                # of the run.
                refused = (
                    existing_record is not None and not asks_holders and existing_record.id not in self._holders_checked
                    and (reader_lists or (in_scope and bool(await self._drive_sharing_readers(item_drive_id))))
                    and not self._sharing_known(file_id)
                )
                # Noted before the first write, which may be refused.
                if asks_holders or refused:
                    self._notes.holders_asked[file_id] = self._list_stored_by_sync(file_id)
                if refused:
                    await self._note_refused_sharing(file_id)
                if limited_access:
                    # Its own metadata says it inherits nothing, whatever the list held. Its stored grants stay:
                    # on a shared drive item they are its own (what it inherits is not stored on it), and a writer
                    # may have just written them.
                    file_record.inherit_permissions = False
                    if existing_record is not None:
                        await self.data_entities_processor.stop_inheriting_permissions(
                            existing_record.id, self.connector_id
                        )
                elif member_reads_through_drive:
                    file_record.inherit_permissions = True
                elif moved_between_drives or folder_unknown:
                    # What it inherited where it was stored says nothing of where it is now.
                    file_record.inherit_permissions = False
                elif in_scope and not told_its_folder and metadata.get("parents") and _has_no_place_yet(existing_record):
                    # Another reader was shown its folder in this run. Nothing stored says what it inherits, and its
                    # own metadata does not limit it, so it inherits from that folder.
                    file_record.inherit_permissions = True
                else:
                    file_record.inherit_permissions = await self.data_entities_processor.inheritance_when_unreadable(
                        CollectionNames.RECORDS.value, existing_record.id if existing_record else None
                    )
                if existing_record is not None:
                    reader_opens = not metadata.get(NOT_SHOWN)
                    if new_permissions:
                        # The reader's own grant is a read grant whatever their role: it never lowers a role they
                        # hold, such as one a group's split gave them (`_drop_grants_the_drive_keeps_out`).
                        held = (await self.data_entities_processor.get_roles_on_record(existing_record.id))[0]
                        if (
                            self._run_started_at
                            and not metadata.get(READ_BY_ID)
                            and (user_email or "").lower() not in held
                            and (existing_record.created_at or 0) < self._run_started_at
                        ):
                            # Stored by an earlier run without them: a list made before their share was taken back
                            # still names it, and nothing later says so again.
                            source = drive_data_source or self.drive_data_source
                            try:
                                reader_opens = await read_returned(source, metadata, "id, trashed, driveId") is not None
                            except Exception as e:
                                # The others are asked all the same.
                                self.logger.debug(f"Not known whether item {file_id} is still shared: {_failure_summary(e)}")
                                reader_opens = False
                                self._read_item_again(file_id)
                        if reader_opens and (raising := [
                            p for p in new_permissions
                            if _role_rank(p) > _role_rank(None, held.get((p.email or "").lower()))
                        ]):
                            await self.data_entities_processor.add_permission_to_record(existing_record, raising)
                    elif user_email and member_reads_through_drive and not keeps_own_grant:
                        # They reach it from the drive (a grant of their own, from an earlier sync, would outlast a
                        # limited folder): their own stored grant goes, everyone else's stays.
                        await self.data_entities_processor.delete_permission_from_record(
                            existing_record.id, user_email, self.connector_id
                        )
                    await self._drop_grants_the_drive_keeps_out(existing_record, item_drive_id)
                    # Decided only now: another reader's task may have read the list, or asked, since the note above.
                    changes_drive, asks_holders = await holders_to_ask()
                    if asks_holders:
                        self._notes.holders_asked.setdefault(file_id, self._list_stored_by_sync(file_id))
                    if self._notes.asked_in.get(file_id, item_drive_id) != item_drive_id:
                        self._notes.sharing_read.discard(file_id)  # a list read in this run was of the place it left
                    if self._notes.sharing_not_stored.get(file_id, item_drive_id) != item_drive_id:
                        del self._notes.sharing_not_stored[file_id]  # the same of one still to be stored
                    if asks_holders:
                        # Nobody synced can read this item's sharing again (its owner is suspended or not synced, or
                        # nobody asked is shown the folder of a shared drive's item), so the grants stored from an
                        # earlier read are never replaced: each is checked instead.
                        # A check that fails is listed and asked again on later runs; the item is still written,
                        # so one undecided answer does not hold the reader's feed.
                        try:
                            # Someone read its list in this run, stored or not: who can't be asked may be on it.
                            list_read = self._sharing_known(file_id)
                            if changes_drive or (not item_drive_id and not list_read and await self._settles_stored_grants()):
                                known = user_email if reader_opens else None
                                if changes_drive:
                                    await self._settle_moved_item(existing_record, reader=known, met_by=known)
                                else:
                                    await self._settle_stored_grants(existing_record, reader=known)
                                self.data_entities_processor.note_records_grants_read(
                                    self.connector_id, [existing_record.id])
                            else:
                                await self._drop_grants_of_people_who_cannot_open(
                                    existing_record, self._holder_sources, skip_email=user_email if reader_opens else None
                                )
                        except ReindexSuperseded:
                            raise  # not a check that failed: `_owe_check_of_refused_write` says what the next run asks
                        except Exception as e:
                            self.logger.warning(
                                f"Could not check who can still open {existing_record.record_name} "
                                f"({_failure_summary(e)}); it is checked again on later runs"
                            )
                            await self._park_holder_recheck(
                                file_id, user_email if reader_opens else None, changed_drive=changes_drive
                            )
                        self._holders_checked.add(existing_record.id)
                        self._notes.asked_in[file_id] = item_drive_id
                    # Written as a metadata update, never as a new record: in a full sync the first write of
                    # a new record replaces its stored grants with the list given, and this user's single
                    # grant is not the file's list. A reader reaching the file first removed everyone else.
                    is_updated = True
                    metadata_changed = True
            else:
                permissions_changed = True
                self._notes.sharing_not_stored[file_id] = item_drive_id
                file_record.inherit_permissions = item_inherits_parent(
                    saw_permission_details=bool(getattr(new_permissions, "saw_permission_details", False)),
                    inherited_permissions_disabled=limited_access,
                    is_fallback=False,
                )
                if file_record.inherit_permissions and folder_unknown:
                    # Hung off the drive's group it could skip a limited folder above. They open it through a grant
                    # on the item itself, stored here with the drive's Managers (keep_managers), until a member who
                    # is shown its folder reads it.
                    if item_drive_id and not in_scope and await self._admin_sees_drive(item_drive_id) is None:
                        # Whose drive it is decides which grants it keeps.
                        from app.connectors.sources.google.drive.team.connector import (
                            _ItemReadFailed,
                        )

                        raise _ItemReadFailed(f"the standing of shared drive {item_drive_id} is not known")
                    file_record.inherit_permissions = False
                if existing_record is not None and (
                    moved_between_drives
                    or existing_record.external_record_group_id != file_record.external_record_group_id
                    or await self._checks_owed_after_move({file_id})  # some ways of storing the list only add to it
                ):
                    # Before its new place is stored: a run that stops between the two then finds it moved again, and
                    # never the grants of the place it left on an item that looks settled in the new one.
                    await self.data_entities_processor.replace_record_grants(existing_record, new_permissions)
                if existing_record:
                    is_updated = True

        except Exception as e:
            # Not written without its grants: the caller counts the item as failed and holds the checkpoint.
            self.logger.warning(
                f"Failed to fetch permissions for file {file_id} ({metadata.get('name', 'unknown')}): {error_text(e)}"
            )
            raise
        return new_permissions, individually_shared_emails, permissions_changed, is_updated, metadata_changed
