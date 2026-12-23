"""Files of a shared chat: a chat attachment, or a file made in a chat, that someone else owns.

Opening a shared chat leaves the reader a READER edge on its files. The edge says which files to ask about and grants
nothing by itself: whether the reader may open one is asked of Node each time, by the rule that opens the chat. So
every way out of a chat ends its files too, a team or a project left behind included, with nothing to clean up.
Their own file, and one shared with them directly, need no question.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.config.constants.service import TokenScopes
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.modules.authz.chat_content_access import get_chat_content_access
from app.utils.concurrency import GRAPH_FANOUT_CONCURRENCY, gather_with_concurrency

if TYPE_CHECKING:
    from collections.abc import Awaitable, Collection, Iterable

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

__all__ = ["CHAT_FILE", "closed_chat_files", "without_closed_chat_files"]

# Set on an access row of a record outside every App that is a chat attachment or an artifact.
CHAT_FILE = "chatFile"

READABLE_FILES_PATH = "/api/v1/conversations/internal/files/readable"
# As Node's READABLE_CHAT_FILES_MAX.
_ASK_CHUNK = 200
# A reader waits on it, so it gives up well before the janitor's calls do.
_ASK_TIMEOUT_SECONDS = 10.0

_USERS = CollectionNames.USERS.value
_RECORDS = CollectionNames.RECORDS.value


async def without_closed_chat_files(
    graph: IGraphDBProvider, user_key: str, org_id: str, rows: list[dict[str, Any]], transaction: str | None = None,
) -> list[dict[str, Any]]:
    """The access check's ``rows`` without the files of chats the user can no longer open."""
    files = [str(row["id"]) for row in rows if row.get(CHAT_FILE)]
    # Where graph edges grant no chat content, the installed access decides these files instead of the check.
    if not files or not get_chat_content_access().graph_grants_chat_content:
        return rows
    # Without the user's key no one can say whose grant opened a file.
    closed = await closed_chat_files(graph, user_key, org_id, files, transaction) if user_key else set(files)
    return [row for row in rows if row["id"] not in closed]


async def closed_chat_files(
    graph: IGraphDBProvider, user_key: str, org_id: str, record_ids: Iterable[str], transaction: str | None = None,
) -> set[str]:
    """Of chat files the user holds a grant on, those only a chat gave them and no chat opens to them now.

    Raises ``PermissionVerificationUnavailableError`` when the graph or Node can't say: never an answer."""
    try:
        return await _closed(graph, user_key, org_id, list(dict.fromkeys(record_ids)), transaction)
    except PermissionVerificationUnavailableError:
        raise
    except Exception as exc:
        raise PermissionVerificationUnavailableError() from exc


async def _closed(
    graph: IGraphDBProvider, user_key: str, org_id: str, record_ids: list[str], transaction: str | None,
) -> set[str]:
    from app.services.artifact_registry.access import is_direct_share
    from app.services.chat_attachments.uploads import (
        UPLOADER_USER_FIELD,
        recorded_uploader,
    )

    def edges_of(record_id: str) -> Awaitable[list[dict[str, Any]]]:
        return graph.get_edges_to_node(
            f"{_RECORDS}/{record_id}", CollectionNames.PERMISSION.value, transaction, raise_on_error=True,
        )

    # One transaction's statements can't run side by side.
    found = await gather_with_concurrency(1 if transaction else GRAPH_FANOUT_CONCURRENCY, *map(edges_of, record_ids))
    owners: dict[str, str | None] = {}
    for record_id, edges in zip(record_ids, found, strict=True):
        by_user = {key: edge for edge in edges if (key := _user_key_of(edge))}
        own = by_user.get(user_key)
        if own and own.get("role") == "READER" and not is_direct_share(own):
            owners[record_id] = next((key for key, edge in by_user.items() if edge.get("role") == "OWNER"), None)
    if not owners:
        return set()

    people = {
        str(row["id"]): row["userId"]
        for row in await _by_id(
            graph, _USERS, {user_key, *(key for key in owners.values() if key)}, "userId", transaction,
        )
        if row.get("userId")
    }
    made_in = {
        str(row["id"]): row["conversationId"]
        for row in await _by_id(graph, CollectionNames.ARTIFACTS.value, owners, "conversationId", transaction)
        if row.get("conversationId")
    }
    owner_ids = {record_id: people[owner] for record_id, owner in owners.items() if owner in people}
    # Once a removed person's account is gone, only the record still says whose file it was.
    for row in await _by_id(graph, _RECORDS, owners.keys() - owner_ids.keys(), UPLOADER_USER_FIELD, transaction):
        if uploader := recorded_uploader(row):
            owner_ids[str(row["id"])] = uploader
    files = [
        {
            "recordId": record_id,
            "ownerId": owner_id,
            **({"conversationId": made_in[record_id]} if record_id in made_in else {}),
        }
        for record_id, owner_id in owner_ids.items()
    ]
    if user_key not in people or not files:
        return set(owners)
    teams = [str(row["teamId"]) for row in await graph.get_user_team_roles(user_key, org_id)]
    return set(owners) - await _open_now(graph, org_id, people[user_key], teams, files)


async def _open_now(
    graph: IGraphDBProvider, org_id: str, reader_id: str, teams: list[str], files: list[dict[str, str]],
) -> set[str]:
    from app.services.janitor.node_call import post_to_node

    readable: set[str] = set()
    for start in range(0, len(files), _ASK_CHUNK):
        async with asyncio.timeout(_ASK_TIMEOUT_SECONDS):
            answer = await post_to_node(
                graph.config_service, org_id, TokenScopes.CONVERSATION_FILE_READERS, READABLE_FILES_PATH,
                {"readerId": reader_id, "teamIds": teams, "files": files[start : start + _ASK_CHUNK]},
            )
        readable |= set(answer["readable"])
    return readable


async def _by_id(
    graph: IGraphDBProvider, collection: str, ids: Collection[str], field: str, transaction: str | None,
) -> list[dict[str, Any]]:
    if not ids:
        return []
    rows = await graph.get_nodes_by_field_in(
        collection, "id", sorted(ids), return_fields=["id", field], transaction=transaction, raise_on_error=True,
    )
    return [{**row, "id": row.get("id") or row.get("_key")} for row in rows]


def _user_key_of(edge: dict[str, Any]) -> str | None:
    """The key of the user an edge comes from, None for another holder; ArangoDB names both ends in ``_from``."""
    collection, _, key = str(edge.get("_from") or f"{edge.get('from_collection')}/{edge.get('from_id')}").partition("/")
    return key if collection == _USERS and key else None
