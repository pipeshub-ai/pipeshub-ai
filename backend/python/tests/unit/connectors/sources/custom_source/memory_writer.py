"""An in-memory stand-in for the writer: it reads facts, asks the rules, and saves exactly what they answer.

It holds no rule of its own about versions, access or deletes. The background jobs (a long list, a large move, a
delete with things below it) are here too, one step at a time, so that a test can look at who can read between two
steps, and can write something else in the middle.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from app.connectors.sources.custom_source import rules
from app.connectors.sources.custom_source.model import (
    UNSET,
    Access,
    AccessChange,
    Body,
    Change,
    Content,
    Decision,
    DeleteTarget,
    Facts,
    Grant,
    LedgerRow,
    ListRef,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

NOW = 1_800_000_000_000
ORG, CONNECTOR = "org-1", "conn-1"
Key = tuple[str, str]


def user(email: str) -> Grant:
    return Grant("user", email=email)


def group(id_: str) -> Grant:
    return Grant("group", id=id_)


EVERYONE = Grant("org")


def access(version: int, inherit: str = "none", *grants: Grant, combine: str = "any") -> Access:
    return Access(version=version, inherit_from=inherit, combine=combine, grants=tuple(grants))


def text(value: str) -> Body:
    return Body("text", mime_type="text/plain", data=value)


@dataclass
class Links:
    """What the graph would hold for one entry."""

    title: object = None
    body: object = None
    container: str | None = None
    parent: str | None = None
    follows: Key | None = None
    combine: str = "any"
    grants: frozenset[Grant] = frozenset()


class MemoryWriter:
    def __init__(self, **capabilities: object) -> None:
        self.rows: dict[Key, LedgerRow] = {}
        self.links: dict[Key, Links] = {}
        self.targets: dict[Key, frozenset[Grant]] = {}  # the list file each list job works towards
        self.lists: dict[str, tuple[Grant, ...]] = {}
        self.capabilities = {
            "groups_supported": True,
            "org_grants_supported": True,
            "org_grants_allowed": True,
            "paused": False,
            **capabilities,
        }
        self.round = 0
        self.left: set[Key] = set()  # what the last full sync could not close
        self.sessions: dict[str, int] = {}
        self.accounts: dict[str, str] = {}
        self.released: set[str] = set()
        self.remove_first = True
        self.jobs_run = True  # False: as the writer is now, which refuses whatever needs a job and saves nothing of it
        self.now = NOW

    # -- requests ----------------------------------------------------------------------------------------------------

    def push(self, change: Change) -> Decision:
        key = (change.entity, change.external_id)
        decision = rules.decide(self._claim(key), change, self.facts(change), self.now)
        self._save(key, decision, change)
        return decision

    def change(self, change: AccessChange) -> Decision:
        key = (change.entity, change.external_id)
        stored = self.links[key].grants if key in self.links else frozenset()
        facts = self.facts(Change(change.entity, change.external_id))
        facts = replace(facts, undefined_groups=self._undefined(change.add))
        decision = rules.decide_access_change(self._claim(key), change, stored, self.now, facts)
        self._save(key, decision, None)
        return decision

    def delete(self, entity: str, id_: str, version: int, cascade: bool = False) -> Decision:
        target, key = DeleteTarget(entity, id_, version, cascade), (entity, id_)
        if not self.jobs_run:
            first = rules.decide_delete(self._claim(key), target, self.now, self.facts(Change(*key)))
            while first.writes and first.writes.remove == "cascade" and (under := self.below(key)):
                child = min(k for k in under if not self.children(k))  # the deepest first, all in the one transaction
                row = self.rows[child]
                above = max(version, row.version or 0, (row.delete_version or 0) + 1)
                assert self._delete(DeleteTarget(*child, above)).error is None
        return self._delete(target)

    def _delete(self, target: DeleteTarget) -> Decision:
        key = (target.entity, target.external_id)
        decision = rules.decide_delete(self._claim(key), target, self.now, self.facts(Change(*key)))
        self._save(key, decision, None)
        if decision.writes and decision.writes.remove == "close" and decision.writes.needs_job and not self.jobs_run:
            self.left.add(key)  # there is no job for it: the writer refuses, and the full sync counts it as left
        elif decision.writes and decision.writes.remove == "close":
            # The row and what is filed under it stay; nobody reads through it.
            links = self.links.setdefault(key, Links())
            links.grants, links.follows = frozenset(), None
        elif decision.writes and decision.writes.remove and not decision.writes.needs_job:
            self._gone(key)
        return decision

    def sweep(self, session: str) -> set[Key]:
        gone, self.left = set(), set()
        order = ("item", "container", "group")
        changed = True
        while changed:  # a container closed for what it held may be empty on the next pass
            changed = False
            for key in sorted(self.rows, key=lambda k: (order.index(k[0]), k)):
                decision = self._delete(DeleteTarget(*key, sweep_round=self.sessions[session]))
                writes = decision.writes
                if writes and writes.remove and not (writes.remove == "close" and writes.needs_job and not self.jobs_run):
                    self.left.discard(key)  # empty by now: it went the ordinary way
                    gone.add(key)
                    changed = True
        return gone

    def open_sync(self, name: str) -> None:
        self.round += 1
        self.sessions[name] = self.round

    # -- what the rules are told -------------------------------------------------------------------------------------

    def _claim(self, key: Key) -> LedgerRow:
        return self.rows.get(key) or LedgerRow(ORG, CONNECTOR, rules.internal_id(ORG, CONNECTOR, *key), *key)

    def state(self, entity: str, id_: str | None) -> str | None:
        row = self.rows.get((entity, id_)) if id_ is not None else None
        return row.state if row else None

    def _undefined(self, grants: object) -> frozenset[str]:
        gone = (None, "undefined", "deleted", "swept")
        return frozenset(g.id for g in grants if g.type == "group" and self.state("group", g.id) in gone)

    def facts(self, change: Change) -> Facts:
        entity, key = change.entity, (change.entity, change.external_id)
        now = self.links.get(key) if self.state(*key) == "live" else None
        placed = self.place(key) if now else (None, None)
        container = placed[0] if change.container is UNSET else change.container
        parent = placed[1] if change.parent is UNSET else change.parent
        above, at, cycle = 0, parent, parent is not None and parent == key[1]
        while at is not None and not cycle and above <= 60:
            above += 1
            cycle = at == key[1]
            at = self.place((entity, at))[1] if self.state(entity, at) == "live" else None
        named = change.access.grants if isinstance(change.access, Access) else ()
        parent_live = entity == "item" and self.state("item", parent) == "live"
        return Facts(
            container_state=self.state("container", container),
            parent_state=self.state(entity, parent),
            parent_container=self.place(("item", parent))[0] if parent_live else None,
            parent_cycle=cycle,
            depth=above + self._height(key),
            below=len(self.below(key)),
            has_children=bool(self.children(key)),
            has_items=any(child[0] == "item" for child in self.children(key)),
            stored_grants=now.grants if now else frozenset(),
            stored_inherit_from=self._followed(key, now),
            removing_lists=len(self.removing()) if self.remove_first else 0,
            removals_left=len(self.removing()),
            source_uses_all=self.uses_all(),
            deleting_below=self.remove_first and self.deleting_below(key),
            deleting_above=self.remove_first and self._under_a_delete(entity, container, parent),
            undefined_groups=self._undefined(named),
            round=self.round,
            session_round=self.sessions.get(change.session),
            **self.capabilities,
        )

    @staticmethod
    def _followed(key: Key, links: Links | None) -> str:
        if links is None or links.follows is None:
            return "none"
        return "container" if key[0] == "item" and links.follows[0] == "container" else "parent"

    def place(self, key: Key) -> tuple[str | None, str | None]:
        """Where an entry is, or is on its way to."""
        row, links = self.rows.get(key), self.links.get(key)
        if row and (row.pending_container or row.pending_parent):
            return row.pending_container, row.pending_parent
        return (links.container, links.parent) if links else (None, None)

    def uses_all(self) -> bool:
        return any(
            "all" in (row.combine, self.links[key].combine) for key, row in self.rows.items() if row.state == "live"
        )

    def _height(self, key: Key) -> int:
        same = [c for c in self.children(key) if c[0] == key[0]]
        return 1 + max(map(self._height, same)) if same else 0

    def children(self, key: Key) -> list[Key]:
        found = []
        for other in self.links:
            if other == key or other[0] == "group" or self.state(*other) != "live":
                continue
            container, parent = self.place(other)
            inside = key[0] == "container" and other[0] == "item" and container == key[1]
            if inside or (other[0] == key[0] and parent == key[1]):
                found.append(other)
        return found

    def below(self, key: Key) -> set[Key]:
        found: set[Key] = set()
        todo = [key]
        while todo:
            fresh = [c for c in self.children(todo.pop()) if c not in found]
            found.update(fresh)
            todo += fresh
        return found

    # -- saving ------------------------------------------------------------------------------------------------------

    def _save(self, key: Key, decision: Decision, change: Change | None) -> None:
        writes = decision.writes
        if writes is None or (writes.remove == "close" and writes.needs_job and not self.jobs_run):
            return
        assert self.jobs_run or not writes.needs_job, f"{key} needs a job, and there are none"
        container, parent = self.place(key)
        self.rows[key] = writes.row
        links = self.links.setdefault(key, Links())
        if change is not None and writes.content:
            content = change.content
            if content not in (UNSET, None):
                links.title = links.title if content.title is UNSET else content.title
                links.body = links.body if content.body is UNSET else content.body
            container = container if change.container is UNSET else change.container
            parent = parent if change.parent is UNSET else change.parent
            pending = writes.row.pending_container or writes.row.pending_parent
            links.container, links.parent = (None, None) if pending else (container, parent)
            if parent is not None:
                self._stand_in((key[0], parent))
        if writes.cut_children:
            seen_in = container if change is None or change.container is UNSET else change.container
            for child, theirs in self.links.items():
                if theirs.follows == key and key[0] == child[0] == "item" and self.place(child)[0] != seen_in:
                    self._lose_parent(child)
        if writes.access is not None:
            write = writes.access
            if write.inherit_from is not None:
                self._follow(key, write.inherit_from)
            links.combine = write.combine
            if write.grants is not None:
                links.grants = frozenset(write.grants)
            links.grants = (links.grants - frozenset(write.remove or ())) | frozenset(write.add or ())
            for grant in links.grants:
                if grant.type == "group":
                    self._stand_in(("group", grant.id))
        file = change.access.list_ref if change is not None and isinstance(change.access, Access) else None
        if file and change.mode == "apply" and decision.access == "applied" and not writes.row.list_job:
            missing = set(self.lists[file.ref]) - links.grants - {EVERYONE}
            assert not missing, "the list file is said to be applied, and no job writes it"
        # An old list that comes with a large move is not the one a running job works on.
        if writes.needs_job and decision.access == "applying" and change is not None:
            wanted = self.lists[change.access.list_ref.ref] if change.access.list_ref else change.access.grants
            self.targets[key] = frozenset(replace(g, email=g.email and rules.lower_address(g.email)) for g in wanted)

    def _lose_parent(self, child: Key) -> None:
        self.links[child].follows = None
        self.rows[child] = replace(self.rows[child], access_state="unresolved", last_error="parent_not_defined")

    def _follow(self, key: Key, inherit: str) -> None:
        links = self.links[key]
        links.follows = {"none": None, "container": ("container", links.container), "parent": (key[0], links.parent)}[
            inherit
        ]

    def _stand_in(self, key: Key) -> None:
        self.rows.setdefault(key, self._claim(key))

    def _digests(self, key: Key) -> dict[str, str]:
        """What was stored when it went, so that the same list is known again when it comes back."""
        row = self.rows[key]
        if row.access_digest or row.adds_due or row.access_state == "unresolved":
            return {}  # what is linked is not the whole list
        stored = Access(row.access_version, row.inherit_from, row.combine, tuple(self.links[key].grants))
        found = rules.digests(Change(*key, access=stored))
        return {"access_digest": found.access, "list_digest": found.list}

    def _gone(self, key: Key, version: int = 0) -> None:
        """The entry is not there any more, and whoever inherited from it does so no longer."""
        row = self.rows[key]
        known = self._digests(key) if row.state == "live" else {}
        self.rows[key] = replace(
            row,
            state="deleted" if row.swept_round is None else "swept",
            list_job=None,
            job_target=None,
            pending_container=None,
            pending_parent=None,
            container=None,
            parent=None,
            delete_version=max(version, row.delete_version or 0),
            **known,
        )
        self.targets.pop(key, None)
        links = self.links.setdefault(key, Links())
        links.grants, links.follows = frozenset(), None
        for child, theirs in self.links.items():
            if theirs.follows == key:
                self._lose_parent(child)

    # -- background jobs ---------------------------------------------------------------------------------------------

    def give_list(self, name: str, grants: Iterable[Grant]) -> ListRef:
        self.lists[name] = tuple(grants)
        kinds = {grant.type for grant in self.lists[name]}
        digest, count = rules.list_digest(self.lists[name]), len(self.lists[name])
        return ListRef(name, digest, count, has_groups="group" in kinds, has_org="org" in kinds)

    def removing(self) -> set[Key]:
        """Entries with a list that still has somebody to take off."""
        return {key for key, row in self.rows.items() if row.list_job == "removing"}

    def deleting_below(self, key: Key) -> bool:
        """An unfinished delete under this entry; for a group, which may be named anywhere, one in the whole source."""
        roots = [root for root, row in self.rows.items() if row.state == "deleting"]
        return bool(roots) if key[0] == "group" else any(key in self._above(root) for root in roots)

    def _under_a_delete(self, entity: str, container: str | None, parent: str | None) -> bool:
        """Whether this place lies under an unfinished delete."""
        over = {("container", container)} if entity == "item" and container else set()
        over |= {(entity, parent)} if parent else set()
        return any(self.state(*k) == "deleting" for k in over.union(*map(self._above, over)))

    def _above(self, key: Key) -> set[Key]:
        found: set[Key] = set()
        todo = [key]
        while todo:
            entity, id_ = todo.pop()
            container, parent = self.place((entity, id_))
            over = [("container", container)] if entity == "item" and container else []
            over += [(entity, parent)] if parent else []
            todo += [k for k in over if k not in found]
            found.update(over)
        return found

    @property
    def jobs(self) -> set[Key]:
        """Whatever a row says is still to be done."""
        return {
            key
            for key, row in self.rows.items()
            if row.list_job or row.state == "deleting" or row.pending_container or row.pending_parent
        }

    def job_step(self, key: Key, batch: int = 1) -> bool:
        """One transaction of the entry's job. False when it has to wait or there is nothing to do."""
        row = self.rows[key]
        if row.state == "deleting":
            return self._delete_step(key, batch)
        if row.list_job and self._list_step(key, batch):
            return True
        row = self.rows[key]
        return bool(row.pending_container or row.pending_parent) and self._move_step(key)

    def _waits(self, key: Key) -> bool:
        """Whether this entry may not inherit from more than it does now."""
        if self.remove_first and self._below_a_delete(key):
            return True
        return rules.additions_must_wait(key[0], self.links[key].combine, (), self.facts(Change(*key)), wider=True)

    def _below_a_delete(self, key: Key) -> bool:
        """A list approved before the delete gives nothing more: the delete is about to take it all."""
        return any(self.state(*above) == "deleting" for above in self._above(key))

    def _list_step(self, key: Key, batch: int) -> bool:
        row, links = self.rows[key], self.links[key]
        assert key in self.targets, f"nobody works on the list of {key}"
        target = self.targets[key]
        assert row.list_digest in ("", rules.list_digest(target)), f"{key} names another list than its job has"
        if not self.capabilities["org_grants_allowed"]:
            target -= {EVERYONE}
        take, give = links.grants - target, target - links.grants
        first = lambda grants: frozenset(sorted(grants, key=repr)[:batch])  # noqa: E731
        if row.list_job == "checking":
            self._list_done(key, compared=not take and not give)
        elif not self.remove_first and give and row.access_digest:
            links.grants |= first(give)
        elif take:
            links.grants -= first(take)
        elif not row.access_digest:
            self._list_done(key)  # a pass that only took away: nobody has approved the additions yet
        elif row.list_job == "removing":
            self.rows[key] = replace(row, list_job="adding")
        elif give:
            facts = self.facts(Change(*key))
            allowed = {g for g in give if not rules.additions_must_wait(key[0], links.combine, [g], facts)}
            if not allowed or (self.remove_first and self._below_a_delete(key)):
                return False
            links.grants |= first(allowed)
        elif self._waits(key) and (row.pending_inherit_from or row.pending_combine):
            return False
        else:
            self._list_done(key)
        for grant in links.grants:
            if grant.type == "group":
                self._stand_in(("group", grant.id))
        return True

    def _list_done(self, key: Key, compared: bool | None = None) -> None:
        row, links = self.rows[key], self.links[key]
        done = replace(row, list_job=None, job_target=None)
        if compared:
            # Of the file, not of the links: an org grant that is switched off is in the one and not in the other.
            named = Access(row.access_version, row.inherit_from, row.combine, tuple(self.targets[key]))
            found = rules.digests(Change(*key, access=named))
            done = replace(done, access_digest=found.access, list_digest=found.list)
        elif compared is None:
            done = replace(done, grant_count=len(links.grants))
            if row.access_digest and (row.pending_inherit_from or row.pending_combine):
                done = replace(
                    done,
                    inherit_from=row.pending_inherit_from or row.inherit_from,
                    combine=row.pending_combine or row.combine,
                    pending_inherit_from=None,
                    pending_combine=None,
                )
                links.combine = done.combine
        self.rows[key] = done
        if row.pending_inherit_from and not done.pending_inherit_from:
            self._link_as_the_row_says(key)
        del self.targets[key]

    def _link_as_the_row_says(self, key: Key) -> None:
        row, links = self.rows[key], self.links[key]
        above = {"none": None, "container": ("container", links.container), "parent": (key[0], links.parent)}[
            row.inherit_from
        ]
        if above and above[1] is None:
            return  # still on its way to another place; the move links it
        state = self.state(*above) if above else "live"
        there = state == "live" or (above[0] == "item" and state in (None, "undefined"))
        if above and above[0] == "item" and state == "live":
            there = self.place(above)[0] == links.container
        links.follows = above if there else None
        if not there:
            self.rows[key] = replace(row, access_state="unresolved", last_error="parent_missing")

    def _move_step(self, key: Key) -> bool:
        if self._waits(key):
            return False
        row, links = self.rows[key], self.links[key]
        assert links.follows is None, f"{key} still inherits while it is on its way"
        assert (links.container, links.parent) == (None, None), f"{key} is in two places"
        facts = self.facts(Change(*key))
        arrived = replace(row, pending_container=None, pending_parent=None)
        if facts.parent_cycle or facts.depth > rules.MAX_PARENTS[key[0]]:
            closed = {"content_digest": "", "adds_due": True, "access_state": "unresolved", "last_error": "too_deep"}
            self.rows[key] = replace(arrived, **closed)
            return True
        links.container, links.parent = row.pending_container, row.pending_parent
        self.rows[key] = replace(arrived, container=links.container, parent=links.parent)
        if not row.pending_inherit_from:
            self._link_as_the_row_says(key)
        return True

    def _stay(self, child: Key) -> None:
        """What was on its way here has nowhere to go, and is taken away with the rest."""
        links = self.links[child]
        links.container, links.parent = self.place(child)
        here = {"container": links.container, "parent": links.parent}
        self.rows[child] = replace(self.rows[child], pending_container=None, pending_parent=None, **here)

    def _delete_step(self, key: Key, batch: int) -> bool:
        """Access goes first, everywhere below; then the things themselves, the deepest first."""
        links, below = self.links[key], self.below(key)
        if open_ := {k for k in below if self.links[k].grants or self.links[k].follows or k in self.jobs}:
            for child in open_:
                # Not "ok" any more: what is moved out of here before its turn comes must get its access back.
                lost = {"access_state": "unresolved", "last_error": "removing", **self._digests(child)}
                ended = {"list_job": None, "job_target": None, "pending_inherit_from": None, "pending_combine": None}
                # A change to "any" that waited for this job is still what was last asked for, and with no
                # link left it gives nobody anything. A row left at "all" would hold back the next removal.
                ended["combine"] = self.rows[child].pending_combine or self.rows[child].combine
                self.rows[child] = replace(self.rows[child], **ended, **lost)
                self._stay(child)
                self.targets.pop(child, None)
                self.links[child].grants, self.links[child].follows = frozenset(), None
        elif below:
            leaf = min(k for k in below if not self.children(k))
            self._gone(leaf, self.rows[key].delete_version)
        elif links.grants:
            links.grants -= frozenset(sorted(links.grants, key=repr)[:batch])
        else:
            self._gone(key)
        return True

    def finish_jobs(self) -> None:
        for _ in range(10_000):
            if not [key for key in sorted(self.jobs) if self.job_step(key, batch=1_000)]:
                break
        self.check_jobs()

    def check_jobs(self) -> None:
        """A row that waits for a job that never ends would hold back the source for ever."""
        assert not self.jobs, f"jobs that never end: {[(key, self.rows[key]) for key in sorted(self.jobs)]}"

    # -- who can read ------------------------------------------------------------------------------------------------

    def _people(self, grants: frozenset[Grant]) -> set[str]:
        found: set[str] = set()
        for grant in grants:
            if grant.type == "org":
                found |= set(self.accounts.values())
            elif grant.type == "group":
                links = self.links.get(("group", grant.id))
                found |= self._people(links.grants) if links else set()
            elif grant.email in self.accounts and grant.email not in self.released:
                found.add(self.accounts[grant.email])
        return found

    def readers(self, entity: str, id_: str) -> set[str]:
        """Read from the links alone, as search does; the ledger is not asked."""
        links = self.links.get((entity, id_))
        if links is None or self.state(entity, id_) not in ("live", "deleting"):
            return set()
        listed = self._people(links.grants)
        above = self.readers(*links.follows) if links.follows else set()
        return listed & above if links.combine == "all" else listed | above

    def all_readers(self) -> dict[Key, frozenset[str]]:
        return {k: frozenset(self.readers(*k)) for k, r in self.rows.items() if k[0] != "group" and r.state == "live"}


def content(title: str = "t", body: str | None = None) -> Content:
    return Content(title=title, body=UNSET if body is None else text(body))
