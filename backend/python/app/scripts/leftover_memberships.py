"""Operator command: find, and with ``--apply`` remove, collection memberships that no access of the person explains.

    python -m app.scripts.leftover_memberships --org ORG [--apply] [--limit N] [--after COLLECTION]

A membership (``userAppRelation``) of a collection is given to its owner only: sharing writes a permission instead. A
collection that was passed to another person and later given back can still carry that person's membership. This lists
the memberships of one organization's collections whose holder has nothing else there, and removes them only with
``--apply``; each is checked again inside the transaction that removes it.

A membership is kept when its holder created the collection, has a permission on it (their own, or of a team, group,
role or the organization), belongs to a team that is a member, or holds a grant on something in it; when the collection
has an access limit or no known creator; when the membership is an outside collaborator's or came from a source system;
and when the holder is not a known user of the organization.

Nothing starts this command by itself. A run stops after ``--limit`` memberships; go on with the printed ``after``.
Output is one JSON object with ids and counts. Exit code 2 when it failed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections import Counter
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames, Connectors
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.services.cache.invalidation_hooks import (
    notify_kb_records_changed,
    notify_principals_changed,
)
from app.services.graph_db.conditions import EdgeSpec
from app.services.principal_lifecycle.user_handover import has_permission_beside

if TYPE_CHECKING:
    import logging

    from app.config.configuration_service import ConfigurationService
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

EXIT_FAILED = 2
PAGE_SIZE = 200
_APPS = CollectionNames.APPS.value
_USERS = CollectionNames.USERS.value
_KB = Connectors.KNOWLEDGE_BASE.value
_MEMBERSHIP = CollectionNames.USER_APP_RELATION.value


def _key(doc: dict[str, Any]) -> str:
    return str(doc.get("id") or doc.get("_key") or "")


async def kept_because(
    graph: IGraphDBProvider, org_id: str, kb: dict[str, Any], user_key: str, transaction: str | None = None,
) -> str | None:
    """Why the person's membership of the organization's collection stays; None: nothing explains it."""
    kb_id = _key(kb)
    if not kb.get("createdBy"):
        return "no_known_creator"
    if kb.get("accessLimit") is not None:
        return "access_limit"
    user_id = (await graph.get_document(user_key, _USERS, transaction, raise_on_error=True) or {}).get("userId")
    # Asked for by organization: a user of another one is not found.
    user = await graph.get_user_by_user_id(user_id, raise_on_error=True, org_id=org_id) if user_id else None
    if not user or _key(user) != user_key:
        return "not_a_known_user_of_the_organization"
    if kb["createdBy"] in (user_key, user_id):
        return "creator"
    edge = await graph.get_edge(user_key, _USERS, kb_id, _APPS, _MEMBERSHIP, transaction, raise_on_error=True)
    if not edge:
        return "already_gone"
    if edge.get("isExternalUser") is True:
        return "outside_collaborator"
    if edge.get("sourceUserId"):
        return "from_a_source_system"
    if await has_permission_beside(graph, user_key, kb_id, transaction):
        return "permission"
    if await graph.external_memberships_kept([(_USERS, user_key, kb_id)], transaction):
        return "grant_inside"
    return None


async def remove_leftover_memberships(
    graph: IGraphDBProvider, org_id: str, *, apply: bool = False, limit: int = 100, after: str | None = None,
) -> dict[str, Any]:
    """The organization's unexplained memberships, removed when ``apply``; stops once it found ``limit``."""
    found: list[dict[str, str]] = []
    kept: Counter[str] = Counter()
    removed = 0

    def report(*, finished: bool) -> dict[str, Any]:
        return {
            "org": org_id, "applied": apply, "found": found, "removed": removed, "kept": dict(kept), "after": after,
            "finished": finished,
        }

    async def remove(kb: dict[str, Any], user_key: str) -> str | None:
        kb_id = _key(kb)

        async def write(tx_store: Any) -> str | None:  # noqa: ANN401
            # Locks the organization's collection as it was listed, so its creator cannot change before this commits.
            listed = {"orgId": org_id, "type": _KB, "createdBy": kb.get("createdBy"), "accessLimit": kb.get("accessLimit")}
            if not await tx_store.lock_app_if_unchanged(kb_id, listed):
                return "changed_meanwhile"
            reason = await kept_because(graph, org_id, kb, user_key, tx_store.txn)
            if reason is None:
                await tx_store.batch_delete_edges(
                    [{"from_id": user_key, "from_collection": _USERS, "to_id": kb_id, "to_collection": _APPS}], _MEMBERSHIP,
                )
            return reason

        reason = await GraphDataStore(graph.logger, graph).execute_idempotent_in_transaction(write, explicit=True)
        if reason is None:
            user = await graph.get_document(user_key, _USERS, raise_on_error=True) or {}
            await notify_kb_records_changed(kb_id, org_id)
            await notify_principals_changed(org_id, user_ids=[u for u in [user.get("userId")] if u])
        return reason

    kbs = {_key(kb): kb for kb in await graph.get_nodes_by_filters(_APPS, {"orgId": org_id, "type": _KB}, raise_on_error=True)}
    keys = sorted(k for k in kbs if k and (after is None or k > after))
    for start in range(0, len(keys), PAGE_SIZE):
        page = keys[start:start + PAGE_SIZE]
        members = await graph.edge_neighbors(_APPS, page, match=EdgeSpec(_MEMBERSHIP, "in", _USERS))
        for kb_id in page:
            for holder in sorted(set(members.get(kb_id, []))):
                user_key = holder.partition("/")[2]
                reason = await kept_because(graph, org_id, kbs[kb_id], user_key)
                if reason is None and len(found) >= limit:
                    return report(finished=False)
                if reason is None and apply:
                    reason = await remove(kbs[kb_id], user_key)
                    removed += reason is None
                if reason is None:
                    found.append({"collection": kb_id, "user": user_key})
                else:
                    kept[reason] += 1
            after = kb_id
    return report(finished=True)


def _positive(raw: str) -> int:
    n = int(raw)
    if n < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return n


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.scripts.leftover_memberships",
        description="Find collection memberships that no access of the person explains; dry run unless --apply.",
    )
    parser.add_argument("--org", required=True, help="the one organization to check")
    parser.add_argument("--apply", action="store_true", help="remove them (default: dry run)")
    parser.add_argument("--limit", type=_positive, default=100, help="stop after this many memberships")
    parser.add_argument("--after", default=None, help="go on after this collection, the 'after' of an earlier run")
    return parser


async def _clear_caches_of_other_services(
    graph: IGraphDBProvider, config_service: ConfigurationService, logger: logging.Logger,
) -> None:
    """Registers the shared caches, so that a removal here is seen by the running services at once."""
    from app.services.cache.accessible_records_cache import AccessibleRecordsCache
    from app.services.cache.invalidation_hooks import (
        init_accessible_records_invalidator,
    )
    from app.services.permissions.wiring import (
        register_permission_epochs,
        register_viewer_scope_version,
    )

    init_accessible_records_invalidator(logger, await AccessibleRecordsCache.create(logger, config_service), graph)
    await register_viewer_scope_version(config_service, logger)
    await register_permission_epochs(config_service, logger)


async def _main(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)
    from app.containers.indexing import IndexingAppContainer
    from app.core.org_context import for_org

    container = IndexingAppContainer.init("leftover_memberships")
    logger = container.logger()
    graph = await container.graph_provider()
    try:
        with for_org(args.org, job="leftover_memberships"):
            if args.apply:
                await _clear_caches_of_other_services(graph, container.config_service(), logger)
            result = await remove_leftover_memberships(graph, args.org, apply=args.apply, limit=args.limit, after=args.after)
        sys.stdout.write(json.dumps(result) + "\n")
        return 0
    except Exception as exc:
        logger.exception("leftover_memberships.failed")
        sys.stderr.write(json.dumps({"error": type(exc).__name__}) + "\n")
        return EXIT_FAILED
    finally:
        await graph.disconnect()


if __name__ == "__main__":
    sys.exit(asyncio.run(_main(sys.argv[1:])))
