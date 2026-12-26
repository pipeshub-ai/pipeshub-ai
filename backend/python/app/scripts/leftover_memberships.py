"""Operator command: find, and with ``--apply`` remove, collection memberships that are not the person's own.

    python -m app.scripts.leftover_memberships --org ORG [--projects FILE] [--apply] [--limit N] [--after COLLECTION]

Where each service has its own PostgreSQL login (``PG_CORE_CONNECTORS_URL`` is set), run it as the connectors login; a
command started in the container otherwise gets a login that may not read the graph, and ends with exit code 2:

    PG_RUNTIME_SERVICE=connectors PG_CORE_URL="$PG_CORE_CONNECTORS_URL" python -m app.scripts.leftover_memberships ...

A membership (``userAppRelation``) opens a whole collection, and only its owner is given one: sharing writes a
permission, which opens it by itself. A collection that was passed to another person can still carry a membership of
someone who no longer owns it. This removes those of one organization, also beside a permission; it never touches the
permission. A membership stays when its holder created the collection (one of a project: and still has a permission on
it) or when it is an outside collaborator's or came from a source system. Where that cannot be told, it stays and is
listed under ``unclear``: no creator, or one who is not found; a holder who is not found; a holder without a role whom
something else, such as a group's or the organization's permission, or a grant on a file, still lets in.

``--projects`` takes the file that ``node dist/scripts/project-collections.js ORG FILE`` writes, and first gives each
project's collection to the project's owner (write the file just before; what changed since is only listed). A person who
holds it as owner gets the role the project gives them as a member, or none. One without a permission gets none from the
file, which can be older than their removal from the project: a member is listed as ``member_without_a_role`` and gets
the role once the project's owner opens its files; the summary counts them. A person without a role on a collection that is not in the file is
listed and not changed: they may be a member of the project.

Before that, a give-back that a restore did not finish is run again: a restored person whose hand-over record is still there
gets back what the heir still holds unchanged, collections, agents, templates, skills and teams. They are listed under
``not_given_back``. What it cannot find is an item whose record is gone, as when the person was removed again and passed to
someone else before the first give-back was finished: it stays with the first heir.

Each change is checked again inside the transaction that writes it, so a run can be repeated. Nothing starts this
command by itself. A run stops after ``--limit`` changes, not counting the give-backs that were finished; go on with the
printed ``after``. A dry run goes on only past a whole collection, and what goes to a project's owner is done for a whole
collection or not at all: give it a limit above the most memberships one collection has. Output is one JSON object with ids
and counts. Exit code 2 when it failed, also for an unknown organization; 3 when it did not look at everything, so
nothing found says nothing about the rest: some restored people do not have everything back (``not_given_back``; a
project's collection stays there until ``--projects`` gave it back and the command ran once more), some collections of projects are not in the file, or there was no file
(``project_collections_not_checked``; one whose project was deleted stays there), some in the file were refused
(``project_collections_refused``, with the reason under ``unclear``), or it stopped at the limit (``finished``).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames, Connectors
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.services.cache.invalidation_hooks import (
    notify_kb_records_changed,
    notify_principals_changed,
)
from app.services.graph_db.conditions import EdgeSpec
from app.services.principal_lifecycle.user_handover import (
    HANDOVER_DIRECTORY,
    ItemChanged,
    give_back_handover,
    give_back_item,
)
from app.services.principal_lifecycle.user_transfer import from_elsewhere

if TYPE_CHECKING:
    import logging

    from app.config.configuration_service import ConfigurationService
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

EXIT_FAILED = 2
EXIT_NOT_ALL_CHECKED = 3
PAGE_SIZE = 200
_APPS = CollectionNames.APPS.value
_USERS = CollectionNames.USERS.value
_TEAMS = CollectionNames.TEAMS.value
_ORGS = CollectionNames.ORGS.value
_PERMISSION = CollectionNames.PERMISSION.value
_KB = Connectors.KNOWLEDGE_BASE.value
_MEMBERSHIP = CollectionNames.USER_APP_RELATION.value


def _key(doc: dict[str, Any]) -> str:
    return str(doc.get("id") or doc.get("_key") or "")


class ProjectsFileError(ValueError):
    """The file of ``--projects`` is not what the other command writes for this organization."""


async def _user_of(
    graph: IGraphDBProvider, org_id: str, user_id: str | None, transaction: str | None = None,
) -> dict[str, Any] | None:
    # Asked for by organization: a user of another one is not found.
    return await graph.get_user_by_user_id(
        user_id, raise_on_error=True, org_id=org_id, transaction=transaction,
    ) if user_id else None


async def _user_at(
    graph: IGraphDBProvider, org_id: str, user_key: str, transaction: str | None = None,
) -> dict[str, Any] | None:
    user_id = (await graph.get_document(user_key, _USERS, transaction, raise_on_error=True) or {}).get("userId")
    user = await _user_of(graph, org_id, user_id, transaction)
    return user if user and _key(user) == user_key else None


async def _something_else_lets_in(graph: IGraphDBProvider, user_key: str, kb_id: str, transaction: str | None) -> bool:
    """Whether a permission or membership of a team, group, role or the organization, or a grant on something in the
    collection, stands beside the person's membership."""
    for edges in (_PERMISSION, _MEMBERSHIP):
        for edge in await graph.get_edges_to_node(f"{_APPS}/{kb_id}", edges, transaction, raise_on_error=True):
            holder = edge.get("_from") or f"{edge.get('from_collection')}/{edge.get('from_id')}"
            collection, _, key = holder.partition("/")
            if collection == _USERS:
                if edges == _PERMISSION and key == user_key:
                    return True
            elif collection == _ORGS or await graph.get_edge(
                user_key, _USERS, key, collection, _PERMISSION, transaction, raise_on_error=True,
            ):
                return True
    return bool(await graph.external_memberships_kept([(_USERS, user_key, kb_id)], transaction))


# Kept, and named in the output for a person to look at.
UNCLEAR = frozenset({"no_creator", "creator_not_found", "holder_not_found", "something_else_lets_in", "project_not_checked"})


async def kept_because(
    graph: IGraphDBProvider, org_id: str, kb: dict[str, Any], user_key: str, transaction: str | None = None,
    *, project_owner: str | None = None,
) -> str | None:
    """Why the person's membership of the organization's collection stays; None: it goes. ``project_owner``: who owns the
    project the collection belongs to, when its members are known and have their roles."""
    kb_id, creator = _key(kb), kb.get("createdBy")
    edge = await graph.get_edge(user_key, _USERS, kb_id, _APPS, _MEMBERSHIP, transaction, raise_on_error=True)
    if edge is None:
        return "already_gone"
    if from_elsewhere(edge):
        return "from_elsewhere"
    if not creator:
        return "no_creator"
    user = await _user_at(graph, org_id, user_key, transaction)
    if not user:
        return "holder_not_found"
    if project_owner and user.get("userId") == project_owner:
        return "project_owner"
    role = await graph.get_user_kb_permission(kb_id, user_key, transaction, org_id=org_id)
    if creator in (user_key, user.get("userId")):
        if role or not kb.get("isHidden"):
            return "creator"
    elif not await _user_of(graph, org_id, creator, transaction) and not await _user_at(graph, org_id, creator, transaction):
        return "creator_not_found"
    if not role and await _something_else_lets_in(graph, user_key, kb_id, transaction):
        return "something_else_lets_in"
    if not role and kb.get("isHidden") and not project_owner:
        return "project_not_checked"
    return None


def read_projects(org_id: str, raw: str) -> dict[str, dict[str, Any]]:
    """The projects of the file by the id of their collection, each with the time the file was written ("at")."""
    try:
        data = json.loads(raw)
        at = int(data["at"])
        projects = {
            str(p["collection"]): {"owner": str(p["owner"]), "members": list(p["members"]), "at": at} for p in data["projects"]
        }
        if data["org"] == org_id:
            return projects
    except (ValueError, KeyError, TypeError) as e:
        raise ProjectsFileError("not a file of project-collections") from e
    raise ProjectsFileError("the file is of another organization")


def _own_role(members: list[dict[str, Any]], user: dict[str, Any]) -> str | None:
    """The role the project gives the person themselves on its collection."""
    row = next((m for m in members if m.get("type") == "user" and m.get("id") == user.get("userId")), None)
    return None if row is None else "WRITER" if row.get("role") == "editor" else "READER"


async def _to_settle(
    graph: IGraphDBProvider, org_id: str, kb: dict[str, Any], owner_key: str, members: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], str | None]:
    """Who, beside the project's owner, holds its collection as creator or owner, or is let in by a membership alone though
    the project gives them a role; and why that is unclear, if it is."""
    holders: dict[str, dict[str, Any]] = {}
    creator = kb.get("createdBy")
    if creator:
        found = await _user_of(graph, org_id, creator) or await _user_at(graph, org_id, creator)
        if not found:
            return [], "creator_not_found"
        holders[_key(found)] = found
    for edge in await graph.get_edges_to_node(f"{_APPS}/{_key(kb)}", _PERMISSION, raise_on_error=True):
        holder = edge.get("_from") or f"{edge.get('from_collection')}/{edge.get('from_id')}"
        collection, _, key = holder.partition("/")
        if collection == _USERS and edge.get("role") == "OWNER" and key not in holders:
            user = await _user_at(graph, org_id, key)
            if not user:
                return [], "holder_not_found"
            holders[key] = user
    for edge in await graph.get_edges_to_node(f"{_APPS}/{_key(kb)}", _MEMBERSHIP, raise_on_error=True):
        holder = edge.get("_from") or f"{edge.get('from_collection')}/{edge.get('from_id')}"
        collection, _, key = holder.partition("/")
        if collection == _USERS and key not in holders and not await graph.get_edge(
            key, _USERS, _key(kb), _APPS, _PERMISSION, raise_on_error=True,
        ):
            user = await _user_at(graph, org_id, key)
            if user and _own_role(members, user):
                holders[key] = user
    holders.pop(owner_key, None)
    return list(holders.values()), None


async def _edits_through_a_team(graph: IGraphDBProvider, members: list[dict[str, Any]], user: dict[str, Any]) -> bool:
    """The collection cannot tell such a person from an owner left over."""
    for m in members:
        if m.get("type") == "team" and m.get("role") == "editor" and await graph.get_edge(
            _key(user), _USERS, str(m.get("id")), _TEAMS, _PERMISSION, raise_on_error=True,
        ) is not None:
            return True
    return False


async def remove_leftover_memberships(
    graph: IGraphDBProvider, org_id: str, *, apply: bool = False, limit: int = 100, after: str | None = None,
    projects: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """The organization's memberships that are not the holder's own, removed when ``apply``; stops once it found
    ``limit``. With ``projects`` (:func:`read_projects`) each project's collection first goes to the project's owner."""
    found: list[dict[str, str]] = []
    unclear: list[dict[str, str]] = []
    handed: list[dict[str, Any]] = []
    checked = 0
    not_checked: list[str] = []
    refused: list[str] = []
    settled: dict[str, str] = {}  # collections whose project members have their roles, with the project's owner
    kept: Counter[str] = Counter()
    removed = 0

    def report(*, finished: bool) -> dict[str, Any]:
        return {
            "org": org_id, "applied": apply, "found": found, "removed": removed, "kept": dict(kept), "unclear": unclear,
            "collections_checked": checked, "project_collections_not_checked": not_checked,
            "project_collections_refused": refused, "given_to_project_owner": handed, "after": after, "finished": finished,
        }

    async def remove(kb: dict[str, Any], user_key: str) -> str | None:
        kb_id = _key(kb)
        # Read before the removal: once that is committed, nothing may keep the caches from hearing of it.
        user = await graph.get_document(user_key, _USERS, raise_on_error=True) or {}

        async def write(tx_store: Any) -> str | None:  # noqa: ANN401
            # Locks the organization's collection as it was listed, so its creator cannot change before this commits.
            listed = {"orgId": org_id, "type": _KB, "createdBy": kb.get("createdBy"), "isHidden": kb.get("isHidden")}
            if not await tx_store.lock_app_if_unchanged(kb_id, listed):
                return "changed_meanwhile"
            reason = await kept_because(
                graph, org_id, kb, user_key, tx_store.txn, project_owner=settled.get(kb_id),
            )
            if reason is None:
                await tx_store.batch_delete_edges(
                    [{"from_id": user_key, "from_collection": _USERS, "to_id": kb_id, "to_collection": _APPS}], _MEMBERSHIP,
                )
            return reason

        reason = None
        try:
            reason = await GraphDataStore(graph.logger, graph).execute_idempotent_in_transaction(write, explicit=True)
        finally:
            # Also when it failed: a commit whose answer was lost may have removed it, and the next run finds nothing.
            if reason is None:
                await notify_kb_records_changed(kb_id, org_id)
                await notify_principals_changed(org_id, user_ids=[u for u in [user.get("userId")] if u])
        return reason

    async def give_to_project_owner(kb: dict[str, Any], project: dict[str, Any]) -> dict[str, Any] | None:
        """The collection as it is afterwards, in a dry run as it would be. None, and nothing done: its changes do not fit
        under the limit. They are made together or not at all, as the next run would find it changed since the file."""
        kb_id = _key(kb)
        owner = await _user_of(graph, org_id, project["owner"])
        if not owner or owner.get("isActive") is False:
            unclear.append({"collection": kb_id, "user": project["owner"], "why": "project_owner_not_found"})
            return kb
        others, why = await _to_settle(graph, org_id, kb, _key(owner), project["members"])
        if why:
            unclear.append({"collection": kb_id, "user": str(kb.get("createdBy")), "why": why})
        elif others and int(kb.get("updatedAtTimestamp") or 0) >= project["at"]:
            # It may have gone to another person since, and its project with it: ask again with a new file.
            unclear.append({"collection": kb_id, "user": str(kb.get("createdBy")), "why": "changed_since_the_file"})
            return kb
        elif len(found) + len(handed) + len(others) > limit:
            return None
        else:
            settled[kb_id] = project["owner"]
        skipped = False
        for other in others:
            role = _own_role(project["members"], other)
            if role != "WRITER" and await _edits_through_a_team(graph, project["members"], other):
                unclear.append({"collection": kb_id, "user": _key(other), "why": "may_edit_through_a_team"})
                skipped = True
                continue
            held = (await graph.get_edge(_key(other), _USERS, kb_id, _APPS, _PERMISSION, raise_on_error=True) or {}).get("role")
            if held != "OWNER":
                # A role given to them stays, and without one the file gives none.
                if role and not held:
                    unclear.append({"collection": kb_id, "user": _key(other), "why": "member_without_a_role"})
                role = held
            created = kb.get("createdBy") in (_key(other), other.get("userId"))
            if not apply:
                kb = {**kb, "createdBy": project["owner"]} if created else kb
            else:
                try:
                    kb = {**kb, **await give_back_item(
                        graph, _key(owner), _key(other), kb,
                        {"c": _APPS, "id": kb_id, "heirRole": role,
                         "set": {"createdBy": project["owner"]} if created else {}},
                    )}
                except ItemChanged:
                    unclear.append({"collection": kb_id, "user": _key(other), "why": "changed_since_the_file"})
                    del settled[kb_id]  # refused as a whole: whose it is now is not known
                    return kb
                finally:
                    await notify_kb_records_changed(kb_id, org_id)
                    await notify_principals_changed(org_id, user_ids=[u for u in (project["owner"], other.get("userId")) if u])
            handed.append({"collection": kb_id, "from": _key(other), "to": _key(owner), "role": role})
        if skipped:
            refused.append(kb_id)
        return kb

    kbs = {_key(kb): kb for kb in await graph.get_nodes_by_filters(_APPS, {"orgId": org_id, "type": _KB}, raise_on_error=True)}
    keys = sorted(k for k in kbs if k and (after is None or k > after))
    for start in range(0, len(keys), PAGE_SIZE):
        page = keys[start:start + PAGE_SIZE]
        members = await graph.edge_neighbors(_APPS, page, match=EdgeSpec(_MEMBERSHIP, "in", _USERS))
        for kb_id in page:
            if len(found) + len(handed) >= limit:
                return report(finished=False)
            hidden = kbs[kb_id].get("isHidden") is True
            if hidden and kb_id not in (projects or {}):
                not_checked.append(kb_id)
            elif hidden and projects:
                kb = await give_to_project_owner(kbs[kb_id], projects[kb_id])
                if kb is None:
                    return report(finished=False)
                kbs[kb_id] = kb
                if kb_id not in settled:
                    refused.append(kb_id)
            for holder in sorted(set(members.get(kb_id, []))):
                user_key = holder.partition("/")[2]
                if not apply and any((h["collection"], h["from"]) == (kb_id, user_key) for h in handed):
                    continue  # goes with what is listed there
                reason = await kept_because(graph, org_id, kbs[kb_id], user_key, project_owner=settled.get(kb_id))
                if reason is None and len(found) + len(handed) >= limit:
                    return report(finished=False)
                if reason is None and apply:
                    reason = await remove(kbs[kb_id], user_key)
                    removed += reason is None
                if reason is None:
                    found.append({"collection": kb_id, "user": user_key})
                else:
                    kept[reason] += 1
                    if reason in UNCLEAR:
                        unclear.append({"collection": kb_id, "user": user_key, "why": reason})
            checked += 1
            after = kb_id
    return report(finished=True)


async def finish_give_backs(
    graph: IGraphDBProvider, config_service: ConfigurationService, org_id: str, *, apply: bool = False,
) -> dict[str, Any]:
    """Restored people whose items did not all come back: an active user whose hand-over record is still there. With
    ``apply`` the give-back runs again; what the record says of a project's collection stays, ``--projects`` settles those."""
    result: dict[str, Any] = {"not_given_back": [], "given_back": 0}
    folder = f"{HANDOVER_DIRECTORY}{org_id}/"
    for key in sorted(await config_service.list_keys_in_directory(folder)):
        user_id = key.removeprefix(folder)
        user = await _user_of(graph, org_id, user_id)
        if not user or user.get("isActive") is not True:
            continue  # still removed: the record waits for a restore or the purge
        error = None
        if apply:
            try:
                result["given_back"] += await give_back_handover(
                    graph, config_service, org_id, user_id, _key(user), projects_to_follow=True,
                )
            except Exception as e:  # named in the output; the other people go on
                error = type(e).__name__
        record = await config_service.get_config(key, use_cache=False, raise_on_error=True)
        items = record.get("items") or [] if isinstance(record, dict) else []
        if items:
            left = {"user": user_id, "items": [f"{i.get('c')}/{i.get('id')}" for i in items]}
            result["not_given_back"].append({**left, "error": error} if error else left)
    return result


def _positive(raw: str) -> int:
    n = int(raw)
    if n < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return n


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.scripts.leftover_memberships",
        description="Find collection memberships that are not the person's own; dry run unless --apply.",
    )
    parser.add_argument("--org", required=True, help="the one organization to check")
    parser.add_argument("--projects", type=Path, default=None, help="the file project-collections.js wrote for this organization")
    parser.add_argument("--apply", action="store_true", help="remove them (default: dry run)")
    parser.add_argument("--limit", type=_positive, default=100, help="stop after this many changes")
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
    try:
        projects = read_projects(args.org, args.projects.read_text(encoding="utf-8")) if args.projects else None
    except (OSError, ProjectsFileError) as exc:
        sys.stderr.write(json.dumps({"error": str(exc)}) + "\n")
        return EXIT_FAILED
    from app.containers.indexing import IndexingAppContainer
    from app.core.org_context import for_org

    container = IndexingAppContainer.init("leftover_memberships")
    logger = container.logger()
    graph = await container.graph_provider()
    try:
        with for_org(args.org, job="leftover_memberships"):
            # An unknown one has no collections, which would look like nothing to repair.
            if not await graph.get_document(args.org, _ORGS, raise_on_error=True):
                sys.stderr.write(json.dumps({"error": "the organization does not exist"}) + "\n")
                return EXIT_FAILED
            if args.apply:
                await _clear_caches_of_other_services(graph, container.config_service(), logger)
            # First, so that what comes back is no leftover below.
            unfinished = await finish_give_backs(graph, container.config_service(), args.org, apply=args.apply)
            result = await remove_leftover_memberships(
                graph, args.org, apply=args.apply, limit=args.limit, after=args.after, projects=projects,
            ) | unfinished
        sys.stdout.write(json.dumps(result) + "\n")
        left = []
        if count := len(result["not_given_back"]):
            left.append(
                f"NOT GIVEN BACK: {count} restored people do not have everything back. --apply gives it back; for a "
                "project's collection use --projects, or invite the person again.\n",
            )
        if count := len(result["project_collections_not_checked"]):
            left.append(
                f"NOT CHECKED: {count} collection(s) of projects. Run project-collections.js for this organization, "
                "and this command again with --projects.\n",
            )
        if count := len(result["project_collections_refused"]):
            left.append(f"REFUSED: {count} collection(s) of projects in the file. The reasons are under \"unclear\".\n")
        if not result["finished"]:
            left.append("NOT FINISHED: stopped at the limit. Go on with --after and the printed \"after\", or a larger --limit.\n")
        sys.stderr.write("".join(left))
        # Not something this command can finish, so it does not change the exit code.
        if count := sum(entry["why"] == "member_without_a_role" for entry in result["unclear"]):
            sys.stderr.write(
                f"WITHOUT A ROLE: {count} member(s) of projects have no role on the project's collection. Each gets it once "
                "the project's owner opens the project's files.\n",
            )
        return EXIT_NOT_ALL_CHECKED if left else 0
    except Exception as exc:
        logger.exception("leftover_memberships.failed")
        sys.stderr.write(json.dumps({"error": type(exc).__name__}) + "\n")
        return EXIT_FAILED
    finally:
        await graph.disconnect()


if __name__ == "__main__":
    sys.exit(asyncio.run(_main(sys.argv[1:])))
