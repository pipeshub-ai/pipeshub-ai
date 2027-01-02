"""The Box full walk: every item a PipesHub user can see is read once, by an identity that can read it, and placed
where Box keeps it.

1. **Discovery.** Each in-scope user's root is listed as that user. Each top-level item there is noted with its owner
   and the users who see it (its seers).
2. **Roots.** Each discovered item is a root. Its place in its owner's tree comes from one read as the owner, when the
   owner can be acted as: a share nested in a folder the user cannot see is placed under its real parent, not left
   at the top. A discovered item inside another discovered one is reached by that one's walk. Owners that can be
   acted as go first, in Box-id order; the items of other owners (external users, other apps) after them.
3. **Walk.** A root is listed by its owner when the owner is a PipesHub user, and otherwise by its seers in Box-id
   order, the owner last. A collaborator lists the same subtree as the owner, since collaborations pass down the
   tree. Every listed child's parent is the folder it was listed in, whatever its path says to the identity that
   listed it. Owner content no PipesHub user reaches is never listed.
4. **Grants.** An item's collaborators are read by its owner first, then by the identities that listed it. Only an
   explicit ``has_collaborations`` false skips the read. A read no identity could complete keeps the item's stored
   grants (``acl.py``).

**Visited.** A folder counts once its listing completed; an item once it was written from a complete collaborator
read. A non-owner's 403 or 404 marks nothing, so the next identity tries. An item a later listing shows in another
folder is moved there, with its grants kept and no new read.

A **seer walk** (``run`` with one user to discover) reads one user's root the same way: when an account is linked
anew, or a user is newly in scope.

**Scope** (``scope.BoxScope``, the folder and owner filters). Each item is placed before it is read: a root by its
owner's read (or at its owner's own root), a listed item by the folders it was listed under. What the filters leave out
is neither listed nor read nor written, so an excluded folder costs no call at all. A share nested in an excluded folder
is placed by its owner's read, never by the path of the user who sees it at their root, whose path stops at the share.
A stored record met out of scope is only noted (``BoxConnector._left_scope``): stored records are removed by the
shared helper alone (``folder_id_scope``).
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Optional

from app.connectors.core.base.connector.connector_service import (
    ActionItem,
    replace_action_item,
)
from app.connectors.core.registry.folder_id_scope import Ancestry, ScopeOutcome
from app.connectors.sources.box.acl import (
    AclRead,
    AclStatus,
    has_no_collaborations,
    read_item_acl,
)
from app.connectors.sources.box.governor import CallClass, call_class
from app.connectors.sources.box.trash import in_trash, is_gone
from app.sources.client.box.box import BoxResponse
from app.utils import error_class

if TYPE_CHECKING:
    from collections.abc import (
        AsyncIterator,
        Awaitable,
        Callable,
        Iterable,
        Mapping,
        Sequence,
    )

    from app.connectors.sources.box.connector import BoxConnector
    from app.connectors.sources.box.scope import Check
    from app.connectors.sources.microsoft.common.msgraph_client import RecordUpdate
    from app.models.entities import AppUser
    from app.sources.external.box.box import BoxDataSource

ROOT_ID = "0"
# Box's largest folder page.
LIST_PAGE = 1000
ACL_UNREAD_ITEM = "box_acl_unread"


class _Keep:
    """A top-level item's place is not known to the identity that found it: its stored parent stays (none for a new
    record). Only owners Box will not let the app act as leave items so, and seer walks that act as the seer only."""

    def __repr__(self) -> str:
        return "KEEP_PARENT"


KEEP_PARENT = _Keep()
Parent = str | None | _Keep


@dataclass(frozen=True)
class Listing:
    """What a walk knows about an entry when it writes it: where it was listed, the logins of who sees it at their root
    (None: the writer's own "Shared with Me", as outside a walk), and the collaborator read it made. ``acl`` None means
    no read was made for this write (a move): the stored grants stay. ``place``: the folders above it, for the scope."""

    parent: Parent
    seer_logins: Optional[tuple[str, ...]] = None
    acl: Optional[AclRead] = None
    place: Optional[Ancestry] = None


def box_order(box_id: str) -> tuple[int, str]:
    """Box ids are numbers in strings: shorter first, so '9' comes before '10'."""
    return (len(box_id), box_id)


def owner_of(entry: Mapping[str, Any]) -> str:
    return str((entry.get("owned_by") or {}).get("id") or "")


class Listed(enum.Enum):
    OK = "ok"
    NOT_VISIBLE = "not_visible"  # a 403 or 404 to an identity that is not the owner: another may list it
    GONE = "gone"                # the owner's 404, or its 403 (Box Shield): settled unreadable, asked once more later
    FAILED = "failed"            # anything else: this run's read is incomplete
    STOPPED = "stopped"          # the budget ended, or Box refused the app itself


@dataclass
class Root:
    item_id: str
    entry: dict
    owner: str
    seers: list[str]
    parent: Parent
    # Discovered items above this one in its owner's tree (from the owner's read).
    ancestors: tuple[str, ...] = ()
    # Every folder above it, nearest first, and whether those are all of them: where the scope places it.
    above: tuple[str, ...] = ()
    above_known: bool = True

    @property
    def place(self) -> Ancestry:
        return Ancestry(self.item_id if self.entry.get("type") == "folder" else None, self.above, self.above_known)


@dataclass
class WalkReport:
    roots: int = 0
    roots_done: list[str] = field(default_factory=list)
    roots_skipped: list[str] = field(default_factory=list)
    roots_failed: list[str] = field(default_factory=list)
    stopped: bool = False
    acl_unread: int = 0
    owner_reads: int = 0
    # Items the scope leaves out, met and not read further (an excluded folder counts once, not its contents).
    out_of_scope: int = 0
    # Items left at the top because the folder stored above them was not seen holding their owner's items this run.
    place_unknown: int = 0
    # Owners Box refuses for now who alone could say whether some root lies in a chosen folder: they are owed.
    places_missed: set[str] = field(default_factory=set)

    @property
    def finished(self) -> bool:
        """No root is left: each was walked to its end, in this run or an earlier one of the same walk."""
        return not self.stopped and not self.roots_failed

    @property
    def walked_every_root(self) -> bool:
        """Every root was walked in this run, each to its end: the run saw everything a walk sees."""
        return self.finished and not self.roots_skipped


class BoxWalk:
    """One walk. ``in_scope``: the PipesHub users who can be acted as. ``linked``: every account that can sign in, by
    Box id, for acting as owners. ``completed_roots``: roots an earlier run of the same walk finished, skipped here.
    ``budget()`` answers False once the run may make no more bulk calls."""

    def __init__(
        self,
        connector: "BoxConnector",
        in_scope: Sequence["AppUser"],
        linked: Mapping[str, "AppUser"],
        service_account_id: Optional[str],
        *,
        completed_roots: Iterable[str] = (),
        budget: Optional[Callable[[], bool]] = None,
        on_root_done: Optional[Callable[["BoxWalk", str], Awaitable[None]]] = None,
        owed_arrivals: Iterable[str] = (),
    ) -> None:
        self.c = connector
        self.in_scope = sorted(in_scope, key=lambda u: box_order(u.source_user_id))
        self.in_scope_ids = {u.source_user_id for u in self.in_scope}
        self.users: dict[str, "AppUser"] = {**linked, **{u.source_user_id: u for u in self.in_scope}}
        self.svc = service_account_id
        self.completed_before = set(completed_roots)
        self.budget = budget
        self.on_root_done = on_root_done
        self.entries: dict[str, dict] = {}
        self.seers: dict[str, list[str]] = {}
        # Each user's root listed to its end: every item there, whoever owns it.
        self.roots_listed: dict[str, set[str]] = {}
        self.listed: set[str] = set()
        # The children each folder listed in full showed, and the items placed by their stored parent alone (that
        # parent, the entry and who listed it).
        self.children: dict[str, set[str]] = {}
        self.kept_place: dict[str, tuple[str, dict, str]] = {}
        self.visited: set[str] = set()
        self.placed: dict[str, Optional[str]] = {}
        # Each folder taken: the folders above it, nearest first, and whether those are all of them.
        self.chain: dict[str, tuple[tuple[str, ...], bool]] = {}
        self.reached: set[str] = set()
        self.place_unknown: set[str] = set()
        # Items written in a new place (new, or moved) under a stored folder this walk did not write: entry, lister and
        # that folder.
        self.arrivals: dict[str, tuple[dict, str, str]] = {}
        # Arrivals an earlier run of this walk could not write at the top: stored under that folder now, they count as
        # arrived wherever this walk writes them, so its placement decides them again.
        self.owed_arrivals = set(owed_arrivals)
        # What ``unplace_under`` meant to write at the top and could not.
        self.unplace_failed: set[str] = set()
        self.batch: list[tuple[Any, list[Any]]] = []
        self.report = WalkReport()
        self._owner_of: dict[str, str] = {}
        self._root_failed = False
        # A seer walk that acts only as its user (an account linked anew): listing and reads go to it first.
        self._as_seer: Optional[str] = None
        # A walk of one account's root only: a restore (``_as_seer``), or a seer mark's walk of what the graph lacks.
        self._one_root = False

    # ---- identities ------------------------------------------------------------------------------------------

    def can_act_as(self, box_id: str) -> bool:
        if not box_id or self.c._sign_in_refused:
            return False
        if box_id == self.svc:
            return self.c._may_act_as(box_id)
        return box_id in self.users and self.c._may_act_as(box_id)

    def view(self, box_id: str) -> "BoxDataSource":
        # The app's own id is sent with no As-User (BoxDataSource.for_user).
        return self.c.data_source.for_user(box_id)

    def login(self, box_id: str) -> str:
        user = self.users.get(box_id)
        return (user.email or "") if user else ""

    def _budget_left(self) -> bool:
        if self.c._sign_in_refused or self.c._app_refused:
            return False
        if self.budget is not None and not self.budget():
            self.report.stopped = True
            return False
        return True

    async def _settle(self, box_id: str, response: BoxResponse) -> None:
        """Box would not let the app act as this account: whose trouble it is (BoxConnector._settle_refused_as_user)."""
        user = self.users.get(box_id)
        if user is not None:
            await self.c._settle_refused_as_user(user, response)
        else:
            self.c._read_complete = False

    def _owe_listing(self, folder_id: str, seers: Sequence[str]) -> None:
        """A folder this walk was just shown, and Box then would not list to anyone it could ask: what it holds is owed a
        read of its own (``BoxConnector._owe_what_box_refused``), or one refusal would leave it out for good."""
        self.c.logger.warning("box.walk.listing_refused", extra={"folder_id": folder_id})
        self._owe_read(folder_id, seers)

    def _owe_read(self, folder_id: str, seers: Sequence[str]) -> None:
        """What a stored folder holds, to be read as its owner, or, with one the app cannot act as, as who sees it. Nobody
        sees what a hidden owner's holds."""
        owner = self._owner_of.get(folder_id) or ""
        if owner in self.c._hidden_owners:
            return
        known = owner == self.svc or (owner in self.users and owner not in self.c._cannot_sign_in_ids)
        self.c._refused_listings[folder_id] = (owner, [] if known else list(seers))

    def _owe_unfinished(self, begun: Sequence[Root]) -> None:
        """A shared folder a walk of what is not stored began and did not finish is stored by now, so the next such walk
        passes it by, and what it holds would be left out: it is owed a read as well."""
        for root in begun:
            if root.item_id not in self.report.roots_done and root.entry.get("type") == "folder":
                self._owe_read(root.item_id, root.seers)

    # ---- listing ---------------------------------------------------------------------------------------------

    async def _pages(
        self, lister: str, folder_id: str, outcome: list[Listed], *, others_may_see: bool = False,
    ) -> AsyncIterator[list[dict]]:
        """The folder's entries a page at a time, as ``lister``, paged by marker; ``outcome`` ends holding how the
        listing ended. ``others_may_see``: the owner's 403 or 404 is not taken as settled (``_failed_listing``)."""
        view = self.view(lister)
        marker: Optional[str] = None
        seen: set[str] = set()
        while True:
            if not self._budget_left():
                outcome.append(Listed.STOPPED)
                return
            if not self.can_act_as(lister):
                # Found unable to sign in since this listing began: someone else lists the folder.
                outcome.append(Listed.NOT_VISIBLE)
                return
            response = await view.folders_get_folder_items(
                folder_id=folder_id, limit=LIST_PAGE, fields=self.c.listing_fields(), usemarker=True, marker=marker,
            )
            if not response.success:
                outcome.append(await self._failed_listing(lister, folder_id, response, others_may_see=others_may_see))
                return
            data = self.c._to_dict(response.data)
            yield list(data.get("entries") or [])
            marker = data.get("next_marker") or None
            if marker is None:
                outcome.append(Listed.OK)
                return
            if marker in seen:
                self.c.logger.warning("box.walk.marker_repeated", extra={"folder_id": folder_id})
                self.c._read_complete = False
                outcome.append(Listed.FAILED)
                return
            seen.add(marker)

    async def _failed_listing(
        self, lister: str, folder_id: str, response: BoxResponse, *, others_may_see: bool = False,
    ) -> Listed:
        """``others_may_see``: a root's own listing, which others found at their root. Its owner as this run knew it may
        no longer own it (Box re-owns what moves into someone else's folder), so its 403 or 404 leaves the root to
        them."""
        if self.c._refused_as_user(response):
            await self._settle(lister, response)
            return Listed.STOPPED if self.c._app_refused else Listed.NOT_VISIBLE
        if self.c._is_sign_in_refusal(response):
            self.c._mark_read_incomplete(response)
            return Listed.STOPPED
        if folder_id == ROOT_ID:
            # Nobody else lists this account's All Files: what only it reaches goes unread, so the read is not complete.
            self.c.logger.warning("box.walk.root_listing_failed", extra={"status": getattr(response, "status", None)})
            self.c._read_complete = False
            return Listed.FAILED
        if self.c._is_final_answer(response):
            owner = self._owner_of.get(folder_id, "")
            return Listed.GONE if owner and lister == owner and not others_may_see else Listed.NOT_VISIBLE
        self.c.logger.warning(
            "box.walk.listing_failed", extra={"folder_id": folder_id, "status": getattr(response, "status", None)}
        )
        self.c._mark_read_incomplete(response)
        return Listed.FAILED

    # ---- 1. discovery ----------------------------------------------------------------------------------------

    async def discover(self, users: Sequence["AppUser"]) -> None:
        """Each user's root, as that user: its top-level items, their owners and who sees them."""
        for user in sorted(users, key=lambda u: box_order(u.source_user_id)):
            box_id = user.source_user_id
            if self.c._sign_in_refused or self.c._app_refused or self.report.stopped:
                return
            if not self.can_act_as(box_id):
                continue
            outcome: list[Listed] = []
            at_root: set[str] = set()
            async for page in self._pages(box_id, ROOT_ID, outcome):
                for entry in page:
                    item_id = str(entry.get("id") or "")
                    if item_id:
                        at_root.add(item_id)
                    if not item_id or owner_of(entry) in self.c._hidden_owners:
                        continue
                    self.c._note_chosen_met(entry)
                    self.entries.setdefault(item_id, entry)
                    self._owner_of.setdefault(item_id, owner_of(entry))
                    seers = self.seers.setdefault(item_id, [])
                    if box_id not in seers:
                        seers.append(box_id)
            if outcome == [Listed.OK]:
                self.roots_listed[box_id] = at_root

    async def _keep_unstored(self) -> None:
        """Only the discovered items the graph does not hold as Box shows them: a user newly in scope sees the rest
        through what is stored already. Two kinds of stored item are walked too, since what is stored gives the user
        nothing: one stored in another drive than its owner's (an account the app can act as), moved there with no
        event; and one the graph gives a user whose root shows it no grant on, of its own or of a group it is in (an
        account withdrawn with its grants and restored while it was not a PipesHub user, say)."""
        for item_id in list(self.entries):
            stored = await self.c.data_entities_processor.get_record_by_external_id(self.c.connector_id, item_id)
            if stored is None:
                continue
            owner = owner_of(self.entries[item_id])
            if self.can_act_as(owner) and (stored.external_record_group_id or None) != (owner or None):
                continue
            seers = [s for s in self.seers.get(item_id, ()) if s != owner]
            if seers:
                holders = await self.c._grant_holders(item_id)
                if holders is None or not set(seers) <= holders:
                    continue
            self.entries.pop(item_id)
            self.seers.pop(item_id, None)

    # ---- 2. roots --------------------------------------------------------------------------------------------

    async def _owner_read(
        self, owner: str, entry: dict, seers: Sequence[str] = (),
    ) -> tuple[Optional[dict], Optional[list[str]], bool]:
        """The item as its owner sees it: (entry, the folders above it, gone). A failed read leaves its place
        unknown. ``seers``: who found it, asked when the owner's answer is a plain 404."""
        item_id = str(entry.get("id"))
        # One read a run per item and owner: a run makes several walks (a seer walk for each new grantee of a share),
        # and each would read the same shared item as its owner again. A failed read is not made again either.
        memo = self.c._owner_reads
        if (owner, item_id) in memo:
            got, path, gone = memo[(owner, item_id)]
            return (dict(got) if got is not None else None), (list(path) if path is not None else None), gone
        result = await self._owner_read_once(owner, entry, item_id)
        if result is None:
            # Box answers a plain 404 alike for a deleted item and for one the owner no longer reaches (re-owned, say):
            # gone only when no seer that found it reads it either. Not kept, since a later walk's seers may differ.
            return None, None, not await self._readable_by_seer(owner, entry, item_id, seers)
        memo[(owner, item_id)] = result
        return result

    async def _get_item(self, box_id: str, entry: dict, item_id: str) -> BoxResponse:
        view = self.view(box_id)
        if entry.get("type") == "folder":
            return await view.folders_get_folder_by_id(item_id, fields=self.c.listing_fields())
        return await view.files_get_file_by_id(item_id, fields=self.c.listing_fields())

    async def _owner_read_once(
        self, owner: str, entry: dict, item_id: str,
    ) -> Optional[tuple[Optional[dict], Optional[list[str]], bool]]:
        """None: the owner's answer was a 404 and the item is not in the owner's trash."""
        self.report.owner_reads += 1
        response = await self._get_item(owner, entry, item_id)
        if not response.success:
            if self.c._refused_as_user(response):
                await self._settle(owner, response)
            elif isinstance(response, BoxResponse) and response.status == 404:
                trashed = await in_trash(self.view(owner), item_id, is_folder=entry.get("type") == "folder",
                                         to_dict=self.c._to_dict)
                return (None, None, True) if trashed else None
            else:
                self.c._mark_read_incomplete(response)
            return None, None, False
        # The same read answers the event path's read of the item as this owner later in the run (``_read_as``).
        self.c._item_reads[(owner, item_id)] = response
        got = self.c._to_dict(response.data)
        if is_gone(got):
            return None, None, True
        path = [str(p.get("id")) for p in ((got.get("path_collection") or {}).get("entries") or []) if p.get("id")]
        return got, [p for p in path if p != ROOT_ID], False

    async def _readable_by_seer(self, owner: str, entry: dict, item_id: str, seers: Sequence[str]) -> bool:
        """Whether one of ``seers`` still reads the item outside the trash. A read that failed with an answer that is
        not Box's settled one counts as readable: the item stays, with its place unknown, and the run is incomplete."""
        for seer in seers:
            if seer == owner or not self.can_act_as(seer):
                continue
            if not self._budget_left():
                return True
            response = await self._get_item(seer, entry, item_id)
            if response.success:
                self.c._item_reads[(seer, item_id)] = response
                return not is_gone(self.c._to_dict(response.data))
            if isinstance(response, BoxResponse) and response.status == 404 and await in_trash(
                    self.view(seer), item_id, is_folder=entry.get("type") == "folder", to_dict=self.c._to_dict):
                return False
            if self.c._refused_as_user(response):
                await self._settle(seer, response)
            elif not self.c._is_final_answer(response):
                self.c._mark_read_incomplete(response)
                return True
        return False

    async def plan(self) -> list[Root]:
        scope = self.c._scope
        roots: list[Root] = []
        for item_id in sorted(self.entries, key=box_order):
            entry = self.entries[item_id]
            owner = owner_of(entry)
            seers = self.seers[item_id]
            if not scope.is_everything:
                check = scope.check_unplaced(entry)
                if check.outcome is ScopeOutcome.SKIP and not check.walk_through:
                    # Excluded by its own ID or by its owner: no read places it.
                    await self._out_of_scope(entry, check)
                    continue
            if owner in seers and (owner in self.in_scope_ids or owner == self._as_seer):
                # At its owner's own root: its owner's All Files is its place.
                roots.append(Root(item_id, entry, owner, seers, None))
                continue
            if item_id in self.completed_before:
                roots.append(Root(item_id, entry, owner, seers, KEEP_PARENT))
                continue
            # A seer walk reads no owner to place what it finds, unless the folder filter needs the place.
            places_by_owner = self._as_seer is None or not scope.folders.is_everything
            if not places_by_owner or not self.can_act_as(owner):
                roots.append(Root(item_id, entry, owner, seers, KEEP_PARENT, **await self._kept_place(entry, read=False)))
                continue
            if not self._budget_left():
                break
            got, path, gone = await self._owner_read(owner, entry, seers)
            if gone:
                continue
            if got is None or path is None:
                roots.append(Root(item_id, entry, owner, seers, KEEP_PARENT, **await self._kept_place(entry, read=True)))
                continue
            for folder_id in path:
                # Box's owner of a folder owns everything in it, so the folders above an item are its owner's too.
                self._owner_of.setdefault(folder_id, owner)
            roots.append(Root(item_id, {**entry, **got}, owner, seers, path[-1] if path else None,
                              ancestors=tuple(p for p in path if p in self.entries), above=tuple(reversed(path))))
        if not scope.is_everything:
            self._find_owners()
            scope = self.c._scope
            kept: list[Root] = []
            for root in roots:
                # A root an earlier run of this walk finished was in scope then, and the scope is part of the walk.
                check = None if root.item_id in self.completed_before else scope.check(root.entry.get("owned_by"), root.place)
                if check is None or check.outcome.in_scope or check.walk_through:
                    kept.append(root)
                else:
                    await self._out_of_scope(root.entry, check, root.place)
            roots = kept
        roots.sort(key=lambda r: (
            (0, box_order(r.owner)) if self.can_act_as(r.owner) else (1, (0, "")), box_order(r.item_id),
        ))
        self.report.roots = len(roots)
        return roots

    async def _kept_place(self, entry: dict, *, read: bool) -> dict[str, Any]:
        """Where the scope places a root that keeps its stored parent: by the stored folders above it. With an owner the
        app cannot act as, nobody can see more, so that place is all there is (none for a new record: the top, where
        it is written). With one whose read failed (``read``), a chain that does not reach the top leaves it unknown.
        One Box refuses for now can say it later. Not in takes a new record in all the same; if it lies in a folder left
        out, the next full sync takes it away. In leaves it out, and while a chosen folder may be theirs, the walk says
        whom it missed (``places_missed``), so that their account is owed (``_owe_what_box_refused``)."""
        if self.c._scope.folders.is_everything:
            return {}
        above, reached_top = await self.c._stored_above(str(entry.get("id")))
        if (owner := owner_of(entry)) in self.c._refused_ids:
            read = False
            if not self.c._scope.folders.exclude and await self.c.filters_theirs(owner) is not False:
                self.report.places_missed.add(owner)
                self.c._places_missed.add(owner)
        if above is None:
            return {"above": (), "above_known": not read}
        return {"above": above, "above_known": reached_top or not read}

    def _find_owners(self) -> None:
        """Owners the In filter names are found among the owners of what the walk met, as well as in the user list."""
        self.c._note_owners(e.get("owned_by") for e in self.entries.values())
        scope = self.c._scope
        if not scope.owners.exclude and scope.owners.missing:
            self.c._scope = scope.locate_owners(e.get("owned_by") for e in self.entries.values())

    async def _out_of_scope(self, entry: dict, check: "Check", place: Optional[Ancestry] = None) -> None:
        """``place``: where the exclusion found it, kept for the removal when it reaches the top; stored parents may
        predate a move."""
        self.report.out_of_scope += 1
        await self.c._left_scope(entry, check, place if place is not None and place.complete else None)

    def listers(self, root: Root, tried: frozenset[str] | set[str] = frozenset()) -> list[str]:
        """Who lists the root, read again at each use and leaving out ``tried``: an owner found unable to sign in part
        way, or that no longer sees the root, leaves it to the seers (as the inactive-account handling settles it; a hidden owner's content is
        skipped by ``_take``)."""
        if self._as_seer is not None:
            return [self._as_seer] if self.can_act_as(self._as_seer) and self._as_seer not in tried else []
        if root.owner in self.in_scope_ids and self.can_act_as(root.owner) and root.owner not in tried:
            return [root.owner]
        candidates = [s for s in root.seers if self.can_act_as(s) and s not in tried]
        if self.can_act_as(root.owner) and root.owner not in candidates and root.owner not in tried:
            candidates.append(root.owner)
        return candidates

    def _others_asked(self, root: Root) -> bool:
        """Whether someone who found the root can be asked still, so that what Box did not list to them is closed to them too."""
        return any(self.can_act_as(s) for s in root.seers)

    def parent_confirmed(self, item_id: str, parent_id: str) -> bool:
        """Whether an item whose place is not known may stay under the folder stored above it. A listing of that folder
        completed this run says whether the item is still in it. One that did not complete says nothing, and in a full
        walk neither does a folder no root showed this run: kept there, an item that left would keep its old readers.
        A restore walk or a seer-mark walk lists one account's root only, so there an item keeps a folder the run did not
        reach, as stored, until a full walk confirms it."""
        if parent_id in self.listed:
            return item_id in self.children.get(parent_id, ())
        return self._one_root and parent_id not in self.reached

    def current_owner(self, item_id: str) -> Optional[str]:
        """The owner this run saw for an item, in a listing or above an item its owner read; None when unseen."""
        return self._owner_of.get(item_id) or None

    # ---- 3. the walk -----------------------------------------------------------------------------------------

    async def run(self, discover: Optional[Sequence["AppUser"]] = None, *, as_seer: bool = False,
                  only_unstored: bool = False) -> WalkReport:
        """Walk what ``discover``'s roots show (every in-scope user by default). ``as_seer``: one user's walk that lists
        and reads as that user, the owner only where the user is refused. ``only_unstored``: skip what is stored.
        Every Box call of a walk is BULK work, which the monthly bulk call cap bounds (``budget``)."""
        with call_class(CallClass.BULK):
            return await self._run_walk(discover, as_seer=as_seer, only_unstored=only_unstored)

    async def walk_as(self, entry: dict, seer: str) -> bool:
        """What one stored folder holds, walked as someone who sees it, and the folder kept where it is stored. Whether Box
        listed it and the walk came to its end: one that stopped (``budget``) may have left out what lies further down."""
        item_id = str(entry["id"])
        self._one_root = True
        self.entries[item_id], self._owner_of[item_id], self.seers[item_id] = entry, owner_of(entry), [seer]
        with call_class(CallClass.BULK):
            for root in await self.plan():
                await self._walk_root(root)
            await self._flush()
        return item_id in self.listed and not self.report.stopped

    async def list_roots(self, users: Sequence["AppUser"]) -> None:
        """Only list these users' roots (``roots_listed``): nothing is read or written."""
        with call_class(CallClass.BULK):
            await self.discover(users)

    async def _run_walk(self, discover: Optional[Sequence["AppUser"]], *, as_seer: bool, only_unstored: bool) -> WalkReport:
        self.c._walks_this_run.append(self)
        users = list(discover) if discover is not None else self.in_scope
        self._one_root = (as_seer or only_unstored) and len(users) == 1
        if as_seer and len(users) == 1:
            self._as_seer = users[0].source_user_id
            self.users.setdefault(self._as_seer, users[0])
        await self.discover(users)
        if only_unstored:
            await self._keep_unstored()
        roots = await self.plan()
        begun: list[Root] = []
        for root in [r for r in roots if not r.ancestors] + [r for r in roots if r.ancestors]:
            if self.c._sign_in_refused or self.c._app_refused or self.report.stopped:
                break
            if root.ancestors and root.item_id in self.reached:
                continue
            begun.append(root)
            await self._walk_root(root)
        await self._unplace_moved_out()
        await self._flush()
        if only_unstored and not self.report.stopped:
            self._owe_unfinished(begun)
        self.report.place_unknown = len(self.place_unknown)
        return self.report

    async def _unplace_moved_out(self) -> None:
        """An item placed by its stored parent alone (its owner cannot be acted as) that this walk did not find in that
        parent, though it listed the parent in full, has moved out of it: kept there, it would go on inheriting the
        parent's grants. Its place is now unknown, so it goes to the top."""
        for item_id, (parent, entry, lister) in self.kept_place.items():
            if parent in self.listed and item_id not in self.children.get(parent, ()) and self.placed.get(item_id) == parent:
                own = item_id if entry.get("type") == "folder" else None
                await self._write(entry, None, lister, acl=None, place=Ancestry(own))

    def report_action_items(self) -> None:
        """Set or clear the card's item for collaborator lists Box refused to every identity."""
        if not self.report.acl_unread:
            replace_action_item(self.c, ACL_UNREAD_ITEM, None)
            return
        replace_action_item(self.c, ACL_UNREAD_ITEM, ActionItem(
            code=ACL_UNREAD_ITEM,
            title="Box would not show who can read some items",
            message=(f"Box refused every account the connector may act as when it asked who can read "
                     f"{self.report.acl_unread} item(s). Their access in PipesHub stays as it was until Box answers."),
        ))

    async def _walk_root(self, root: Root) -> None:
        if root.item_id in self.completed_before:
            self.report.roots_skipped.append(root.item_id)
            return
        run_complete = self.c._read_complete
        self.c._read_complete = True
        self._root_failed = False
        self._owner_of.setdefault(root.item_id, root.owner)
        outcome = Listed.NOT_VISIBLE
        tried: set[str] = set()
        while (lister := next(iter(self.listers(root, tried)), None)) is not None:
            tried.add(lister)
            outcome = await self._walk_from(root, lister)
            if outcome is not Listed.NOT_VISIBLE:
                break
        if outcome is Listed.OK and lister is not None and lister != root.owner and root.owner in tried:
            # Its owner could not list it but a seer could: it may have moved to another owner while the walk ran.
            await self._refresh_root(root, lister)
        await self._flush()
        clean = self.c._read_complete and not self._root_failed
        self.c._read_complete = run_complete and self.c._read_complete
        if outcome is Listed.STOPPED:
            return
        if not clean or outcome is Listed.FAILED:
            self.report.roots_failed.append(root.item_id)
            return
        if outcome is Listed.NOT_VISIBLE:
            if self.c._refused_ids & {root.owner, *root.seers}:
                # Who could list it is refused, not the item. Not done, so a walk that resumes this one tries it again;
                # once this one settles, that account is owed a read of all it sees.
                if not self._one_root and self._others_asked(root):
                    # Nor would Box list it to them, who may still open what it holds: a full walk's sweep asks them.
                    self._owe_listing(root.item_id, root.seers)
                return
            # Nobody who found it can list it any more (access lost since discovery): nothing more to read this run.
            self.c.logger.info("box.walk.root_not_visible", extra={"item_id": root.item_id})
            self._owe_listing(root.item_id, root.seers)
        self.report.roots_done.append(root.item_id)
        if self.on_root_done is not None:
            await self.on_root_done(self, root.item_id)

    async def _stored_place_holds(self, item_id: str) -> bool:
        """For an item whose place is not known: True when it has no stored folder above it, or one that
        ``parent_confirmed`` accepts."""
        stored = await self.c.data_entities_processor.get_record_by_external_id(self.c.connector_id, item_id)
        parent_id = stored.parent_external_record_id if stored is not None else None
        return not parent_id or self.parent_confirmed(item_id, parent_id)

    async def _refresh_root(self, root: Root, lister: str) -> None:
        """The root read again as the seer that listed it. When Box names another owner, the record is written again
        with it, placed by that owner's read when the app can act as it, else at the top."""
        view = self.view(lister)
        item_id = root.item_id
        if root.entry.get("type") == "folder":
            response = await view.folders_get_folder_by_id(item_id, fields=self.c.listing_fields())
        else:
            response = await view.files_get_file_by_id(item_id, fields=self.c.listing_fields())
        if not response.success:
            if not self.c._is_final_answer(response):
                self.c._mark_read_incomplete(response)
            return
        got = self.c._to_dict(response.data)
        owner = owner_of(got)
        if not owner or owner == root.owner:
            return
        self._owner_of[item_id] = owner
        parent: Parent = None
        if self.can_act_as(owner):
            placed, path, gone = await self._owner_read(owner, got, [lister])
            if gone:
                return
            if placed is not None and path is not None:
                got = {**got, **placed}
                for folder_id in path:
                    self._owner_of.setdefault(folder_id, owner)
                parent = path[-1] if path else None
        await self._write(got, parent, lister, acl=None)

    async def _walk_from(self, root: Root, lister: str) -> Listed:
        ok, descend = await self._take(root.entry, root.parent, root, lister, root.place)
        if not ok:
            return Listed.STOPPED
        if descend is None:
            return Listed.OK
        return await self._descend(root, lister, descend)

    async def _descend(self, root: Root, lister: str, top: str) -> Listed:
        stack = [top]
        while stack:
            folder_id = stack.pop()
            if folder_id in self.listed:
                continue
            outcome: list[Listed] = []
            sub_folders: list[str] = []
            children: set[str] = set()
            above, known = self.chain.get(folder_id, ((), False))
            others_may_see = folder_id == root.item_id and any(
                s != lister and self.can_act_as(s) for s in root.seers
            )
            async for page in self._pages(lister, folder_id, outcome, others_may_see=others_may_see):
                for entry in page:
                    children.add(str(entry.get("id") or ""))
                    own = str(entry.get("id") or "") if entry.get("type") == "folder" else None
                    place = Ancestry(own, (folder_id, *above), known)
                    ok, descend = await self._take(entry, folder_id, root, lister, place)
                    if not ok:
                        return Listed.STOPPED
                    if descend:
                        sub_folders.append(descend)
                # The page is written before its folders are listed, so a child finds its parent stored.
                await self._flush()
            result = outcome[-1] if outcome else Listed.STOPPED
            if result is Listed.STOPPED:
                return Listed.STOPPED
            if result is Listed.NOT_VISIBLE and folder_id == top:
                return Listed.NOT_VISIBLE
            if result is Listed.OK:
                self.listed.add(folder_id)
                self.children[folder_id] = children
                # Refused in the run this walk goes on from, say.
                self.c._refused_listings.pop(folder_id, None)
            elif result is Listed.GONE:
                self._owe_listing(folder_id, root.seers)
            elif result is Listed.NOT_VISIBLE and not await self._descend_as_others(root, lister, folder_id):
                if lister in self.c._refused_ids and not self._others_asked(root):
                    # Box refused who lists it part way, and nobody else can: that account's trouble, not the folder's.
                    return Listed.NOT_VISIBLE
                # Closed to everyone who sees the folder it is in, and its owner cannot be asked: settled, as when it is
                # closed to its owner.
                self._owe_listing(folder_id, [lister])
            stack.extend(reversed([s for s in sub_folders if s not in self.listed]))
        return Listed.OK

    async def _descend_as_others(self, root: Root, lister: str, folder_id: str) -> bool:
        """A folder this lister lost part way, listed by the root's other listers."""
        for other in self.listers(root):
            if other != lister and await self._descend(root, other, folder_id) is Listed.OK and folder_id in self.listed:
                return True
        return False

    async def _take(
        self, entry: dict, parent: Parent, root: Root, lister: str, place: Ancestry,
    ) -> tuple[bool, Optional[str]]:
        """Write one listed entry: (False when Box refused the app itself, the folder to descend into or None). What the
        scope leaves out is not read or written, and not descended into."""
        item_id = str(entry.get("id") or "")
        owner = owner_of(entry)
        if not item_id or owner in self.c._hidden_owners:
            return True, None
        scope = self.c._scope
        # Read through a held folder filter: a folder not stored is not written, but a chosen folder may be under it.
        read_through = False
        if not scope.is_everything:
            check = scope.check(entry.get("owned_by"), place)
            if not check.outcome.in_scope and not check.walk_through:
                await self._out_of_scope(entry, check, place)
                return True, None
            if check.outcome.in_scope:
                self.c._saw(entry, place)
            # A chosen folder that is missing only because Box refuses its owner for now (``_chosen_refused``) is looked for in
            # that owner's folders alone, and once the app may act as them: nothing else that is not stored is read through
            # for it. That of an owner who can sign in no more may be anybody's by now.
            refused = {f: o for f, o in self.c._chosen_refused.items() if o in self.c._linked_users}
            read_through = check.walk_through and bool(
                set(scope.folders.missing) - refused.keys()
                or (owner in refused.values() and owner not in self.c._refused_ids)
            )
            if (
                check.walk_through and not read_through and scope.folders.missing
                and not await self.c._stored(item_id)
            ):
                return True, None
        if owner:
            self._owner_of[item_id] = owner
        if entry.get("type") == "folder":
            self.chain[item_id] = (place.parents, place.complete)
        kept = isinstance(parent, _Keep)
        if kept and item_id in self.placed:
            parent = self.placed[item_id]
            kept = False
        if kept and not await self._stored_place_holds(item_id):
            parent, kept = None, False
            self.place_unknown.add(item_id)
        descend = item_id if entry.get("type") == "folder" and item_id not in self.listed else None
        if item_id in self.visited:
            if not isinstance(parent, _Keep) and self.placed.get(item_id) != parent:
                await self._write(entry, parent, lister, acl=None, place=place)
            return True, descend
        acl = await self._read_acl(entry, owner, root, lister)
        if acl is None:
            return False, None
        if not await self._write(entry, parent, lister, acl=acl, place=place):
            return True, descend if read_through else None
        if kept and self.placed.get(item_id):
            self.kept_place[item_id] = (self.placed[item_id], entry, lister)
        if acl.complete:
            self.visited.add(item_id)
        return True, descend

    async def _read_acl(self, entry: dict, owner: str, root: Root, lister: str) -> Optional[AclRead]:
        """The first complete read of the entry's collaborators, owner first; None when the walk must stop (the budget
        ended, or Box refused the app itself)."""
        if has_no_collaborations(entry):
            return AclRead.none_listed()
        if not self._budget_left():
            return None
        item_id = str(entry.get("id"))
        if self._as_seer is not None:
            order = [self._as_seer, owner]
        else:
            # The item's own seers see it directly: one of them may read what its owner is refused.
            order = [owner, lister, *self.seers.get(item_id, ()), *root.seers]
        readers: list[str] = []
        for reader in order:
            if reader not in readers and self.can_act_as(reader):
                readers.append(reader)
        if await self.c._copies_no_source_access():
            # Without a licence key no collaborator is read; the processor keeps what is stored (``BoxPermissionsMixin``).
            return AclRead.not_read_without_licence()
        last = AclRead(AclStatus.REFUSED)
        for n, reader in enumerate(readers):
            if n and not self._budget_left():
                return None
            read = await read_item_acl(self.view(reader), item_id, str(entry.get("type")))
            if read.complete:
                return read
            last = read
            if self.c._refused_as_user(read.failure):
                await self._settle(reader, read.failure)
                continue
            if self.c._is_sign_in_refusal(read.failure):
                self.c._mark_read_incomplete(read.failure)
                return None
            if read.status is AclStatus.PARTIAL:
                # A failure, not a refusal: another identity would meet it too. Read again by a later run.
                self.c._mark_read_incomplete(read.failure)
                return read
        self.report.acl_unread += 1
        self.c.logger.warning("box.walk.acl_refused", extra={"item_id": item_id, "identities": len(readers)})
        return last

    def _seer_logins(self, item_id: str, owner: str) -> tuple[str, ...]:
        return tuple(login for s in self.seers.get(item_id, ()) if s != owner and (login := self.login(s)))

    async def _write(
        self, entry: dict, parent: Parent, lister: str, *, acl: Optional[AclRead], place: Optional[Ancestry] = None,
    ) -> bool:
        item_id = str(entry.get("id"))
        update: Optional["RecordUpdate"] = await self.c._process_box_entry(
            entry=entry,
            user_id=lister,
            user_email=self.login(lister),
            record_group_id=lister,
            ds=self.view(lister),
            listing=Listing(parent, self._seer_logins(item_id, owner_of(entry)), acl, place),
        )
        arrived = item_id in self.c._arrived_at_write or item_id in self.owed_arrivals
        self.c._arrived_at_write.discard(item_id)
        if update is None:
            return False
        self.batch.append((update.record, update.new_permissions or []))
        self.reached.add(item_id)
        self.placed[item_id] = parent_id = update.record.parent_external_record_id
        if arrived and (anchor := self._anchor(parent_id)) is not None:
            # New in this place, under a folder this walk did not write: whether that folder's stored grants still hold
            # is known only once the run has read it (``unplace_under``).
            self.arrivals[item_id] = (entry, lister, anchor)
        else:
            self.arrivals.pop(item_id, None)
        if isinstance(parent, str):
            self.place_unknown.discard(item_id)
        if len(self.batch) >= self.c.batch_size:
            await self._flush()
        return True

    async def unplace_under(self, unvouched: set[str]) -> list[str]:
        """The items this walk wrote in a new place under a folder in ``unvouched`` (stored folders whose grants the run
        could not vouch for, kept as stored), written again at the top: under that folder they would take on grants Box
        may have removed. Every stored folder above the first one this walk did not write counts, however far up: a
        folder in between that the run wrote passes on what is above it. What is stored under such a folder keeps its
        place there until a read of it succeeds. Only the topmost such item moves; what is under it goes with it. A
        failed lookup of a stored folder counts as one the run cannot vouch for. The ids written."""
        parents: dict[str, Optional[str]] = {}

        async def under_unvouched(folder_id: Optional[str]) -> bool:
            seen: set[str] = set()
            while folder_id and folder_id not in seen:
                if folder_id in unvouched:
                    return True
                seen.add(folder_id)
                if folder_id in self.placed:
                    parents[folder_id] = self.placed[folder_id]
                elif folder_id not in parents:
                    try:
                        stored = await self.c.data_entities_processor.get_record_by_external_id(
                            self.c.connector_id, folder_id, raise_on_error=True,
                        )
                    except Exception as e:
                        error_class.log_skipped_failure(self.c.logger, "box.walk.anchor_lookup_failed", e, include_error_text=False)
                        return True
                    parents[folder_id] = stored.parent_external_record_id if stored is not None else None
                folder_id = parents[folder_id]
            return False

        moved: list[str] = []
        self.unplace_failed = set()
        # Taken before any write: an arrival written at the top is no longer one, and what is under it must still see it.
        arrivals = dict(self.arrivals)
        for item_id, (entry, lister, anchor) in arrivals.items():
            if item_id not in self.placed or self.placed[item_id] in arrivals or not await under_unvouched(anchor):
                continue
            self.unplace_failed.add(item_id)
            if await self._write(entry, None, lister, acl=None):
                moved.append(item_id)
            else:
                self.unplace_failed.discard(item_id)
        await self._flush()
        # A failed flush takes what it held out of ``placed``.
        moved = [i for i in moved if i in self.placed]
        self.unplace_failed.difference_update(moved)
        return moved

    def _anchor(self, parent_id: Optional[str]) -> Optional[str]:
        """The first folder above ``parent_id`` (itself included) that this walk did not write: the stored folder whose
        grants reach an item written under ``parent_id``. None when the walk wrote the whole way to the top."""
        seen: set[str] = set()
        while parent_id and parent_id in self.placed and parent_id not in seen:
            seen.add(parent_id)
            parent_id = self.placed[parent_id]
        return parent_id or None

    async def _flush(self) -> None:
        if not self.batch:
            return
        batch, self.batch = self.batch, []
        # One person's root, read in an ordinary sync: once its records are stored nothing reads them again, so the end
        # dates of their shares are kept first. A full walk keeps its own at its checkpoints and its end, and is made again
        # until they are kept.
        expiries = self.c._expiries if self._one_root else None
        try:
            if expiries is not None:
                with expiries.records_unwritten():
                    if not await expiries.flush():
                        raise RuntimeError("the end dates of these records' shares could not be kept")
            await self.c.data_entities_processor.on_new_records(batch)
            if expiries is not None:
                # The shares a full key has no room for, granted by that write. One not taken is tried again by the next flush.
                await expiries.flush()
        except Exception as e:
            error_class.log_failure(self.c.logger, "box.walk.write_failed", e, include_error_text=False, records=len(batch))
            self.c._mark_read_incomplete(e)
            self._root_failed = True
            for record, _ in batch:
                self.reached.discard(record.external_record_id)
                self.visited.discard(record.external_record_id)
                self.placed.pop(record.external_record_id, None)
