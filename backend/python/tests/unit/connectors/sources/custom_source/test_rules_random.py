"""Random source systems push into the rules, and every answer and every reader is checked.

One run is a small made-up system that changes, loses messages, repeats old ones, sends long lists that are applied
step by step, deletes, restores and syncs. Three things are compared:

* each answer, and who can read what, with `reference_model.py`;
* whoever gains access, at every step, also halfway through a long list, must be somebody who may read it;
* after a last full sync, everything with the made-up system itself.

A pull request plays the same 2000 runs each time (the defaults of CUSTOM_SOURCE_RANDOM_SEED and CUSTOM_SOURCE_RANDOM_RUNS), so
that a red run is about the change it tests. ``harness-properties-nightly.yml`` plays 20000 from a fresh seed each night. A failure
prints its seed; CUSTOM_SOURCE_RANDOM_SEED=<seed> CUSTOM_SOURCE_RANDOM_RUNS=1 repeats exactly that run.
"""

from __future__ import annotations

import os
import random
from dataclasses import replace
from unittest.mock import patch

import pytest

from app.connectors.sources.custom_source import model, rules
from tests.unit.connectors.sources.custom_source.memory_writer import (
    MemoryWriter,
    content,
)
from tests.unit.connectors.sources.custom_source.reference_model import (
    UNSET,
    Access,
    Answer,
    Edit,
    Grant,
    Push,
    Source,
)

SHARDS = 20
RUNS = int(os.environ.get("CUSTOM_SOURCE_RANDOM_RUNS", "2000"))
SEED = int(os.environ.get("CUSTOM_SOURCE_RANDOM_SEED", "1000000"))
STEPS = 40
# What is "long" and "large" here. With the real limits no run would ever start a job by itself.
LONG_LISTS, LARGE_MOVES = (0, 1, 1, 2, 1_000), (0, 0, 0, 1, 10_000)

PEOPLE = [f"p{n}@x.io" for n in range(5)]
IDS = {
    "container": [f"c{n}" for n in range(4)],
    "item": [f"i{n}" for n in range(6)],
    "group": [f"g{n}" for n in range(3)],
}
# In a small world the same few things are written again while the job of the last write is still running.
SMALL = {"container": IDS["container"][:3], "item": IDS["item"][:3], "group": IDS["group"][:1]}
CONFLICTS = ("version_conflict", "access_conflict")
PLACES = ("container_not_found", "parent_in_other_container", "parent_cycle", "too_deep")


def to_grant(grant: Grant) -> model.Grant:
    if grant[0] == "org":
        return model.Grant("org")
    return model.Grant("user", email=grant[1]) if grant[0] == "user" else model.Grant("group", id=grant[1])


def from_grant(grant: model.Grant) -> Grant:
    return ("org",) if grant.type == "org" else (grant.type, grant.email or grant.id)


def grants_of(grants: frozenset[Grant]) -> tuple[model.Grant, ...]:
    return tuple(to_grant(g) for g in sorted(grants))


class Outside:
    """The made-up system: it alone knows who may read what."""

    def __init__(self, rng: random.Random) -> None:
        self.rng = rng
        self.tick = 0
        self.ids = rng.choice([IDS, SMALL, SMALL])
        self.last: dict[str, str] = {}  # the one written last, of each kind
        self.things: dict[tuple[str, str], Push] = {}

    def now(self) -> int:
        self.tick += 1
        return self.tick

    def pick(self, entity: str) -> str | None:
        found = [id_ for kind, id_ in sorted(self.things) if kind == entity]
        if self.last.get(entity) in found and self.rng.random() < 0.5:
            return self.last[entity]
        return self.rng.choice(found) if found else None

    def below(self, key: tuple[str, str]) -> list[tuple[str, str]]:
        """Everything under `key`, nearest first."""
        found: list[tuple[str, str]] = []
        for other, thing in sorted(self.things.items()):
            inside = key[0] == "container" and other[0] == "item" and thing.container == key[1] and thing.parent is None
            if inside or (other[0] == key[0] != "group" and thing.parent == key[1]):
                found += [other, *self.below(other)]
        return found

    def grants(self, entity: str) -> frozenset[Grant]:
        found: set[Grant] = {("user", p) for p in self.rng.sample(PEOPLE, self.rng.randint(0, 3))}
        if entity != "group":
            found |= {("group", g) for g in self.ids["group"] if self.rng.random() < 0.25}
            found |= {("org",)} if self.rng.random() < 0.05 else set()
        return frozenset(found)

    def access(self, entity: str, parent: str | None, container: str | None) -> Access:
        choices = ["none"] + ["container"] * (container is not None) + ["parent"] * (parent is not None)
        inherit = self.rng.choice(choices) if entity != "group" else "none"
        combine = "all" if inherit != "none" and self.rng.random() < 0.3 else "any"
        return Access(self.tick, inherit, combine, self.grants(entity))

    def make(self, entity: str, id_: str) -> Push:
        self.now()
        self.last[entity] = id_
        key = (entity, id_)
        container = parent = None
        if entity == "item":
            container = self.pick("container")
        if entity != "group" and self.rng.random() < 0.6:
            taken = {key, *self.below(key)}
            above = [
                other
                for other, thing in sorted(self.things.items())
                if other[0] == entity and other not in taken and (entity != "item" or thing.container == container)
            ]
            parent = self.rng.choice(above)[1] if above else None
        acc = self.access(entity, parent, container)
        self.things[key] = Push(
            entity,
            id_,
            version=self.tick,
            body=f"body {self.tick}",
            container=container if entity == "item" else UNSET,
            parent=parent if entity != "group" else UNSET,
            access=acc,
        )
        for child in self.below(key) if entity == "item" else []:
            self.things[child] = replace(self.things[child], version=self.tick, container=container)
        return self.things[key]

    def remove(self, key: tuple[str, str]) -> int:
        version = self.now()
        for gone in [*self.below(key), key]:
            del self.things[gone]
        return version

    def ordered(self) -> list[Push]:
        order = {"group": 0, "container": 1, "item": 2}

        def depth(thing: Push) -> int:
            above = thing.parent if thing.parent is not UNSET else None
            return 1 + depth(self.things[(thing.entity, above)]) if above else 0

        return sorted(self.things.values(), key=lambda t: (order[t.entity], depth(t), t.id))

    def readers(self, key: tuple[str, str], accounts: dict[str, str], released: set[str]) -> set[str]:
        thing = self.things[key]

        def people(grants: frozenset[Grant]) -> set[str]:
            found: set[str] = set()
            for grant in grants:
                if grant[0] == "org":
                    found |= set(accounts.values())
                elif grant[0] == "group":
                    team = self.things.get(("group", grant[1]))
                    found |= people(team.access.grants) if team else set()
                elif grant[1] in accounts and grant[1] not in released:
                    found.add(accounts[grant[1]])
            return found

        listed, inherit = people(thing.access.grants), thing.access.inherit
        if inherit == "none":
            return listed
        above = ("container", thing.container) if inherit == "container" else (key[0], thing.parent)
        theirs = self.readers(above, accounts, released)
        return listed & theirs if thing.access.combine == "all" else listed | theirs


class Run:
    def __init__(self, seed: int, remove_first: bool = True, jobs: bool = True, pauses: bool = False) -> None:
        self.rng = random.Random(seed)
        self.pauses = pauses
        self.refused_paused = self.taken_paused = 0
        self.limits = {
            "MAX_INLINE_GRANTS": self.rng.choice(LONG_LISTS),
            "MAX_MOVE_IN_ONE_TRANSACTION": self.rng.choice(LARGE_MOVES),
        }
        if not jobs:  # nothing here is long or large enough for one
            self.limits = {name: getattr(rules, name) for name in self.limits}
        self.outside = Outside(self.rng)
        org_grants = self.rng.random() < 0.7
        self.product = MemoryWriter(org_grants_allowed=org_grants)
        self.product.remove_first = remove_first
        self.product.jobs_run = jobs
        self.model = Source(org_grants)
        self.model.accounts = self.product.accounts
        self.model.released = self.product.released
        for n, address in enumerate(PEOPLE[:4]):
            self.product.accounts[address] = f"person {n}"
        self.sent: list[object] = []
        self.steps: list[str] = []
        self.files = 0
        self.before = self.seen()

    # -- checks ------------------------------------------------------------------------------------------------------

    def seen(self) -> set[tuple]:
        return {
            (key, person, self.product.links[key].title if key[0] == "item" else None)
            for key, people in self.product.all_readers().items()
            for person in people
        }

    def check(self, step: str | None = None) -> None:
        self.steps += [step] if step else []
        self.follow_the_jobs()
        now = self.seen()
        # The control does not expect anything to wait, so that the readers have to give it away.
        self.model.removing = self.product.removing() if self.product.remove_first else set()
        for key, person, _ in sorted(now - self.before, key=repr):
            assert person in self.model.readers(key), f"{person} got into {key} and may not read it"
        self.before = now
        live = {key for key, row in self.product.rows.items() if row.state == "live"}
        expected = {key for key, node in self.model.nodes.items() if node.state == "live"}
        assert live == expected, f"live by mistake {live - expected}, gone by mistake {expected - live}"
        for key in live:
            node = self.model.nodes[key]
            if node.place_known and key[0] != "group":
                here = self.product.place(key)
                assert here == (node.container, node.parent), f"{key} is in {here}, not where it was sent"
        assert self.product.jobs_run or not self.product.jobs, f"half done: {self.product.jobs}"
        if not self.product.jobs:
            theirs, ours = self.product.all_readers(), self.model.all_readers()
            wrong = {key: (sorted(theirs[key]), sorted(ours[key])) for key in ours if theirs[key] != ours[key]}
            assert not wrong, f"readers and who they should be: {wrong}"

    def follow_the_jobs(self) -> None:
        """Deletes and large moves are done step by step; the model is told of each step, and checks that it may be."""
        for key, row in self.product.rows.items():
            node = self.model.nodes.get(key)
            if node is None:
                continue
            on_its_way = bool(row.pending_container or row.pending_parent)
            if node.state == "live" and node.moving and not on_its_way and row.state == "live":
                self.model.arrived(key)
            node.moving = on_its_way
        gone = [
            key
            for key, row in self.product.rows.items()
            if row.state in ("deleted", "swept")
            and (node := self.model.nodes.get(key))
            and node.state in ("live", "deleting")
        ]
        for key in sorted(gone, key=lambda k: len(self.model.below(k))):  # the deepest first
            row = self.product.rows[key]
            self.model.step_of_a_delete(key, row.state, row.delete_version)
        for root in [k for k, n in self.model.nodes.items() if n.state == "deleting"]:
            for key in self.model.below(root):
                links = self.product.links[key]
                if self.product.rows[key].last_error == "removing" and not links.grants and not links.follows:
                    self.model.nodes[key].linked, self.model.nodes[key].follows = frozenset(), None

    def stored(self) -> dict[tuple[str, str], tuple]:
        return {key: (links.grants, links.follows) for key, links in self.product.links.items()}

    def one_write(self, old: dict[tuple[str, str], tuple], key: tuple[str, str], given: model.Decision) -> None:
        """What holds for every single write, whoever the readers happen to be. `old`: the links before it."""
        writes, new = given.writes, self.stored()
        for other, (grants, follows) in new.items():
            were, followed = old.get(other, (frozenset(), None))
            gone = len(were - grants)
            assert other[0] == "item" or gone <= self.limits["MAX_INLINE_GRANTS"], f"{gone} of {other} went at once"
            if other[0] == "item" and follows and follows[0] == "item":
                here, there = self.product.place(other)[0], self.product.place(follows)[0]
                assert self.product.state(*follows) != "live" or here == there, f"{other} inherits from elsewhere"
        if writes is None or key not in new:
            return
        assert not writes.needs_job or key in self.product.jobs, "a job is promised, and the row does not name one"
        row, links = self.product.rows[key], self.product.links[key]
        if row.state == "live":
            assert (row.container, row.parent) == (links.container, links.parent), "the row names another place"
        assert not (row.pending_container or row.pending_parent) or not new[key][1], "inherits before it has moved"

    def opens_nothing(self, old: dict[tuple[str, str], tuple], key: tuple[str, str]) -> None:
        grants, follows = self.stored().get(key, (frozenset(), None))
        were, followed = old.get(key, (frozenset(), None))
        assert grants <= were, "somebody was added before the removals"
        assert follows in (None, followed), "inherits before the removals"

    def same_answer(self, given: model.Decision, wanted: Answer) -> None:
        got = given.error.code if given.error else None
        short = f"answered {given.content}, {given.access}, {got}; expected {wanted}"
        if any(got in codes and wanted.error in codes for codes in (CONFLICTS, PLACES)):
            return
        if wanted.error == "any" and got is not None:
            return
        assert got == wanted.error, short
        if got is None and not wanted.loose:
            answer = {"applying": "applied"}
            parts = [answer.get(p, p) for p in (given.content, given.access)]
            assert parts == [wanted.content, wanted.access], short

    # -- one message -------------------------------------------------------------------------------------------------

    @property
    def paused(self) -> bool:
        return self.product.capabilities["paused"]

    def shown(self) -> dict:
        """What a paused source must never add to: who reads what, and which entries there are with what content."""
        links, readers = self.product.links, self.product.all_readers()
        return {
            key: (readers.get(key, frozenset()), links[key].title, links[key].body, self.product.place(key))
            for key, row in self.product.rows.items() if row.state == "live"
        }

    def took_only(self, before: dict, step: str) -> None:
        """Right after one message to a paused source, before any job: nothing was added."""
        for key, (readers, *kept) in self.shown().items():
            assert key in before, f"{step}: {key} is new on a paused source"
            assert readers <= before[key][0], f"{step}: {sorted(readers - before[key][0])} got into {key}"
            title, body, place = before[key][1:]
            assert kept[:2] == [title, body], f"{step}: {key} changed its content"
            # A removal pass calls off a move that was under way: the entry is then nowhere.
            assert kept[2] in (place, (None, None)), f"{step}: {key} was moved"

    def refused_as_paused(self, given: model.Decision) -> bool:
        if not given.error or given.error.code != "source_paused":
            return False
        assert self.paused and given.writes is None, "refused as paused, and something of it is saved"
        self.refused_paused += 1
        self.steps[-1] += " -> source_paused"
        self.check()
        self.last = given
        return True

    def send(self, message: object) -> str | None:
        """Give one message to both, compare, and return the refusal's code."""
        if isinstance(message, Push) and not self.product.jobs_run:
            if message.remove_only:  # sent by no request, only by the pass of a sync that takes away first
                return None
            message = replace(message, listed=False)  # a file needs a job
        self.steps.append(f"send {message}")
        before = self.shown() if self.paused else None
        if isinstance(message, Push):
            given = self._push(message)
            if self.refused_as_paused(given):
                return "source_paused"
        elif isinstance(message, Edit):
            busy = (message.entity, message.id) in self.product.jobs
            given = self.product.change(
                model.AccessChange(
                    message.entity,
                    message.id,
                    message.version,
                    message.base,
                    grants_of(message.add),
                    grants_of(message.remove),
                )
            )
            key = (message.entity, message.id)
            if self.refused_as_paused(given):
                assert message.add, "a removal is refused because the source is paused"
                return "source_paused"
            if not (busy and given.error) and not self.waits(key, given, message.add):
                wanted = self.model.edit(message)
                short = f"answered {given.error or given.result}, expected {wanted}"
                if wanted.loose and given.error and given.error.code == "base_version_mismatch":
                    wanted = replace(wanted, error=given.error.code)  # known as a repeat or not: neither writes
                assert (given.error is None) == (wanted.error is None), short
                if given.error and wanted.error != "not_live":
                    assert given.error.code == wanted.error
                if not given.error:
                    assert {w.ref for w in given.warnings} == wanted.warnings, short
        else:
            key = message[:2]
            links = self.product.links.get(key)
            long_way = bool(self.product.children(key)) or bool(
                key[0] != "item" and links and (links.grants or self.product.rows[key].grant_count)
            )
            stored = self.stored()
            given = self.product.delete(*message)
            self.one_write(stored, key, given)
            slowly = given.writes is not None and given.writes.needs_job
            assert not slowly or long_way, "nothing here needs a job"
            under = self.model.below(key) if message[3] else ()  # without cascade only the entry itself goes
            wanted = self.model.delete(*message, slowly=slowly)
            for gone in under if not self.product.jobs_run and wanted == "applied" else ():
                node, row = self.model.nodes[gone], self.product.rows[gone]
                assert row.state == "deleted" and row.delete_version >= node.delete_version, f"{gone} is still there"
                node.delete_version = row.delete_version  # past what the entry itself had seen
            code = given.error.code if given.error else None
            if wanted == "has_children" or code == "has_children":
                assert code == wanted
            else:
                same = {"applying": "applied"}
                answer = given.result or code
                assert same.get(answer, answer) == same.get(wanted, wanted), f"answered {answer}, expected {wanted}"
        code = given.error.code if given.error else None
        assert code != "source_paused", "a delete is refused because the source is paused"
        self.steps[-1] += f" -> {code or given.result}"
        if before is not None:
            self.taken_paused += given.writes is not None
            self.took_only(before, self.steps[-1])
        self.check()
        self.last = given
        return code

    def waits(
        self, key: tuple[str, str], given: model.Decision, new: frozenset[Grant], combine: str = "any",
        place: tuple[str | None, str | None] | None = None,
    ) -> bool:
        """Letting somebody new in waits for the removals: it is refused as a whole, and can be retried. `place`: where
        the entry will be, if that is not where it is."""
        held = given.error is not None and given.error.code == "access_applying"
        node = self.model.nodes.get(key)
        if node and node.state == "live":
            new = new - node.linked
            combine = "all" if "all" in (combine, node.linked_combine, self.product.rows[key].combine) else combine
        if held and self.model.deleting_below(key):
            return True
        if given.error is not None and given.error.code == "entity_deleting" and not (node and node.state == "deleting"):
            container, parent = place if place else (node.container, node.parent)
            return self.model.deleting_above(key, container, parent)
        return held and bool(self.product.removing()) and self.model.may_wait(
            key, new, combine, self.product.uses_all()
        )

    def _push(self, p: Push) -> model.Decision:
        key = (p.entity, p.id)
        busy = key in self.product.jobs
        owed = key in self.product.rows and self.product.rows[key].adds_due
        links = replace(self.product.links[key]) if busy else None
        acc: object = model.UNSET
        if p.access is not UNSET:
            grants = grants_of(p.access.grants)
            ref = None
            if p.entity != "item" and len(grants) > self.limits["MAX_INLINE_GRANTS"]:
                p = replace(p, listed=True)
            if p.listed:
                self.files += 1
                ref, grants = self.product.give_list(f"f{self.files}", grants), ()
            acc = model.Access(p.access.version, p.access.inherit, p.access.combine, grants, ref)
        body: object = model.UNSET
        if p.body is not UNSET:
            body = content(p.body, p.body) if p.entity == "item" else model.Content(title=p.body)
        stored, old_row = self.stored(), self.product.rows.get(key)
        given = self.product.push(
            model.Change(
                p.entity,
                p.id,
                version=p.version if p.body is not UNSET else None,
                content=body,
                container=model.UNSET if p.container is UNSET else p.container,
                parent=model.UNSET if p.parent is UNSET else p.parent,
                access=acc,
                restore_of=p.restore_of,
                session=None if p.session is None else f"s{p.session}",
                mode="remove_only" if p.remove_only else "apply",
            )
        )
        if given.error and given.error.code == "source_paused":
            assert self.stored() == stored, "links changed by a refused entry"
            return given
        self.one_write(stored, key, given)
        was_live = old_row is not None and old_row.state == "live"
        if was_live and (p.remove_only or given.access == "applying"):
            self.opens_nothing(stored, key)
        old = self.model.nodes.get(key)
        fresh, combine = (frozenset(), "any") if p.access is UNSET else (p.access.grants, p.access.combine)
        if p.listed and p.entity == "group" and not (old and old.state == "live"):
            fresh |= {("group", "whoever is in the file")}  # a new group with a file waits, even with an empty one
        if p.listed and old and key in self.product.rows and self.product.rows[key].access_state == "unresolved":
            fresh |= {("user", "whoever is in the file")}  # nor is it known what the file still has to give back
        here = (old.container, old.parent) if old else (None, None)
        place = (here[0] if p.container is UNSET else p.container, here[1] if p.parent is UNSET else p.parent)
        if self.waits(key, given, fresh, combine, place) or (busy and given.error and given.error.code == "access_applying"):
            return given
        if busy and p.remove_only and given.error is None and self.product.state(*key) == "live":
            node = self.model.nodes[key]
            row = self.product.rows[key]
            if row.list_job in ("removing", "adding") and row.access_digest:  # the same list: its job goes on
                node.access = replace(node.access, version=max(node.access.version, p.access.version))
                return given
            # It took away from what the unfinished list had left, not from what that list was going to be.
            node.linked = frozenset(from_grant(g) for g in links.grants)
            node.follows, node.linked_combine = links.follows, links.combine
            node.complete = False
            if old_row.pending_inherit_from:  # that list's wish goes with it
                node.access = replace(node.access, inherit="none")
        # A file starts a job, which waits by itself; and what a job is working on is somewhere between two lists.
        # Whether the answer should have been "wait" cannot be told here: the readers are compared after every step.
        if busy or (given.access == "applying" and given.content != "applied"):
            self.model.removing = set()
        known = {k: replace(node) for k, node in self.model.nodes.items()}
        wanted = self.model.push(p)
        if wanted.error == "access_applying" and given.error is None and p.access is UNSET \
                and self.model.deleting_above(key, *place) and self.stored() == stored \
                and not (given.writes and given.writes.content):
            # A delete above has cut its links. No list is sent, so none is made again and there is nothing to wait for.
            self.model.removing = set()
            wanted = self.model.push(p)
            self.model.nodes[key].follows = known[key].follows
        within = p.container if p.entity == "item" else p.parent
        nothing_new = wanted.error == "access_applying" or (wanted.content, wanted.error) == ("unchanged", None)
        if given.error and given.error.code == "container_not_found" and nothing_new:
            assert not self.model.live("container", within)  # it names a place that is gone, so nothing is written
            self.model.nodes = known
            if p.session is not None:
                self.model.nodes[key].round = self.model.round  # a refused id was seen all the same
            return given
        # A file is looked at by a job: whether it changes anything is not known yet when the answer is given.
        looked_at = owed or given.access == "applying"
        self.same_answer(given, replace(wanted, loose=True) if looked_at else wanted)
        if key in self.model.nodes and given.access in ("applied", "applying"):
            self.model.nodes[key].edit_unsure = True  # a job may have found nothing to change
        if p.remove_only and key in self.model.nodes and key in self.product.rows and self.product.rows[key].adds_due:
            self.model.nodes[key].complete = False  # there is no whole list any more
        return given

    # -- openings: situations that ordinary steps reach too rarely ---------------------------------------------------

    def tell(self, entity: str, id_: str, lost: bool = False, listed: bool = False, **more: object) -> Push:
        """The outside system has this now, and says so."""
        tick = self.outside.now()
        place = {
            "container": more.get("container") if entity == "item" else UNSET,
            "parent": more.get("parent") if entity != "group" else UNSET,
        }
        acc = Access(tick, more.get("inherit", "none"), more.get("combine", "any"), frozenset(more.get("grants", ())))
        thing = Push(entity, id_, version=tick, body=f"body {tick}", access=acc, **place)
        self.outside.things[(entity, id_)] = thing
        if not lost:
            self.sent.append(thing)
            self.send(replace(thing, listed=listed))
        return thing

    def three(self) -> list[Grant]:
        return [("user", p) for p in self.rng.sample(PEOPLE[:4], 3)]

    def open_parent_missing(self) -> None:
        """A folder goes and comes back; then a pass takes somebody off the list of the one that was in it."""
        a, b, c = self.three()
        self.tell("container", "c0", grants=[a, b])
        self.tell("container", "c1", parent="c0", inherit="parent", grants=[b, c])
        self.finish_jobs()
        self.full_sync(forgets="c0")
        self.tell("container", "c0", grants=[a, b])
        self.finish_jobs()
        fewer = replace(self.outside.things[("container", "c1")].access, version=self.outside.now(), grants=frozenset())
        thing = replace(self.outside.things[("container", "c1")], access=fewer)
        self.outside.things[("container", "c1")] = thing
        self.send(replace(thing, remove_only=True))

    def open_large_move(self) -> None:
        """Something is written while a large move waits."""
        a, b, c = self.three()
        for place in ("c0", "c1"):
            self.tell("container", place, grants=[a, b] if place == "c0" else [b, c])
        self.tell("container", "c2", grants=[c])
        self.tell("item", "i0", container="c2", grants=[a])
        self.finish_jobs()
        self.tell("container", "c2", parent="c0", grants=[c])
        after = self.rng.choice(["access", "top", "other"])
        if after == "access":
            self.tell("container", "c2", parent="c0", inherit="parent", grants=[c])
        elif after == "top":
            self.tell("container", "c2", grants=[c])
        else:
            self.send(("item", "i0", self.outside.remove(("item", "i0")), False))
            self.tell("container", "c2", parent="c1", inherit="parent", grants=[c])

    def open_place_owed(self) -> None:
        """A pass that takes away sees another place; then the list comes alone, and then the whole entry."""
        a, b, c = self.three()
        for place in ("c0", "c1"):
            self.tell("container", place, grants=[a, b])
        self.tell("item", "i0", container="c0", inherit="container", grants=[c])
        self.finish_jobs()
        moved = replace(self.outside.things[("item", "i0")], container="c1")
        tick = moved.version  # some sources do not count a move as a change of the content
        if self.rng.random() < 0.5:
            tick = self.outside.now()
        moved = replace(moved, version=tick, access=Access(self.outside.now(), "container", "any", frozenset([a])))
        self.outside.things[("item", "i0")] = moved
        self.send(replace(moved, remove_only=True))
        if self.rng.random() < 0.7:
            self.send(replace(moved, version=0, body=UNSET, container=UNSET, parent=UNSET))
        self.send(moved)

    def open_same_list_again(self) -> None:
        """A long list becomes a short one, which is sent again with another wish while its job is running."""
        a, b, c = self.three()
        self.tell("container", "c0", grants=[a])
        known = self.tell("container", "c1", parent="c0", inherit="parent", grants=[a, b, c, ("group", "g0")])
        self.finish_jobs()
        for inherit in ("parent", "none"):
            shorter = replace(known, access=Access(self.outside.now(), inherit, "any", frozenset([c])))
            self.outside.things[("container", "c1")] = shorter
            self.send(replace(shorter, version=0, body=UNSET, container=UNSET, parent=UNSET))

    def open_parent_never_sent(self) -> None:
        """The parent item got lost. It is deleted, or turns up in another container."""
        a, b, c = self.three()
        for place in ("c0", "c1"):
            self.tell("container", place, grants=[a])
        self.finish_jobs()
        self.tell("item", "i0", lost=True, container="c0", grants=[b])
        self.tell("item", "i1", container="c0", parent="i0", inherit="parent", grants=[c])
        if self.rng.random() < 0.5:
            self.send(("item", "i0", self.outside.remove(("item", "i0")), True))
            return
        self.tell("item", "i0", container="c1", grants=[b])
        self.tell("item", "i1", container="c1", parent="i0", inherit="parent", grants=[c])

    def open_name_during_removal(self) -> None:
        """Somebody is on the way out of one list of a pair that both have to name them, and is added to the other."""
        a, b, c = self.three()
        leaves_above = self.rng.random() < 0.5
        self.tell("container", "c0", grants=[a, b, c] if leaves_above else [b, c])
        self.tell("container", "c1", parent="c0", inherit="parent", combine="all", grants=[b, c, *([] if leaves_above else [a])])
        self.finish_jobs()
        first, second = ("c0", "c1") if leaves_above else ("c1", "c0")
        for id_ in (first, second):
            old = self.outside.things[("container", id_)].access
            tick = self.outside.now()
            wanted = old.grants - {a} if id_ == first else old.grants | {a}
            thing = replace(self.outside.things[("container", id_)], access=replace(old, version=tick, grants=wanted))
            self.outside.things[("container", id_)] = thing
            if id_ == first or self.rng.random() < 0.5:
                self.send(replace(thing, version=0, body=UNSET, container=UNSET, parent=UNSET))
            else:
                self.send(Edit("container", id_, tick, old.version, frozenset([a]), frozenset()))

    def open_member_during_removal(self) -> None:
        """A group is on the way out of a list when it gets a new member."""
        a, b, c = self.three()
        self.tell("group", "g0", grants=[a])
        self.tell("container", "c0", grants=[a, b, ("group", "g0")])
        self.finish_jobs()
        self.tell("container", "c0", grants=[b])
        self.tell("group", "g0", grants=[a, c])

    def open_name_above_a_delete(self) -> None:
        """Somebody is added to a container while something in it waits to be deleted."""
        a, b, c = self.three()
        self.tell("container", "c0", grants=[a])
        self.tell("container", "c1", parent="c0", inherit="parent", grants=[b])
        self.tell("container", "c2", parent="c1", inherit="parent")
        self.finish_jobs()
        self.send(("container", "c1", self.outside.remove(("container", "c1")), True))
        if self.rng.random() < 0.5:
            self.tell("container", "c0", grants=[a, c])
        else:
            self.tell("container", "c3", grants=[c])
            self.tell("container", "c0", parent="c3", inherit="parent", grants=[a])

    def open_org_switch(self) -> None:
        """Grants to everyone are switched off, and the same entry is sent again before they are allowed again."""
        a, b, _ = self.three()
        allowed = self.model.org_grants
        self.allow_org(True)
        self.tell("container", "c0", grants=[a, b, ("org",)])
        self.finish_jobs()
        self.allow_org(False)
        for key, links in self.product.links.items():
            links.grants -= {model.Grant("org")}
            self.model.nodes[key].linked -= {("org",)}
        self.send(self.outside.things[("container", "c0")])
        self.finish_jobs()
        self.allow_org(allowed)

    def allow_org(self, allowed: bool) -> None:
        self.model.org_grants = allowed
        self.product.capabilities["org_grants_allowed"] = allowed

    # -- one random step ---------------------------------------------------------------------------------------------

    def deliver(self, message: object, keep: bool = True) -> None:
        if isinstance(message, Push) and message.body is not UNSET and message.parent is UNSET:
            node = self.model.nodes.get((message.entity, message.id))
            if message.entity != "group" and node and not node.place_known:
                # Only a feed has passes that take away, and a feed always sends whole entries.
                message = self.outside.things.get((message.entity, message.id), None)
                if message is None:
                    return
        if keep:
            self.sent.append(message)
        first = isinstance(message, Push) and message.entity == "item" and self.product.state("item", message.id) is None
        if self.rng.random() < (0.3 if first else 0.1):
            return  # lost on the way
        code = self.send(message)
        if code == "item_deleted" and isinstance(message, Push) and message.access is not UNSET:
            restore = replace(message, restore_of=self.last.error.details["deleteVersion"])
            if keep and message.body is not UNSET and not message.remove_only:
                self.sent.append(restore)
                self.send(restore)

    def step(self) -> None:
        rng, outside = self.rng, self.outside
        if self.pauses and rng.random() < 0.15:
            self.product.capabilities["paused"] = not self.paused
            self.steps.append(f"paused={self.paused}")
        act = rng.choices(
            ["make", "title", "access", "edit", "list", "take", "move", "delete", "again", "job", "sync", "people", "expire"],
            [14, 6, 10, 8, 10, 10, 12, 5, 10, 18, 3, 3, 2],
        )[0]
        entity = rng.choice(["item", "item", "container", "container", "container", "group"])
        id_ = outside.pick(entity)
        unfinished = self.unfinished()
        if unfinished and rng.random() < 0.5:
            entity, id_ = rng.choice(unfinished)
        if id_:
            outside.last[entity] = id_
        thing = outside.things.get((entity, id_))
        if act == "make":
            made = outside.make(entity, rng.choice(outside.ids[entity]))
            self.deliver(made)
            for child in outside.below((entity, made.id)) if entity == "item" else []:
                self.deliver(outside.things[child])
        elif act == "job":
            waiting = sorted(self.product.jobs)
            for key in rng.sample(waiting, rng.randint(1, len(waiting))) if waiting else []:
                if key in self.product.jobs and self.product.job_step(key):
                    self.check(f"job {key}")
        elif act == "again":
            if self.sent:
                self.deliver(rng.choice(self.sent), keep=False)
        elif act == "sync":
            forgets = rng.choice([None, *outside.ids["container"]])
            self.full_sync(forgets)
            if ("container", forgets) in outside.things:  # it turns up again, and what was in it is looked at once more
                self.deliver(outside.things[("container", forgets)])
                for child in outside.below(("container", forgets)):
                    if child in outside.things and rng.random() < 0.7:
                        self.do_take(outside.things[child])
        elif act == "people":
            self.people()
        elif act == "expire":
            self.expire()
        elif thing is not None:
            getattr(self, "do_" + act)(thing)

    def unfinished(self) -> list[tuple[str, str]]:
        """Entries in the middle of something: that is where a second write goes wrong."""
        return [
            key
            for key, row in sorted(self.product.rows.items())
            if key in self.outside.things
            and (row.list_job or row.pending_container or row.pending_parent or row.adds_due
                 or row.access_state != "ok" or (row.state == "undefined" and self.model.children(key)))
        ]

    def do_move(self, thing: Push) -> None:
        """To another place, or to the top; sometimes a pass that only takes away sees it first."""
        if thing.entity == "group":
            return
        made = self.outside.make(thing.entity, thing.id)
        if self.rng.random() < 0.4:
            self.deliver(replace(made, remove_only=True, listed=self.rng.random() < 0.3), keep=False)
            if self.rng.random() < 0.5:
                self.do_access(made)
        self.deliver(self.outside.things[(made.entity, made.id)])
        for child in self.outside.below((made.entity, made.id)) if made.entity == "item" else []:
            self.deliver(self.outside.things[child])

    def do_title(self, thing: Push) -> None:
        tick = self.outside.now()
        thing = replace(thing, version=tick, body=f"body {tick}")
        if thing.entity == "group":
            thing = replace(thing, access=replace(thing.access, version=tick))
            message = thing
        else:
            message = replace(thing, access=UNSET, container=UNSET, parent=UNSET)
        self.outside.things[(thing.entity, thing.id)] = thing
        self.deliver(message)

    def change_access(self, thing: Push) -> Push:
        self.outside.now()
        container = None if thing.container is UNSET else thing.container
        parent = None if thing.parent is UNSET else thing.parent
        new = self.outside.access(thing.entity, parent, container)
        if self.rng.random() < 0.25:
            new = replace(new, grants=thing.access.grants)  # the same list, inherited or combined in another way
        thing = replace(thing, access=new)
        if thing.entity == "group":
            thing = replace(thing, version=self.outside.tick)
        self.outside.things[(thing.entity, thing.id)] = thing
        return thing

    def do_access(self, thing: Push) -> None:
        thing = self.change_access(thing)
        alone = replace(thing, version=0, body=UNSET, container=UNSET, parent=UNSET)
        self.deliver(thing if thing.entity == "group" else alone)

    def do_list(self, thing: Push) -> None:
        if thing.entity != "item":
            thing = self.change_access(thing)
            people = replace(thing.access, grants=thing.access.grants - {("org",)})  # a file names people and groups
            thing = self.outside.things[(thing.entity, thing.id)] = replace(thing, access=people)
            self.deliver(replace(thing, listed=True))

    def do_take(self, thing: Push) -> None:
        """What the removal pass of a feed does, and sometimes the main pass right after it."""
        thing = self.change_access(thing)
        listed = thing.entity != "item" and self.rng.random() < 0.7
        self.deliver(replace(thing, remove_only=True, listed=listed), keep=False)
        if self.rng.random() < 0.3 and self.product.jobs:
            self.product.job_step(self.rng.choice(sorted(self.product.jobs)))
            self.check("job")
        if self.rng.random() < 0.7:
            self.deliver(replace(thing, listed=listed))

    def do_edit(self, thing: Push) -> None:
        old = thing.access
        wanted = self.outside.grants(thing.entity) - {("org",)} | (old.grants & {("org",)})
        tick = self.outside.now()
        acc = replace(old, version=tick, grants=wanted)
        # A group has one version for its name and its members.
        version = tick if thing.entity == "group" else thing.version
        self.outside.things[(thing.entity, thing.id)] = replace(thing, version=version, access=acc)
        if wanted != old.grants:
            message = Edit(thing.entity, thing.id, tick, old.version, wanted - old.grants, old.grants - wanted)
            self.deliver(message)

    def do_delete(self, thing: Push) -> None:
        version = self.outside.remove((thing.entity, thing.id))
        self.deliver((thing.entity, thing.id, version, self.rng.random() < 0.7))

    def people(self) -> None:
        address = self.rng.choice(PEOPLE)
        accounts = self.product.accounts
        if self.product.jobs:
            return  # who joins in the middle of a list job is looked up again by that job, not by these rules
        if address not in accounts:
            self.model.join(address, f"person {self.outside.now() + 100}")
        elif address in self.product.released:
            self.model.confirm_holder(address)
        else:
            self.model.account_deleted(address)
        self.check(f"account of {address}")

    def expire(self) -> None:
        """Tombstones and stand-ins that nothing refers to go; nobody repeats messages that old."""
        named = {("group", g[1]) for n in self.model.nodes.values() for g in n.access.grants if g[0] == "group"}
        named |= {(k[0], n.parent) for k, n in self.model.nodes.items() if n.state == "live"}
        for key, node in list(self.model.nodes.items()):
            kept = key[0] == "group" and node.state in ("deleted", "swept")  # its row never expires
            if node.state in ("deleted", "swept", "undefined") and key not in named and not kept:
                self.model.forget(key)
                self.product.rows.pop(key, None)
                self.product.links.pop(key, None)
                self.product.targets.pop(key, None)
        self.sent.clear()
        self.check("expire")

    def full_sync(self, forgets: str | None = None) -> None:
        self.product.capabilities["paused"] = False
        self.product.open_sync(f"s{self.product.round + 1}")
        session = self.model.open_sync()
        for _ in range(5):
            again = False
            for known in self.outside.ordered():
                if (known.entity, known.id) == ("container", forgets):
                    continue  # what is in it is named, so it has to stay
                thing = known
                code = self.send(replace(thing, session=session))
                if code == "item_deleted":
                    version = self.last.error.details["deleteVersion"]
                    code = self.send(replace(thing, session=session, restore_of=version))
                if code == "group_id_retired":
                    # Told the id is used up, the source has no members under it any more.
                    self.outside.things[(thing.entity, thing.id)] = replace(
                        thing, access=replace(thing.access, grants=frozenset()))
                if code in CONFLICTS:
                    # An earlier message was lost, and a later one without its place got the same number.
                    tick = self.outside.now()
                    thing = replace(thing, version=tick, access=replace(thing.access, version=tick))
                    self.outside.things[(thing.entity, thing.id)] = thing
                    code = self.send(replace(thing, session=session))
                again |= code not in (None, "org_grant_not_allowed")
            if not again:
                break
            self.finish_jobs()
        self.finish_jobs()
        stored = self.stored()
        gone = self.product.sweep(f"s{session}")
        expected = self.model.sweep(session, self.product.left)
        assert gone == expected, f"swept {sorted(gone)}, expected {sorted(expected)}"
        for key in gone:
            if self.product.rows[key].state == "deleting":
                self.model.nodes[key].state = "deleting"
        for key, (grants, _) in stored.items():
            left = self.product.links[key].grants
            # A closed list is emptied by its job, which this model runs at once.
            closed = self.product.rows[key].last_error == rules.NOT_IN_SYNC
            many = not closed and key[0] != "item" and len(grants - left) > self.limits["MAX_INLINE_GRANTS"]
            assert not many, f"the sweep emptied {key} at once"
        self.check(f"sweep {sorted(gone)}")

    def finish_jobs(self) -> None:
        while self.product.jobs:
            worked = False
            for key in sorted(self.product.jobs):
                if key in self.product.jobs and self.product.job_step(key):
                    worked = True
                    self.check(f"job {key}")
            if not worked:
                break
        self.product.check_jobs()

    def play(self) -> None:
        openings = [name for name in sorted(vars(Run)) if name.startswith("open_")]
        opening = self.rng.choice([*openings, *[None] * len(openings)])
        if opening:
            getattr(self, opening)()
        for _ in range(STEPS // 2 if opening else STEPS):
            self.step()
        self.finish_jobs()
        self.allow_org(True)
        self.full_sync()
        self.full_sync()
        truth = {
            key: frozenset(self.outside.readers(key, self.product.accounts, self.product.released))
            for key in self.outside.things
            if key[0] != "group"
        }
        theirs = self.product.all_readers()
        wrong = {
            key: (sorted(theirs.get(key, ())), sorted(truth.get(key, ())))
            for key in truth.keys() | theirs.keys()
            if theirs.get(key) != truth.get(key)
        }
        assert not wrong, f"readers, and what the source system itself says: {wrong}"


def play(seed: int, **options: bool) -> Run:
    run = Run(seed, **options)
    try:
        with patch.multiple(rules, **run.limits):
            run.play()
    except Exception as error:
        last = "\n  ".join(run.steps[-15:])
        raise AssertionError(f"CUSTOM_SOURCE_RANDOM_SEED={seed}: {error!r}\nlast steps:\n  {last}") from error
    return run


def test_a_job_cut_by_a_delete_above_does_not_hold_back_the_next_removal() -> None:
    """The history: a change to "any" waits for a list job, a delete above ends the job, and then all access is
    taken away from the entry."""
    play(187185242923062)


@pytest.mark.parametrize("seed", [256853112171200, 192353891010174])
def test_nobody_gets_in_through_a_container_that_is_being_deleted(seed: int) -> None:
    """The histories: a container below it is taken up again by an item in it, and a new item turns up below it."""
    play(seed)


def test_a_content_push_below_a_delete_has_no_link_to_wait_for() -> None:
    """The history: a delete above cuts the links of an entry, and then its old content is sent again without a list."""
    play(25917528534781)


def test_a_removal_pass_that_names_the_place_it_has_keeps_what_it_inherits() -> None:
    """The history: a pass sees an item elsewhere and is cut off, then the source lists it where it was all along."""
    play(25917528536462, pauses=True)


def test_a_removal_pass_with_the_stored_list_makes_it_known_again() -> None:
    """The history: an edit leaves no whole list, a pass brings the same one, and an older push repeats it."""
    play(25917528547968, pauses=True)


def test_a_list_sent_again_with_old_content_has_its_version_remembered() -> None:
    """The history: the same list comes with a newer version and old content, and a change call builds on that version."""
    play(80001496, pauses=True)


def seeds(shard: int) -> list[int]:
    return list(range(SEED + shard, SEED + RUNS, SHARDS))


@pytest.mark.timeout(600)
@pytest.mark.parametrize("shard", range(SHARDS))
def test_random_pushes_never_open_or_lose_anything(shard: int) -> None:
    for seed in seeds(shard):
        play(seed)


@pytest.mark.timeout(600)
@pytest.mark.parametrize("shard", range(SHARDS))
def test_random_pushes_with_no_jobs_never_open_or_lose_anything(shard: int) -> None:
    """The writer as it is now: a delete takes everything below in one transaction, and what needs a job is refused."""
    for seed in seeds(shard):
        play(seed, jobs=False)


@pytest.mark.timeout(600)
@pytest.mark.parametrize("jobs", [True, False])
@pytest.mark.parametrize("shard", range(SHARDS))
def test_random_pushes_to_a_source_that_is_paused_now_and_then(shard: int, jobs: bool) -> None:
    """Pushes, change calls and deletes: while paused nothing is added, and after it the source converges."""
    runs = [play(seed, jobs=jobs, pauses=True) for seed in seeds(shard)]
    if RUNS >= 2000:  # a replay of one seed need not reach both
        assert sum(r.refused_paused for r in runs) and sum(r.taken_paused for r in runs), "one side was never tried"


@pytest.mark.timeout(120)
def test_the_paused_run_finds_an_addition_when_nothing_is_refused() -> None:
    """The control: without the rule the same runs must fail, and for that reason."""
    found = []
    with patch.object(rules, "_takes_only", lambda *_: True):
        for seed in range(100):
            try:
                play(seed, pauses=True)
            except AssertionError as error:
                found.append(str(error))
    assert any("on a paused source" in text or "got into" in text for text in found), f"{len(found)} of 100 failed"


@pytest.mark.timeout(120)
def test_the_random_run_finds_a_wrong_reader_when_removals_do_not_go_first() -> None:
    """The control: without that rule the same runs must fail, and for that reason."""
    found = []
    for seed in range(300):
        try:
            play(seed, remove_first=False)
        except AssertionError as error:
            found.append(str(error))
    assert any("may not read it" in text for text in found), f"{len(found)} of 300 runs failed, none by a wrong reader"
