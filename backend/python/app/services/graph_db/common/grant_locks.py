"""The app lock that orders grant writers and the external-collaborator reaper: one contract for the three graph stores.

The reaper of an app removes the flagged (``isExternalUser``) memberships of the app that no grant chain keeps. A chain is a principal's own grant
on a record or record group of the app, or its membership of a group, role or team holding such a grant. One lock per (org, app) orders them:

- a write that can make such a chain exist for app A (a grant on a record or record group of A, a membership of a group, role or team whose
  grants reach A, a restore of a record of A) holds A's lock shared, from before it writes until its transaction ends;
- the reaper of A holds A's lock exclusively from before it decides until its transaction ends.

A team, or a group or role without a connector, can keep memberships of any app of the org, apps added later included: a write of its
membership holds the org's lock instead, exclusively, and every reaper holds the org's lock (shared where the store has a shared lock) before
its app's. Locks are taken in that order: the org's, then the apps' by key.

So the reaper decides once every writer holding the lock has committed (its chain is read) or rolled back. The reaper removes in two passes:
the first marks a flagged membership no chain keeps; a later one removes it only if it is still marked (any write of the membership, as a
sync's membership step makes, clears the mark), still kept by nothing, and the mark is past the horizon (PostgreSQL: every transaction open at
the mark has ended; Neo4j: the same, and a configured grace, or the grace alone when no transaction timeout is set; ArangoDB: a configured
grace). A writer open at either pass holds the lock, so the pass waits
for it (or, on ArangoDB, conflicts) and reads its chain.

What is left: a grant statement that starts while the second pass holds the lock, for a membership that was marked a horizon ago and not
written since. It commits a chain without the membership, which the next membership step of its sync makes again; each removal is logged
(``graph.reaper.membership_removed``, with the app, the principal and the mark) so such a case is explained. PostgreSQL holds the lock as an advisory lock; Neo4j and ArangoDB, without a shared lock, hold it exclusively on the app's node
or document, so writers of one app take turns. On ArangoDB every write of a grant takes it, the reaper's count or not (an ORG grant, a
revoke, a replace before its delete), so all of them come out as a serial order. ArangoDB refuses a key another transaction holds at once,
and a write of a document that only an empty update changed since the transaction's snapshot does not conflict. So its lock replaces the
document by itself (a new revision: a transaction that began before the last holder committed conflicts and runs again from a fresh
snapshot), and an attempt that lost the lock at a grant is followed by the next attempt of the same work (``retried_work``) taking it first
and beginning again while it is held (``ArangoHTTPProvider._begin_holding``).

A lock is held until the transaction ends, so each transaction's store remembers the ones it took (``lock_held``) and a later grant statement
of the same app does not write it again; the record belongs to that transaction alone, and a retry starts a new one.
"""
from __future__ import annotations

import contextlib
from contextvars import ContextVar
from typing import TYPE_CHECKING

from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence
    from logging import Logger

GRANTED = ("records", "recordGroups")      # a grant on one keeps memberships of the node's app
MEMBERSHIPS = ("groups", "roles")          # a membership of one: the app of the group's connector, or the org's lock without one
EVERY_APP = ("teams",)                     # a membership of a team: the org's lock (a team has no connector)
#: The lock documents' collections. A transaction that writes grants (an add, a replace, a revoke) also writes these on ArangoDB, so a
#: caller that begins one with its own write list names them too: ArangoDB refuses a write to a collection the transaction did not declare.
LOCK_COLLECTIONS = ("apps", "organizations")


def lock_targets(grants: Sequence[tuple[str, str, str, str]]) -> list[tuple[str, str]]:
    """The nodes whose locks a write of ``grants`` (holder collection, holder, target collection, target) takes, as (collection, key),
    sorted: each grant's target. A record's, record group's, group's or role's is its app's (its ``connectorId``); a team's, or a group's or
    role's without a connector, the org's."""
    return sorted({(tc, ti) for _, _, tc, ti in grants if tc in (*GRANTED, *MEMBERSHIPS, *EVERY_APP)})


def log_reaped(logger: Logger, connector_id: str, removed: Sequence[dict]) -> None:
    """One event per flagged membership the reaper's second pass removed: the app, the principal and its mark (an xid or a time)."""
    for r in removed:
        log_event(logger, "graph.reaper.membership_removed", connector_id=connector_id, principal_collection=r["principal_collection"],
                  principal_id=r["principal_id"], reap_mark=str(r["mark"]))


_RETRIED_WORK: ContextVar[object | None] = ContextVar("grant_lock_retried_work", default=None)


@contextlib.contextmanager
def retried_work() -> Iterator[None]:
    """Marks the attempts of one unit of work that a runner retries (``GraphDataStore.execute_in_transaction`` and its siblings): a lock
    one attempt lost is taken first by the next attempt of the same work only (``work()``), never by other work the task does next."""
    token = _RETRIED_WORK.set(object())
    try:
        yield
    finally:
        _RETRIED_WORK.reset(token)


def work() -> object | None:
    """The unit of work ``retried_work`` marks, or None outside one."""
    return _RETRIED_WORK.get()
