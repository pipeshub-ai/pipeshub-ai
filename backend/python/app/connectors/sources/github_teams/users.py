"""
User synchronisation for the GitHub Teams connector.

Principals are the union of org members and *outside collaborators* — GitHub
excludes the latter from ``/orgs/{org}/members``, yet they hold real repo
permissions, so enumerating only members leaves them permanently unresolvable.

Each principal is resolved to an email by three phases, cheapest first:

A. Cached AppUsers    — DB lookup by GitHub numeric id from a prior sync (free).
B. Verified domains   — GraphQL ``organizationVerifiedDomainEmails``, batched
   with one aliased ``user(login:)`` field per member (~1 query per 100).
   Returns the *corporate* address even when the profile email is private —
   the only phase that beats the private-email ceiling. Needs an org-owner
   token and a verified domain on the org; anything less degrades silently.
C. Profile emails     — ``GET /users/{login}`` for the public profile email.

A principal whose email resolves to an active PipesHub user becomes an
``AppUser``; anyone else gets no node and no permission edge. There is no
placeholder: ``on_new_record_groups`` deletes and recreates a record group's
permission edges on every sync, so an identity that resolves later simply
gains its edge on that sync.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import TYPE_CHECKING, Any

from app.connectors.core.base.connector.source_user_listing import SourceUserListing
from app.connectors.core.registry.filters import FilterOperator, SyncFilterKey
from app.models.entities import AppUser
from app.utils.logging_fields import log_event

from .constants import (
    _GITHUB_PROFILE_REUSE_SECONDS,
    _GITHUB_USER_ENRICHMENT_CONCURRENCY,
    HTTP_SERVER_ERROR,
    HTTP_TOO_MANY_REQUESTS,
    NOREPLY_EMAIL_SUFFIX,
    VERIFIED_DOMAIN_EMAIL_BATCH,
)
from .filters import failed_call
from .unlinked_people import UnlinkedPeople

if TYPE_CHECKING:
    from app.connectors.sources.github_teams.connector import GitHubTeamsConnector


def _is_noreply_email(email: str | None) -> bool:
    """True for GitHub's private-email placeholder (``{id}+{login}@users.noreply.github.com``).

    Confirms identity but is not usable as a real email for permission matching.
    """
    return bool(email) and NOREPLY_EMAIL_SUFFIX in email.lower()


# GitHub login charset (also valid for org logins). Logins are interpolated
# into GraphQL string literals, so anything outside this set is skipped rather
# than escaped.
_GITHUB_LOGIN_RE = re.compile(r"[A-Za-z0-9-]{1,39}")

# Public profiles fetched by GET /users/:login, kept for
# ``_GITHUB_PROFILE_REUSE_SECONDS``: (PipesHub org id, GitHub user id) ->
# (monotonic time fetched, profile). Process-wide, so every connector of the
# org shares it: they enumerate the same members, and a public profile reads
# the same whichever token fetched it. Only successful fetches are kept, so a
# failed or rate-limited lookup is retried on the next sync.
_recent_profiles: dict[tuple[str, int], tuple[float, object]] = {}
# One lookup at a time per profile, so connectors syncing together on a cold
# cache wait for one fetch instead of each making their own. All syncs of a
# process run on its one event loop.
_profile_fetch_locks: dict[tuple[str, int], asyncio.Lock] = {}


def _is_transient_failure(res: object) -> bool:
    """A failed call GitHub may answer next time: a rate limit, a 5xx, or no answer at all (a dropped
    connection, a timeout). A GraphQL error payload or a 4xx is GitHub's answer."""
    if getattr(res, "is_rate_limited", None) is True:
        return True
    status = getattr(res, "status_code", None)
    if status is not None:
        return status == HTTP_TOO_MANY_REQUESTS or status >= HTTP_SERVER_ERROR
    return getattr(res, "exception_type", None) is not None


def _recent_profile(org_id: str, user_id: int) -> object | None:
    entry = _recent_profiles.get((org_id, user_id))
    if entry is None or time.monotonic() - entry[0] >= _GITHUB_PROFILE_REUSE_SECONDS:
        return None
    return entry[1]


def _forget_expired_profiles() -> None:
    """Drop expired entries and idle locks, so members who left an org are not kept forever."""
    now = time.monotonic()
    for key in [k for k, (at, _) in _recent_profiles.items() if now - at >= _GITHUB_PROFILE_REUSE_SECONDS]:
        del _recent_profiles[key]
    for key in [k for k, lock in _profile_fetch_locks.items() if not lock.locked() and k not in _recent_profiles]:
        del _profile_fetch_locks[key]


class UsersSync:
    """Handles all GitHub org member synchronisation steps for ``GitHubTeamsConnector``."""

    def __init__(self, connector: "GitHubTeamsConnector") -> None:
        self.c = connector
        self.logger = connector.logger
        # Emails of principals that came from /orgs/{org}/members, i.e. enterprise
        # members. Internal repos are readable by exactly this set and explicitly
        # NOT by outside collaborators, so the repo pass needs the two kept apart.
        self._org_member_emails: set[str] = set()
        # Principals user sync enumerated this run, plus repo collaborators the
        # individual-repo resolution path already attempted — both guard against
        # paying a profile fetch per repo for the same unresolvable identity.
        self._principal_ids: set[int] = set()
        self._collab_resolution_attempted: set[int] = set()
        # GitHub user id -> the email this run bound it to, the one its grants carry.
        self._resolved_emails: dict[int, str] = {}
        # Every verified-domain email GitHub showed for a user this run.
        self._verified_emails: dict[int, list[str]] = {}
        # The members each organization listed this run.
        self._org_member_ids: dict[str, set[int]] = {}
        # The last sync_users' listing of every principal (org members and outside collaborators, by
        # every email GitHub shows for them), for the authenticator's link. Finished only once every
        # org's listings were read to their end and what they found was stored.
        self._listing = SourceUserListing(includes_inactive=True)
        # Who this run could not link, for the connector page, and the ids whose email it could not read.
        self.unlinked = UnlinkedPeople()
        self._unread_ids: set[int] = set()
        self._all_orgs_excluded = False

    @property
    def listing(self) -> SourceUserListing:
        return self._listing

    def org_member_emails(self) -> set[str]:
        """Resolved emails of org members (never outside collaborators).

        Empty when user sync has not run or resolved nobody, which makes the
        internal-repo grant fall back to explicit collaborators only.
        """
        return self._org_member_emails

    def resolved_email(self, user_id: int) -> str | None:
        """The email the last user sync bound this GitHub user to, if any."""
        return self._resolved_emails.get(user_id)

    # ------------------------------------------------------------------
    # Entry point
    # ------------------------------------------------------------------

    async def sync_users(self) -> None:
        """Discover every principal on the target orgs and bind those we can
        identify to ``AppUser`` rows. See the module docstring for the phases."""
        c = self.c
        self._listing = SourceUserListing(includes_inactive=True)
        self.unlinked, self._unread_ids = UnlinkedPeople(), set()
        self._all_orgs_excluded = False
        if not c.data_source:
            raise Exception("GitHub data source not initialized")
        # Here rather than at the profile lookups, which a sync that resolves
        # every member earlier never reaches.
        _forget_expired_profiles()

        orgs, orgs_ok = await self._resolve_target_orgs()
        if not orgs_ok:
            raise RuntimeError(
                "GitHub Teams user sync aborted: org discovery failed. Continuing "
                "would treat the empty result as 'no orgs' and drop every AppUser."
            )
        if not orgs:
            self.logger.warning("No GitHub organizations resolved; skipping user sync.")
            if not self._all_orgs_excluded:
                self.unlinked.unread("every organization")
            return
        self.logger.info("User sync: %s org(s)", len(orgs))

        dict_member, any_success = await self._discover_principals(orgs)
        # A list cut short by dead credentials is not the orgs' membership.
        c.run_state.raise_if_rejected()

        if not any_success:
            raise RuntimeError(
                "GitHub Teams user sync aborted: every configured org failed to "
                "enumerate members, so an empty result cannot be trusted."
            )
        if not dict_member:
            self.logger.warning("No GitHub org members found")
            return

        resolved_email: dict[int, str] = {}
        unresolved_ids: set[int] = set(dict_member)

        # ---- Phase A: cached AppUsers ----
        # First because it is the only free phase: the listings return partial
        # objects carrying no email, so every principal would otherwise cost a
        # GET /users/:login per sync to re-learn what this one query knows.
        newly = await self._resolve_cached_users(unresolved_ids)
        resolved_email.update(newly)
        unresolved_ids -= set(newly.keys())

        # ---- Phase B: org-verified-domain emails (GraphQL, batched) ----
        # Before the per-profile fan-out because it is cheaper (~1 query per
        # 100 members vs 1 call per member) and better: it returns the member's
        # corporate address — the one the PipesHub directory knows — where a
        # public profile email is often a personal one that matches nobody.
        # Members resolved from the cache are asked about too, for the listing: the cached
        # email is only one address of theirs, and stays the one they are bound to.
        phase_b = await self._resolve_via_verified_domains(dict_member, set(dict_member), orgs)
        resolved_email.update({uid: email for uid, email in phase_b.items() if uid in unresolved_ids})
        unresolved_ids -= set(phase_b.keys())

        # ---- Phase C: public profile emails ----
        # Read what the listing already carries before paying for a fetch. Org
        # listings return partial objects so this usually resolves nobody, but
        # it is free and any payload that does carry an email skips a round trip.
        phase_c: dict[int, str] = {}
        for uid in list(unresolved_ids):
            email = self._plain_email_attr(dict_member[uid])
            if email:
                phase_c[uid] = email
                resolved_email[uid] = email
                unresolved_ids.discard(uid)

        if unresolved_ids:
            enriched = await self._enrich_members_with_full_profile(dict_member, unresolved_ids)
            for uid, full_member in enriched.items():
                dict_member[uid] = full_member
                email = self._plain_email_attr(full_member)
                if email:
                    phase_c[uid] = email
                    resolved_email[uid] = email
                    unresolved_ids.discard(uid)

        # A later read may have found the sign-in dead; what it missed must not be saved as the members.
        c.run_state.raise_if_rejected()
        await self._persist_app_users(dict_member, resolved_email)
        self._resolved_emails = dict(resolved_email)
        self._judge_links(dict_member, resolved_email)
        # Only a verified-domain email identifies a principal. A public profile email is one the user chose
        # to show, and a cached one may have come from there: it shows who they are, but they may be the
        # authenticator under another address, so they are an unidentified row too.
        for uid, member in dict_member.items():
            verified = self._verified_emails.get(uid, [])
            for email in {resolved_email.get(uid), self._plain_email_attr(member), *verified} - {None}:
                self._listing.add_row(email, str(uid))
            if not verified:
                self._listing.add_row(None, str(uid))
        self._listing.finish()
        member_ids = getattr(self, "_member_ids", set())
        self._org_member_emails = {
            email for uid, email in resolved_email.items() if uid in member_ids
        }

        self.logger.info(
            "Total users synced: %s, Total users skipped: %s",
            len(resolved_email), len(unresolved_ids),
        )

    def _judge_links(self, people: dict[int, Any], resolved_email: dict[int, str]) -> None:
        for uid, person in people.items():
            login = str(getattr(person, "login", None) or uid)
            if uid not in resolved_email and uid in self._unread_ids:
                self.unlinked.unread(f"@{login}")  # not the name of an owner, which ``read`` takes off
            else:
                self.unlinked.judge(login, linked=uid in resolved_email)

    async def _discover_principals(self, orgs: list[str]) -> tuple[dict[int, Any], bool]:
        """Every GitHub account that can hold a permission on these orgs' repos.

        Outside collaborators are a separate endpoint: GitHub omits them from
        ``/orgs/{org}/members``, but they appear in each repo's collaborator
        listing and so receive permission edges. Enumerating them here — rather
        than while walking repos — keeps user sync ahead of repo sync.

        Which endpoint a principal came from is recorded in ``self._member_ids``:
        internal repos are readable by org members and explicitly not by outside
        collaborators, so the two cannot be conflated.

        Returns ``(principals_by_id, any_success)``. ``any_success`` is False
        only when *no* org yielded a member listing, which callers must not
        confuse with a genuinely empty org.
        """
        c = self.c
        principals: dict[int, Any] = {}
        self._member_ids: set[int] = set()
        self._org_member_ids = {}
        self._collab_resolution_attempted = set()
        any_success = False

        def collect(rows: Any, org: str, *, is_member: bool) -> int:
            kept = 0
            for row in rows or []:
                rid = getattr(row, "id", None)
                kind = getattr(row, "type", "User")
                # Bots hold no PipesHub identity; enumerating them costs a
                # profile fetch to learn nothing.
                if kind is not None and kind != "User":
                    continue
                if rid is None or kind is None:
                    self._listing.row_failed("a listed account has no id or no type")
                    self.unlinked.unread(f"@{getattr(row, 'login', None)}")
                    continue
                principals[rid] = row
                if is_member:
                    self._member_ids.add(rid)
                    self._org_member_ids.setdefault(org, set()).add(rid)
                kept += 1
            return kept

        for org in orgs:
            res = await c.runtime.ds_call(c.data_source.list_org_members, org)
            if not res.success:
                self.unlinked.unread(org)
                # A 404 is an answer, not an outage: the login is a user account,
                # not an organization (personal repos reach here through the
                # REPO_IDS filter). Counting it as success keeps a definitive
                # "no org members" from aborting the whole sync the way an
                # unreachable org must.
                if getattr(res, "status_code", None) == 404:
                    any_success = True
                    # Also what a token that cannot see the org gets, so it proves no member list.
                    self._listing.cut(f"{org} answered 404 to its member listing")
                    self.logger.info(
                        "%s is not an organization (404 on member listing); it has no org "
                        "members. Repos owned by it rely on visibility and explicit "
                        "collaborator grants.", org,
                    )
                    continue
                self.logger.warning("Failed to list members for org %s: %s", org, res.error)
                self._listing.cut(f"the members of {org} could not be listed")
                # GitHub also answers 403 for a rate limit, which no scope fixes.
                if getattr(res, "status_code", None) == 403 and getattr(res, "is_rate_limited", False) is not True:
                    c.run_state.note(
                        f"The members of {org} could not be listed, so people may not see its repositories. Give the "
                        "connected account the read:org scope and approve it (or its OAuth app) for that organization."
                    )
                continue
            any_success = True
            member_count = collect(res.data, org, is_member=True)

            outside_res = await c.runtime.ds_call(
                c.data_source.list_org_outside_collaborators, org
            )
            if not outside_res.success:
                self.logger.warning(
                    "Could not list outside collaborators for org %s: %s. Any that hold repo "
                    "access will be unresolvable this sync.", org, outside_res.error,
                )
                self._listing.cut(f"the outside collaborators of {org} could not be listed")
                self.unlinked.unread(org)
                continue
            self.logger.info(
                "Org %s: %s member(s), %s outside collaborator(s)",
                org, member_count, collect(outside_res.data, org, is_member=False),
            )

        self._principal_ids = set(principals)
        return principals, any_success

    async def resolve_collaborator_principals(
        self, collaborators: dict[int, Any], *, owner: str | None = None
    ) -> set[int]:
        """Bind an individual-owned repo's collaborators to ``AppUser`` rows.

        A repo owned by a *user account* has no org to enumerate —
        ``/orgs/{login}/members`` 404s — so its collaborators appear in no
        principal listing, and the grant step would find no identity to attach
        (private individual repos ended up visible to nobody). The repo's own
        collaborator rows are the only identity source; they are resolved here
        with the public-profile phase (verified domains are org-scoped, and
        Phase A's role is played by the grant step's own AppUser lookup).

        Additive to the org flow, which never calls this: org-repo
        collaborators are always enumerated up front. Ids user sync already
        saw, and ids already attempted this run, are skipped so an org member
        collaborating on an individual repo can't cost one profile fetch per
        repo per sync. Returns the ids that resolved. ``owner``: the user account
        the repo belongs to, whose people are read once these are.
        """
        if owner:
            self.unlinked.read(owner)
        fresh = {
            uid: row for uid, row in collaborators.items()
            if uid not in self._principal_ids
            and uid not in self._collab_resolution_attempted
            and getattr(row, "type", "User") == "User"
        }
        if not fresh:
            return set()
        self._collab_resolution_attempted.update(fresh)

        resolved: dict[int, str] = {}
        unresolved = set(fresh)
        for uid in list(unresolved):
            email = self._plain_email_attr(fresh[uid])
            if email:
                resolved[uid] = email
                unresolved.discard(uid)
        if unresolved:
            enriched = await self._enrich_members_with_full_profile(fresh, unresolved)
            for uid, full in enriched.items():
                fresh[uid] = full
                email = self._plain_email_attr(full)
                if email:
                    resolved[uid] = email
                    unresolved.discard(uid)

        if resolved:
            await self._persist_app_users(fresh, resolved)
        self._judge_links(fresh, resolved)
        if unresolved:
            self.logger.info(
                "%s collaborator(s) on an individual-owned repo expose no public "
                "email; they receive no access until their identity resolves.",
                len(unresolved),
            )
        return set(resolved)

    # ------------------------------------------------------------------
    # Org scope resolution
    # ------------------------------------------------------------------

    async def _resolve_target_orgs(self, *, raise_failed: bool = False) -> tuple[list[str], bool]:
        """Resolve which org logins to sync users for.

        ``ORG_IDS IN`` is authoritative. Without it, ``REPO_IDS IN`` narrows
        scope to the distinct owning orgs of the configured repos. With
        neither filter (or a ``NOT_IN`` variant), discover every org the
        token can see via ``list_user_orgs`` (requires ``read:org``).

        Returns ``(orgs, ok)``. ``ok`` is False when discovery itself failed,
        which callers must not confuse with "this token sees no orgs" — the
        latter is a legitimate empty result, the former is transient and would
        otherwise read as "every org disappeared". ``raise_failed`` raises that failure
        instead, for a picker that tells the user what GitHub answered.
        """
        c = self.c
        sf = c.sync_filters
        org_f = sf.get(SyncFilterKey.ORG_IDS) if sf else None
        repo_f = sf.get(SyncFilterKey.REPO_IDS) if sf else None
        org_active = org_f is not None and not org_f.is_empty()
        repo_active = repo_f is not None and not repo_f.is_empty()

        if org_active:
            op = org_f.operator_value
            if op == FilterOperator.IN:
                return list(org_f.value), True  # type: ignore[arg-type]
            excluded = set(org_f.value)  # type: ignore[arg-type]
            return await self._list_all_visible_orgs(excluded, raise_failed=raise_failed)

        if repo_active:
            op = repo_f.operator_value
            if op == FilterOperator.IN:
                orgs = sorted({
                    full_name.split("/")[0]
                    for full_name in repo_f.value  # type: ignore[union-attr]
                    if "/" in full_name
                })
                if orgs:
                    return orgs, True

        return await self._list_all_visible_orgs(excluded=None, raise_failed=raise_failed)

    async def _list_all_visible_orgs(self, excluded: set[str] | None, *, raise_failed: bool = False) -> tuple[list[str], bool]:
        c = self.c
        res = await c.runtime.ds_call(c.data_source.list_user_orgs)
        if not res.success:
            log_event(self.logger, "github.list_orgs.failed", level=logging.WARNING, connector_id=c.connector_id,
                      status_code=res.status_code, error_type=res.exception_type)
            if raise_failed:
                raise failed_call(res)
            return [], False
        logins = [getattr(o, "login", None) for o in (res.data or [])]
        logins = [login for login in logins if login]
        if excluded:
            kept = [login for login in logins if login not in excluded]
            # Nobody is left to read: the filter says so, not a listing that failed or showed nothing.
            self._all_orgs_excluded = bool(logins) and not kept
            logins = kept
        return logins, True

    # ------------------------------------------------------------------
    # Phase B: org-verified-domain emails (GraphQL, batched)
    # ------------------------------------------------------------------

    async def _resolve_via_verified_domains(
        self, dict_member: dict[int, Any], unresolved_ids: set[int], orgs: list[str]
    ) -> dict[int, str]:
        """Resolve org members' corporate emails via ``organizationVerifiedDomainEmails``.

        One aliased ``user(login:)`` field per member, ``VERIFIED_DOMAIN_EMAIL_BATCH``
        per query, spending GraphQL's separate point budget (~1 point each).
        Only org members are queried — the field is defined per-membership, so
        outside collaborators can never carry a verified-domain address.

        Best-effort by design: the field returns data only when the token
        belongs to an org owner AND the org has a verified domain. Any failure
        (missing scope, no verified domain, unknown login in the chunk) stops
        this org's sweep and later phases take over — never the sync.

        Returns the first email found for each member, in the order of ``orgs``; every
        email found is kept in ``_verified_emails``.
        """
        c = self.c
        self._verified_emails = {}
        member_ids = getattr(self, "_member_ids", set())
        candidates: list[tuple[int, str]] = []
        for uid in sorted(unresolved_ids & member_ids):
            login = getattr(dict_member[uid], "login", None)
            if isinstance(login, str) and _GITHUB_LOGIN_RE.fullmatch(login):
                candidates.append((uid, login))
        if not candidates:
            return {}

        resolved: dict[int, str] = {}
        for org in orgs:
            if not _GITHUB_LOGIN_RE.fullmatch(org):
                continue
            listed = self._org_member_ids.get(org)
            asked = [(uid, login) for uid, login in candidates if listed is None or uid in listed]
            earlier_chunk_read = False
            for start in range(0, len(asked), VERIFIED_DOMAIN_EMAIL_BATCH):
                chunk = asked[start : start + VERIFIED_DOMAIN_EMAIL_BATCH]
                query = self._verified_domain_query(org, [login for _, login in chunk])
                res = await c.runtime.ds_call(c.data_source.graphql_query, query)
                if not res.success:
                    # A first-chunk refusal is how a token that is not an org owner always
                    # answers, and must not stop it linking; a failure after a chunk was
                    # read, or one GitHub may not repeat, is an outage that left members
                    # unresolved.
                    if earlier_chunk_read or _is_transient_failure(res):
                        self._listing.cut(f"the verified-domain emails of {org} could not all be read")
                        self._unread_ids.update(uid for uid, _ in asked[start:])
                    self.logger.info(
                        "Verified-domain email lookup unavailable for org %s: %s. "
                        "(Requires an org-owner token and a verified domain on the "
                        "org.) Profile emails will cover these members instead.",
                        org, str(getattr(res, "error", ""))[:200],
                    )
                    break
                earlier_chunk_read = True
                data = res.data if isinstance(res.data, dict) else {}
                for idx, (uid, _login) in enumerate(chunk):
                    node = data.get(f"u{idx}")
                    emails = (
                        node.get("organizationVerifiedDomainEmails")
                        if isinstance(node, dict) else None
                    )
                    for email in emails or []:
                        if (
                            isinstance(email, str)
                            and email.strip()
                            and not _is_noreply_email(email)
                        ):
                            resolved.setdefault(uid, email.strip())
                            self._verified_emails.setdefault(uid, []).append(email.strip())
        return resolved

    @staticmethod
    def _verified_domain_query(org: str, logins: list[str]) -> str:
        """Aliased batch query: ``uN: user(login:...) { organizationVerifiedDomainEmails }``.

        Inputs are pre-validated against ``_GITHUB_LOGIN_RE``, so plain
        interpolation cannot break out of the string literals.
        """
        fields = "\n".join(
            f'  u{i}: user(login: "{login}") '
            f'{{ organizationVerifiedDomainEmails(login: "{org}") }}'
            for i, login in enumerate(logins)
        )
        return f"query {{\n{fields}\n}}"

    # ------------------------------------------------------------------
    # Phase C: visible emails
    # ------------------------------------------------------------------

    @staticmethod
    def _plain_email_attr(member: Any) -> str | None:
        """``member.email`` when the payload carries one, else None.

        The ``/orgs/{org}/members`` listing payload has no ``email`` field at
        all, so listing members resolve to None here and go through the
        explicit ``get_user`` enrichment instead.
        """
        email = getattr(member, "email", None)
        if isinstance(email, str) and email.strip() and not _is_noreply_email(email):
            return email.strip()
        return None

    async def _enrich_members_with_full_profile(
        self, dict_member: dict[int, Any], ids_to_enrich: set[int]
    ) -> dict[int, Any]:
        """Fetch ``GET /users/:login`` per unresolved member to recover the public email.

        A profile fetched within ``_GITHUB_PROFILE_REUSE_SECONDS``, by this
        connector or another of the org, is reused instead of fetched again.
        That includes one that had no public email: it is the usual case, and
        it would otherwise be fetched again on every sync. A profile another
        sync is fetching right now is waited for, not fetched twice.

        Concurrency bounded by ``_GITHUB_USER_ENRICHMENT_CONCURRENCY``. Falls
        back to the original (partial) member payload on any per-user failure
        so one misbehaving lookup does not abort the sweep.
        """
        c = self.c
        org_id = c.data_entities_processor.org_id
        sem = asyncio.Semaphore(_GITHUB_USER_ENRICHMENT_CONCURRENCY)
        reused = fetched = 0

        async def fetch_full_user(uid: int) -> tuple[int, Any, bool]:
            nonlocal reused, fetched
            member = dict_member[uid]
            login = getattr(member, "login", None)
            if not login:
                return uid, member, True
            key = (org_id, uid)
            async with _profile_fetch_locks.setdefault(key, asyncio.Lock()):
                profile = _recent_profile(org_id, uid)
                if profile is not None:
                    reused += 1
                    return uid, profile, True
                async with sem:
                    if c.run_state.rejected is not None:
                        return uid, member, False  # signed out: the rest would be refused too
                    fetched += 1
                    res = await c.runtime.ds_call(c.data_source.get_user, login)
                if res.success and res.data is not None:
                    _recent_profiles[key] = (time.monotonic(), res.data)
                    return uid, res.data, True
                return uid, member, False

        enriched: dict[int, Any] = {}
        failed = 0
        for fut in asyncio.as_completed([fetch_full_user(uid) for uid in ids_to_enrich]):
            uid, obj, ok = await fut
            enriched[uid] = obj
            if not ok:
                failed += 1
                self._unread_ids.add(uid)
        if reused:
            self.logger.info(
                "Reused %s GitHub profile(s) fetched in the last %s h; fetched %s",
                reused, int(_GITHUB_PROFILE_REUSE_SECONDS // 3600), fetched,
            )
        if failed:
            # The profile email is what presence is judged by, so a member whose fetch
            # failed may be an unseen creator. Failed fetches are not cached: the next sync retries.
            self._listing.row_failed(f"{failed} GitHub profile(s) could not be fetched")
            self.logger.info(
                "Could not fetch full GitHub profile for %s user(s); using partial payload",
                failed,
            )
        return enriched

    # ------------------------------------------------------------------
    # Phase A: cached AppUsers
    # ------------------------------------------------------------------

    async def _resolve_cached_users(self, unresolved_ids: set[int]) -> dict[int, str]:
        """DB lookup by GitHub numeric id from a prior sync — skips re-resolution."""
        c = self.c
        cached = await c.data_entities_processor.get_all_app_users(c.connector_id)
        cached_by_source_id = {
            u.source_user_id: u.email for u in cached if u.source_user_id and u.email
        }
        resolved: dict[int, str] = {}
        for uid in unresolved_ids:
            email = cached_by_source_id.get(str(uid))
            if email:
                resolved[uid] = email
        return resolved

    # ------------------------------------------------------------------
    # AppUser persistence
    # ------------------------------------------------------------------

    async def _persist_app_users(
        self, dict_member: dict[int, Any], resolved_email: dict[int, str]
    ) -> None:
        """Upsert an ``AppUser`` for every principal with a resolved email.

        The email is not checked against the PipesHub directory. An address the
        platform has not seen yet is still that person's identity: the account
        is created here and the permission edge attaches to it, so access is
        already in place when they are provisioned or sign in with it. Gating on
        the directory instead would silently drop real collaborators — see
        ``gitlab/users.py`` for the same contract.
        """
        c = self.c
        if not resolved_email:
            return

        app_users: list[AppUser] = []
        for uid, email in resolved_email.items():
            member = dict_member.get(uid)
            # `login` is always on the list payload so reading it is free;
            # `name` is not, and on a partial NamedUser would lazily fetch.
            full_name = (
                (getattr(member, "name", None) or getattr(member, "login", None) or email)
                if member else email
            )
            app_users.append(
                AppUser(
                    app_name=c.connector_name,
                    org_id=c.data_entities_processor.org_id,
                    connector_id=c.connector_id,
                    source_user_id=str(uid),
                    is_active=True,
                    email=email,
                    full_name=full_name,
                )
            )

        if not app_users:
            return

        await c.data_entities_processor.on_new_app_users(app_users)
