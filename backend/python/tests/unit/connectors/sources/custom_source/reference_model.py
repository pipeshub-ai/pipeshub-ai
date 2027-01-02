"""A slow, obvious model of one custom source: what is stored, who can read it, and what each request must answer.

It is written from the behaviour the push API promises and imports nothing from the product, so a mistake in the
product's rules cannot repeat itself here. Everything is recomputed on every question; nothing is cached.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace


class _Unset:
    def __repr__(self) -> str:
        return "UNSET"


UNSET = _Unset()

Key = tuple[str, str]  # (entity, external id)
Grant = tuple[str, ...]  # ("user", address) | ("group", id) | ("org",)
MAX_PARENTS = {"item": 20, "container": 19}  # 20 levels of containers


@dataclass(frozen=True)
class Access:
    version: int
    inherit: str = "none"  # none | container | parent
    combine: str = "any"  # any | all
    grants: frozenset[Grant] = frozenset()

    @property
    def rule(self) -> tuple:
        return (self.inherit, self.combine, self.grants)


@dataclass(frozen=True)
class Push:
    entity: str
    id: str
    version: int = 0
    body: object = UNSET  # title and text together; UNSET: a change of permissions only
    kind: str | None = None
    container: object = UNSET
    parent: object = UNSET
    access: object = UNSET
    restore_of: int | None = None
    session: int | None = None  # round of the full sync the request names
    remove_only: bool = False
    listed: bool = False  # the list travels as a file and is applied in the background


@dataclass(frozen=True)
class Edit:
    """Add or remove some readers or members without sending the whole list."""

    entity: str
    id: str
    version: int
    base: int
    add: frozenset[Grant] = frozenset()
    remove: frozenset[Grant] = frozenset()


@dataclass(frozen=True)
class Answer:
    content: str | None = None
    access: str | None = None
    error: str | None = None  # "any": refused, with whatever code
    loose: bool = False  # "applied" and "unchanged" are both right
    warnings: frozenset = frozenset()  # the groups an access change names that are not there


@dataclass
class Node:
    state: str  # undefined | live | deleting | deleted | swept
    kind: str = ""
    version: int = 0
    body: object = None
    container: str | None = None
    parent: str | None = None
    access: Access = field(default_factory=lambda: Access(0))
    delete_version: int | None = None
    round: int = 0
    swept_round: int = 0
    # What exists right now, which lags behind `access` while something is missing or being removed.
    linked: frozenset[Grant] = frozenset()
    follows: Key | None = None
    linked_combine: str = "any"
    complete: bool = True  # False after a pass that only took away
    place_known: bool = True  # False after a pass that only took away saw another place
    list_known: bool = True  # False after an edit, until a whole list arrives
    last_edit: tuple | None = None
    edit_unsure: bool = False  # a push came after it, and a job may have found nothing to change
    moving: bool = False  # too much below it: the new place opens when a job has checked it
    closed: bool = False  # a full sync did not name it: nobody reads through it until it is sent again


class Source:
    def __init__(self, org_grants: bool = True) -> None:
        self.nodes: dict[Key, Node] = {}
        self.org_grants = org_grants
        self.round = 0
        self.removing: set[Key] = set()
        self.accounts: dict[str, str] = {}  # address -> the account that uses it now
        self.released: set[str] = set()  # addresses whose next holder nobody has confirmed

    # -- who can read ------------------------------------------------------------------------------------------------

    def members(self, group: str) -> set[str]:
        node = self.nodes.get(("group", group))
        if node is None or node.state != "live":
            return set()
        return self.people(node.linked)

    def people(self, grants: frozenset[Grant]) -> set[str]:
        found: set[str] = set()
        for grant in grants:
            if grant[0] == "org":
                found |= set(self.accounts.values())
            elif grant[0] == "group":
                found |= self.members(grant[1])
            elif grant[1] in self.accounts and grant[1] not in self.released:
                found.add(self.accounts[grant[1]])
        return found

    def readers(self, key: Key) -> set[str]:
        node = self.nodes.get(key)
        if node is None or node.state != "live":
            return set()
        listed = self.people(node.linked)
        above = self.readers(node.follows) if node.follows else set()
        return listed & above if node.linked_combine == "all" else listed | above

    def all_readers(self) -> dict[Key, frozenset[str]]:
        return {k: frozenset(self.readers(k)) for k, n in self.nodes.items() if k[0] != "group" and n.state == "live"}

    # -- places ------------------------------------------------------------------------------------------------------

    def live(self, entity: str, id_: str | None) -> bool:
        node = self.nodes.get((entity, id_)) if id_ is not None else None
        return node is not None and node.state == "live"

    def children(self, key: Key) -> list[Key]:
        entity, id_ = key
        found = []
        for other, node in self.nodes.items():
            if node.state != "live" or other[0] == "group":
                continue
            by_container = entity == "container" and other[0] == "item" and node.container == id_
            if by_container or (other[0] == entity and node.parent == id_):
                found.append(other)
        return found

    def below(self, key: Key) -> set[Key]:
        found: set[Key] = set()
        todo = [key]
        while todo:
            for child in self.children(todo.pop()):
                if child not in found:
                    found.add(child)
                    todo.append(child)
        return found

    def deleting_below(self, key: Key) -> bool:
        """What is about to go must not get a new reader from above. A group may be named anywhere."""
        going = {k for k, node in self.nodes.items() if node.state == "deleting"}
        todo, seen = set(going), set(going)
        while todo and key[0] != "group":
            entity, id_ = todo.pop()
            node = self.nodes[(entity, id_)]
            over = {(entity, node.parent)} if node.parent else set()
            over |= {("container", node.container)} if entity == "item" and node.container else set()
            if key in over:
                return True
            todo |= {k for k in over - seen if k in self.nodes}
            seen |= over
        return key[0] == "group" and bool(going)

    def deleting_above(self, key: Key, container: str | None, parent: str | None) -> bool:
        """What is about to go takes in nobody new, wherever under it the entry is or would be."""
        todo = [(key[0], parent)] if parent and key[0] != "group" else []
        todo += [("container", container)] if key[0] == "item" and container else []
        seen: set[Key] = set()
        while todo:
            at = todo.pop()
            node = self.nodes.get(at)
            if node is None or at in seen:
                continue
            seen.add(at)
            if node.state == "deleting":
                return True
            todo += [(at[0], node.parent)] if node.parent else []
            todo += [("container", node.container)] if at[0] == "item" and node.container else []
        return False

    def place_error(self, key: Key, container: str | None, parent: str | None) -> str | None:
        entity = key[0]
        if entity == "item" and container is not None and not self.live("container", container):
            return "container_not_found"
        if parent is None:
            return None
        if entity == "container" and not self.live("container", parent) and parent != key[1]:
            return "container_not_found"
        above, at = 0, parent
        while at is not None:
            if at == key[1]:
                return "parent_cycle"
            above += 1
            at = self.nodes[(entity, at)].parent if self.live(entity, at) else None
        if above + self.height(key) > MAX_PARENTS[entity]:
            return "too_deep"
        if entity == "item" and self.live("item", parent) and self.nodes[("item", parent)].container != container:
            return "parent_in_other_container"
        return None

    def height(self, key: Key) -> int:
        """Levels of the same kind of entity under `key`."""
        same = [c for c in self.children(key) if c[0] == key[0]]
        return 1 + max(map(self.height, same)) if same else 0

    # -- requests ----------------------------------------------------------------------------------------------------

    def push(self, p: Push) -> Answer:
        key = (p.entity, p.id)
        node = self.nodes.get(key)
        state = node.state if node else "undefined"
        if p.session is not None or node is not None:
            self._see(key)
            node = self.nodes[key]
        if state == "deleting":
            return Answer(loose=True) if p.remove_only else Answer(error="entity_deleting")
        if state in ("deleted", "swept"):
            # A deleted group's id is used up: the grants made to it are still there.
            if p.entity == "group" and not p.remove_only:
                return Answer(error="group_id_retired")
            return self._bring_back(key, node, p)
        if state == "undefined":
            if p.remove_only:
                return Answer(loose=True)
            if p.access is UNSET:
                return Answer(error="access_required")
            if p.body is UNSET:
                return Answer(error="any")
            return self._write(key, p, "applied", "applied")

        if p.kind is not None and p.kind != node.kind:
            return Answer(error="kind_conflict")
        if p.remove_only:
            return self._take_away(key, node, p)
        container = node.container if p.container is UNSET else p.container
        parent = node.parent if p.parent is UNSET else p.parent
        content = access = None
        if p.body is not UNSET:
            same = (p.body, container, parent) == (node.body, node.container, node.parent)
            content = _compare(same, p.version, node.version)
            if not node.place_known and p.parent is not UNSET:  # nothing whole to compare with, so its age decides
                content = "stale" if p.version < node.version else "applied"
        if p.access is not UNSET:
            access = _compare(p.access.rule == node.access.rule, p.access.version, node.access.version)
            if access == "conflict" and not node.complete:
                access = "applied"
            if access == "unchanged" and p.access.version < node.access.version and not (
                node.complete and node.list_known
            ):
                access = "stale"  # there is no whole list to compare it with, so its age decides
        if node.closed and p.access is not UNSET:
            # Nothing is stored, so only the age of the list counts: the same version is written again.
            if p.access.version < node.access.version:
                access = "stale"
            else:
                access = "unchanged" if p.access.rule == node.access.rule else "applied"
        if "conflict" in (content, access):
            error = "version_conflict" if content == "conflict" else "access_conflict"
            return Answer("conflict", "conflict", error)
        if content == "stale":
            named = p.parent is not UNSET and p.parent == node.parent
            if p.entity == "item":
                named = named and p.container is not UNSET and p.container == node.container
            # An unchanged list with something still missing is applied again, so it needs the right place too.
            above_gone = node.access.inherit != "none" and node.follows is None
            missing = access == "unchanged" and (above_gone or node.linked != node.access.grants)
            if (access == "applied" or missing) and not named:
                return Answer("stale", "conflict", "access_conflict")
            if access == "applied" or missing:
                p = replace(p, body=UNSET)
            else:
                if access == "unchanged" and p.access.version > node.access.version:  # the higher version is remembered
                    node.access, node.list_known = p.access, node.list_known or node.complete
                return Answer("stale", access, "stale_version")
        return self._write(key, p, content, access)

    def _bring_back(self, key: Key, node: Node, p: Push) -> Answer:
        by_name = p.restore_of is not None and p.restore_of == node.delete_version
        if p.remove_only:
            return Answer(loose=True)
        by_sync = False
        if node.state == "swept" and p.access is not UNSET and p.body is not UNSET:
            seen_again = p.session is not None and p.session > node.swept_round
            not_older = p.version >= node.version and p.access.version >= node.access.version
            by_sync = (seen_again and not_older) or p.version > node.version
        if node.state == "swept" and p.body is not UNSET and p.version > node.version:
            by_sync = True
        if not by_name and not by_sync:
            return Answer(error="item_deleted")
        if p.access is UNSET or p.body is UNSET:
            return Answer(error="restore_incomplete")
        if (p.access.rule != node.access.rule or not node.complete) and p.access.version <= node.access.version:
            same = p.access.version == node.access.version
            if same and not node.complete:  # there was no whole list to disagree with
                return self._write(key, p, "applied", "applied")
            return Answer(error="access_conflict" if same else "stale_access_version")
        return self._write(key, p, "applied", "applied")

    def _write(self, key: Key, p: Push, content: str | None, access: str | None) -> Answer:
        old = self.nodes.get(key) or Node("undefined")
        wanted = p.access if access in ("applied", "unchanged") else old.access
        container = old.container if p.body is UNSET or p.container is UNSET else p.container
        parent = old.parent if p.body is UNSET or p.parent is UNSET else p.parent
        if (container, parent) != (old.container, old.parent) or old.state != "live":
            if p.access is UNSET:
                return Answer(error="access_required")
            error = self.place_error(key, container, parent)
            if error:
                return Answer(error=error)
        names_place = p.body is not UNSET and (p.container is not UNSET or p.parent is not UNSET)
        within = container if key[0] == "item" else parent if key[0] == "container" else None
        if names_place and "applied" in (content, access) and within and not self.live("container", within):
            return Answer(error="container_not_found")
        elsewhere = "parent_in_other_container"
        if names_place and "applied" in (content, access) and self.place_error(key, container, parent) == elsewhere:
            return Answer(error=elsewhere)
        listed = access in ("applied", "unchanged")
        if (listed or p.parent is not UNSET) and wanted.inherit == "parent" and parent is None:
            return Answer(error="invalid_entry")
        if listed and wanted.inherit == "none" and wanted.combine == "all":
            return Answer(error="invalid_entry")

        grants = frozenset(g for g in wanted.grants if g[0] != "org" or self.org_grants)
        above = {"none": None, "container": ("container", container), "parent": (key[0], parent)}[wanted.inherit]
        above_missing = above is not None and self._cannot_follow(key, container, above)
        follows = None if above_missing else above
        if old.state == "live" and not listed:  # no list was taken, so none is written
            grants = old.linked
            if old.closed or (access == "stale" and (container, parent) == (old.container, old.parent)):
                follows = old.follows
        if self.removing and self._gives_new_access(key, old, p, content, grants, follows, wanted):
            return Answer(error="access_applying")
        for grant in grants:
            if grant[0] == "group":
                self.nodes.setdefault(("group", grant[1]), Node("undefined"))
        if parent is not None:
            self.nodes.setdefault((key[0], parent), Node("undefined"))

        repaired = old.state == "live" and (old.linked, old.follows, old.linked_combine) != (
            grants,
            follows,
            wanted.combine,
        )
        self.nodes[key] = Node(
            state="live",
            kind=p.kind or old.kind or key[0],
            version=max(old.version, p.version) if p.body is not UNSET and content != "stale" else old.version,
            body=old.body if p.body is UNSET else p.body,
            container=container,
            parent=parent,
            access=replace(wanted, version=max(old.access.version, wanted.version)),
            delete_version=old.delete_version,
            round=old.round,
            swept_round=old.swept_round,
            linked=grants,
            follows=follows,
            linked_combine=wanted.combine,
            place_known=old.place_known or (content in ("applied", "unchanged") and p.parent is not UNSET),
            complete=old.complete or access in ("applied", "unchanged"),
            list_known=old.list_known or access in ("applied", "unchanged"),
            last_edit=None if access == "applied" else old.last_edit,
            edit_unsure=old.edit_unsure,
            closed=old.closed and not listed,
        )
        error = None
        if content == "stale" or access == "stale":
            error = "stale_version" if content == "stale" else "stale_access_version"
        elif p.access is not UNSET and grants != wanted.grants:
            error = "org_grant_not_allowed"
        self._place_changed(key)
        return Answer(content, access, error, loose=not (old.complete and old.list_known) or repaired)

    def _cannot_follow(self, key: Key, container: str | None, above: Key) -> bool:
        """A parent that never arrived can be followed: it is a stand-in nobody can read until it is there."""
        node = self.nodes.get(above)
        if node is None or node.state == "undefined":
            return False
        elsewhere = key[0] == "item" and above[0] == "item" and node.container != container
        return node.state != "live" or elsewhere

    def _place_changed(self, key: Key) -> None:
        for other, node in self.nodes.items():
            if node.follows == key and self._cannot_follow(other, node.container, key):
                node.follows = None

    def _take_away(self, key: Key, node: Node, p: Push) -> Answer:
        """Nothing new is given: only what is no longer listed goes."""
        if p.access is UNSET or p.access.version < node.access.version:
            return Answer(loose=True)
        container = node.container if p.container is UNSET else p.container
        parent = node.parent if p.parent is UNSET else p.parent
        above = {"none": None, "container": ("container", container), "parent": (key[0], parent)}[p.access.inherit]
        moved = (container, parent) != (node.container, node.parent)
        if p.access.rule == node.access.rule and node.complete and not moved:
            node.access = p.access  # nothing to take away, and the higher version is remembered
            node.list_known = True  # also after an edit: this is the whole list, and it is what is stored
            return Answer(loose=True)
        if key[0] == "item" and container != node.container:
            for child in self.nodes.values():  # those that still name the old container
                if child.follows == key and child.container != container:
                    child.follows = None
        node.linked &= p.access.grants
        node.follows = node.follows if node.follows == above and not moved else None
        node.linked_combine = "all" if "all" in (p.access.combine, node.linked_combine) else "any"
        if node.moving and moved:  # it had left its old place already, and does not go to the new one
            node.container = node.parent = None
        # What it was accepted with stays the wish, also while the place above is missing or the move is on its way.
        goes_on = not moved and p.access.inherit == node.access.inherit
        inherit = p.access.inherit if node.follows or goes_on else "none"
        node.access = Access(p.access.version, inherit, node.linked_combine, node.linked)
        # What is left may be exactly what the source lists; otherwise something is still to be added.
        node.complete = not moved and node.access.rule == p.access.rule
        node.list_known = node.list_known or node.complete
        node.place_known = node.place_known and not moved
        return Answer(loose=True)

    def _gives_new_access(
        self,
        key: Key,
        old: Node,
        p: Push,
        content: str | None,
        grants: frozenset[Grant],
        follows: Key | None,
        wanted: Access,
    ) -> bool:
        if key[0] == "group":
            return False
        if old.state != "live" or content == "applied":
            return True
        whole = old.complete and old.list_known
        if p.listed and (p.access.grants != old.access.grants or not whole):
            return False  # the job takes away first, and only then opens anything
        new_groups = {g for g in grants - old.linked if g[0] in ("group", "org")}
        wider_place = follows is not None and follows != old.follows
        return bool(new_groups) or wider_place or (old.linked_combine == "all" and wanted.combine == "any")

    def _not_there(self, grants: frozenset[Grant]) -> frozenset[str]:
        gone = ("undefined", "deleted", "swept")
        return frozenset(
            g[1] for g in grants if g[0] == "group" and getattr(self.nodes.get(("group", g[1])), "state", "undefined") in gone)

    def edit(self, e: Edit) -> Answer:
        key = (e.entity, e.id)
        node = self.nodes.get(key)
        if node is None or node.state != "live":
            return Answer(error="not_live")
        if node.last_edit == (e.version, e.base, e.add, e.remove) and e.version == node.access.version:
            return Answer(access="unchanged", loose=node.edit_unsure, warnings=self._not_there(e.add))
        if e.base != node.access.version:
            return Answer(access="conflict", error="base_version_mismatch")
        if key in self.removing:
            return Answer(error="access_applying")
        if e.add and node.closed:
            return Answer(error="base_version_mismatch")
        if not e.remove <= node.linked:
            return Answer(error="nothing_to_remove")
        if self.removing and any(g[0] in ("group", "org") for g in e.add - node.linked):
            return Answer(error="access_applying")
        warnings = self._not_there(e.add)
        for grant in e.add:
            if grant[0] == "group":
                self.nodes.setdefault(("group", grant[1]), Node("undefined"))
        grants = (node.access.grants - e.remove) | e.add
        node.access = replace(node.access, version=e.version, grants=grants)
        node.linked = (node.linked - e.remove) | e.add
        node.last_edit = (e.version, e.base, e.add, e.remove)
        node.edit_unsure = False
        node.list_known = False
        return Answer(access="applied", warnings=warnings)

    def uses_all(self) -> bool:
        return any(n.state == "live" and "all" in (n.access.combine, n.linked_combine) for n in self.nodes.values())

    def may_wait(self, key: Key, new: frozenset[Grant], combine: str, uses_all: bool = False) -> bool:
        """While somebody is being removed, new members and new groups wait. A named person waits only where a list
        that must *both* be met, here or below, could let in somebody who has not been removed yet."""
        if any(grant[0] != "user" for grant in new):
            return True
        return bool(new) and (key[0] == "group" or combine == "all" or ((uses_all or self.uses_all()) and bool(self.below(key))))

    def delete(self, entity: str, id_: str, version: int, cascade: bool = False, slowly: bool = False) -> str:
        """The result, or the code of the refusal. `slowly`: the product says that a job does it, step by step."""
        key = (entity, id_)
        node = self.nodes.get(key)
        if (node is None or node.state == "undefined") and not (cascade and self.children(key)):
            old_round = node.round if node else 0
            self.nodes[key] = Node("deleted", delete_version=version, round=old_round)
            self._parent_went(key)
            return "applied"
        if node.state in ("deleting", "deleted", "swept"):
            node.delete_version = max(version, node.delete_version if node.delete_version is not None else version)
            if node.state == "swept":
                node.state = "deleted"
            return "applying" if node.state == "deleting" else "unchanged"
        if node is None:
            node = self.nodes[key] = Node("undefined")
        if node.delete_version is not None and version <= node.delete_version:
            return "conflict"
        if version < max(node.version, node.access.version if entity == "group" else 0):
            return "stale"
        if entity != "group" and self.children(key) and not cascade:
            return "has_children"
        if slowly:
            node.state, node.delete_version = "deleting", version
            return "applied"
        for gone in [*self.below(key), key] if entity != "group" else [key]:
            self._remove(gone, "deleted", version)
        return "applied"

    def step_of_a_delete(self, key: Key, state: str, version: int) -> None:
        """The job has taken this one away. It must be the thing being deleted, or below it."""
        node = self.nodes[key]
        if node.state != "deleting":
            roots = [k for k, n in self.nodes.items() if n.state == "deleting" and key in self.below(k)]
            assert roots, f"{key} is gone, and nobody asked for it"
            allowed = {self.nodes[root].delete_version for root in roots}
            assert version in allowed or version == node.delete_version, f"{key} was deleted as {version}"
            self._remove(key, state, version)
        else:
            self._remove(key, state, node.delete_version)

    def arrived(self, key: Key) -> None:
        """A large move is done: the new place counts as it is now, not as it was when the move was sent."""
        node = self.nodes[key]
        node.moving = False
        above = {"none": None, "container": ("container", node.container), "parent": (key[0], node.parent)}[
            node.access.inherit
        ]
        node.follows = None if above is None or self._cannot_follow(key, node.container, above) else above

    def _remove(self, key: Key, state: str, version: int) -> None:
        node = self.nodes[key]
        node.state = state
        node.delete_version = max(version, node.delete_version if node.delete_version is not None else version)
        node.linked = frozenset()
        node.follows = None
        self._parent_went(key)

    def _parent_went(self, key: Key) -> None:
        for node in self.nodes.values():
            if node.follows == key:
                node.follows = None

    # -- full syncs --------------------------------------------------------------------------------------------------

    def open_sync(self) -> int:
        self.round += 1
        return self.round

    def _see(self, key: Key) -> None:
        self.nodes.setdefault(key, Node("undefined")).round = self.round

    def unseen(self, session: int) -> set[Key]:
        return {k for k, n in self.nodes.items() if n.state == "live" and n.round < session}

    def sweep(self, session: int, left: frozenset[Key] | set[Key] = frozenset()) -> set[Key]:
        """Take away what the full sync did not name. A group, and a container that still holds something, stay and
        are closed: nobody reads through them."""
        gone: set[Key] = set()
        order = ("item", "container", "group")
        changed = True
        while changed:
            changed = False
            for key in sorted(self.unseen(session), key=lambda k: (order.index(k[0]), k)):
                node = self.nodes[key]
                if key[0] == "group" or (key[0] == "container" and self.children(key)):
                    if node.closed or key in left:
                        continue
                    node.linked, node.follows, node.closed = frozenset(), None, True
                else:
                    self._remove(key, "swept", node.version)
                    node.swept_round = session
                gone.add(key)
                changed = True
        return gone

    # -- people ------------------------------------------------------------------------------------------------------

    def join(self, address: str, account: str) -> None:
        self.accounts[address] = account

    def account_deleted(self, address: str) -> None:
        if self.accounts.pop(address, None) is not None:
            self.released.add(address)

    def confirm_holder(self, address: str) -> None:
        if address in self.accounts:
            self.released.discard(address)

    def forget(self, key: Key) -> None:
        """The row expired: the source has never heard of this id."""
        if self.nodes[key].state in ("deleted", "swept", "undefined"):
            del self.nodes[key]


def _compare(same: bool, version: int, stored: int) -> str:
    if same:
        return "unchanged"
    if version == stored:
        return "conflict"
    return "applied" if version > stored else "stale"
