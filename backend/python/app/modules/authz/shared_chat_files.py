"""Files of a shared chat: a chat attachment, or a file made in a chat, that someone else owns.

Opening a shared chat leaves the reader a READER edge on its files. The edge says which files to ask about and grants
nothing by itself: whether the reader may open one is asked of Node each time, by the rule that opens the chat. So
every way out of a chat ends its files too, a team or a project left behind included, with nothing to clean up.
Their own file, and one shared with them directly, need no question.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any, NamedTuple, TypeVar

from app.config.constants.arangodb import CollectionNames
from app.config.constants.service import TokenScopes
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.modules.authz.chat_content_access import get_chat_content_access
from app.utils.concurrency import GRAPH_FANOUT_CONCURRENCY, gather_with_concurrency

if TYPE_CHECKING:
    from collections.abc import Awaitable, Collection, Iterable

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

__all__ = ["CHAT_FILE", "ClosedChatFiles", "closed_chat_files", "without_closed_chat_files"]

logger = logging.getLogger(__name__)

# Set on an access row of a record outside every App that is a chat attachment or an artifact.
CHAT_FILE = "chatFile"

READABLE_FILES_PATH = "/api/v1/conversations/internal/files/readable"
# As Node's READABLE_CHAT_FILES_MAX.
_ASK_CHUNK = 200
# A reader waits on it, so it gives up well before the janitor's calls do.
_ASK_TIMEOUT_SECONDS = 10.0

_T = TypeVar("_T")

_USERS = CollectionNames.USERS.value
_RECORDS = CollectionNames.RECORDS.value


class ClosedChatFiles(NamedTuple):
    """The files not open to the user."""

    #: Every file to leave out, the undecided ones included.
    closed: set[str]
    #: Files in more chats than Node looks through. A list leaves them out; whoever is asked to open one says that
    #: access could not be checked, never "no".
    undecided: set[str]


async def without_closed_chat_files(
    graph: IGraphDBProvider, user_key: str, org_id: str, rows: list[dict[str, Any]], transaction: str | None = None,
    *, timeout: float | None = None,
) -> tuple[list[dict[str, Any]], frozenset[str]]:
    """The access check's ``rows`` without the files of chats the user can no longer open, and the ids left out
    undecided. ``timeout`` as in ``check_access``."""
    files = [str(row["id"]) for row in rows if row.get(CHAT_FILE)]
    if not files:
        return rows, frozenset()
    # Without the user's key no one can say whose grant opened a file.
    if not user_key:
        closed, undecided = set(files), set[str]()
    elif not get_chat_content_access().graph_grants_chat_content:
        # A chat's grant counts for nothing there: its callers ask the installed access about these files.
        closed, undecided = set(await _held_through_a_chat(graph, user_key, files, transaction, timeout)), set[str]()
    else:
        closed, undecided = await closed_chat_files(graph, user_key, org_id, files, transaction, timeout=timeout)
    return [row for row in rows if row["id"] not in closed], frozenset(undecided)


async def closed_chat_files(
    graph: IGraphDBProvider, user_key: str, org_id: str, record_ids: Iterable[str], transaction: str | None = None,
    *, timeout: float | None = None, ask_about_all: bool = False,
) -> ClosedChatFiles:
    """Of chat files the user holds a grant on, those only a chat gave them and no chat opens to them now. ``timeout``:
    seconds to wait for each read and for each answer of Node's (a transaction's reads keep its own limit).
    ``ask_about_all``: every read and the question to Node are about every id, each in one statement, for a caller with many. The
    answer is the same.

    Raises ``PermissionVerificationUnavailableError`` when the graph or Node can't say: never an answer."""
    try:
        found = await _closed(graph, user_key, org_id, list(dict.fromkeys(record_ids)), transaction, timeout, ask_about_all=ask_about_all)
    except PermissionVerificationUnavailableError:
        raise
    except Exception as exc:
        raise PermissionVerificationUnavailableError() from exc
    if found.undecided:
        logger.warning("Files in too many chats to check who may open them: %d", len(found.undecided))
    return found


async def _read(statement: Awaitable[_T], transaction: str | None, timeout: float | None) -> _T:
    async with asyncio.timeout(None if transaction else timeout):
        return await statement


async def _held_through_a_chat(
    graph: IGraphDBProvider, user_key: str, record_ids: list[str], transaction: str | None, timeout: float | None,
    *, in_one: bool = False,
) -> dict[str, str | None]:
    """Of ``record_ids``, those that only a chat gave the user, each with its owner's key: none of the user's edges onto
    it is an owner's or a direct share. All of them count, as no store promises which of two comes first. ``in_one``: read
    by one statement and not by one for each."""
    from app.services.artifact_registry.access import is_direct_share

    def edges_of(record_id: str) -> Awaitable[list[dict[str, Any]]]:
        return _read(graph.get_edges_to_node(
            f"{_RECORDS}/{record_id}", CollectionNames.PERMISSION.value, transaction, raise_on_error=True,
        ), transaction, timeout)

    if in_one:
        grants = await _read(graph.get_record_grants(record_ids, transaction), transaction, timeout)
        found = [grants.get(record_id) or [] for record_id in record_ids]
    else:
        # One transaction's statements can't run side by side.
        found = await gather_with_concurrency(1 if transaction else GRAPH_FANOUT_CONCURRENCY, *map(edges_of, record_ids))
    owners: dict[str, str | None] = {}
    for record_id, edges in zip(record_ids, found, strict=True):
        of_users = [(key, edge) for edge in edges if (key := _user_key_of(edge))]
        own = [edge for key, edge in of_users if key == user_key]
        if own and all(edge.get("role") == "READER" and not is_direct_share(edge) for edge in own):
            owners[record_id] = next((key for key, edge in of_users if edge.get("role") == "OWNER"), None)
    return owners


async def _closed(
    graph: IGraphDBProvider, user_key: str, org_id: str, record_ids: list[str], transaction: str | None,
    timeout: float | None, *, ask_about_all: bool,
) -> ClosedChatFiles:
    from app.services.chat_attachments.uploads import (
        UPLOADER_USER_FIELD,
        recorded_uploader,
    )

    owners = await _held_through_a_chat(graph, user_key, record_ids, transaction, timeout, in_one=ask_about_all)
    if not owners and not ask_about_all:
        return ClosedChatFiles(set(), set())

    people = {
        str(row["id"]): row["userId"]
        for row in await _by_id(
            graph, _USERS, {user_key, *(key for key in owners.values() if key)}, "userId", transaction, timeout,
        )
        if row.get("userId")
    }
    made_in = {
        str(row["id"]): row["conversationId"]
        for row in await _by_id(graph, CollectionNames.ARTIFACTS.value, record_ids if ask_about_all else owners, "conversationId", transaction, timeout)
        if row.get("conversationId")
    }
    owner_ids = {record_id: people[owner] for record_id, owner in owners.items() if owner in people}
    # Once a removed person's account is gone, only the record still says whose file it was.
    unnamed = owners.keys() - owner_ids.keys()
    for row in await _by_id(graph, _RECORDS, record_ids if ask_about_all else unnamed, UPLOADER_USER_FIELD, transaction, timeout):
        if str(row["id"]) in unnamed and (uploader := recorded_uploader(row)):
            owner_ids[str(row["id"])] = uploader
    files = [
        {
            "recordId": record_id,
            "ownerId": owner_id,
            **({"conversationId": made_in[record_id]} if record_id in made_in else {}),
        }
        for record_id, owner_id in owner_ids.items()
    ]
    if ask_about_all:  # as the reader's own: what Node says of them must not be used
        files += [{"recordId": rid, "ownerId": people.get(user_key, user_key)} for rid in record_ids if rid not in owner_ids]
    if user_key not in people or not files:
        return ClosedChatFiles(set(owners), set())
    roles = await _read(graph.get_user_team_roles(user_key, org_id, transaction=transaction), transaction, timeout)
    teams = [str(row["teamId"]) for row in roles]
    readable, undecided = await _open_now(graph, org_id, people[user_key], teams, files, timeout)
    # Node answers for the owner it was told. A file whose owner nothing names was asked about under the reader's name, if at all.
    readable &= owner_ids.keys()
    return ClosedChatFiles(set(owners) - readable, (undecided & owner_ids.keys()) - readable)


async def _open_now(
    graph: IGraphDBProvider, org_id: str, reader_id: str, teams: list[str], files: list[dict[str, str]],
    timeout: float | None,
) -> tuple[set[str], set[str]]:
    """The files a chat opens to the reader now, and those Node could not decide."""
    from app.services.janitor.node_call import post_to_node

    wait = _ASK_TIMEOUT_SECONDS if timeout is None else min(timeout, _ASK_TIMEOUT_SECONDS)
    readable: set[str] = set()
    undecided: set[str] = set()
    for start in range(0, len(files), _ASK_CHUNK):
        async with asyncio.timeout(wait):
            answer = await post_to_node(
                graph.config_service, org_id, TokenScopes.CONVERSATION_FILE_READERS, READABLE_FILES_PATH,
                {"readerId": reader_id, "teamIds": teams, "files": files[start : start + _ASK_CHUNK]},
            )
        readable |= set(answer["readable"])
        undecided |= set(answer["undecided"])
    return readable, undecided


async def _by_id(
    graph: IGraphDBProvider, collection: str, ids: Collection[str], field: str, transaction: str | None,
    timeout: float | None,
) -> list[dict[str, Any]]:
    if not ids:
        return []
    rows = await _read(graph.get_nodes_by_field_in(
        collection, "id", sorted(ids), return_fields=["id", field], transaction=transaction, raise_on_error=True,
    ), transaction, timeout)
    return [{**row, "id": row.get("id") or row.get("_key")} for row in rows]


def _user_key_of(edge: dict[str, Any]) -> str | None:
    """The key of the user an edge comes from, None for another holder; ArangoDB names both ends in ``_from``."""
    collection, _, key = str(edge.get("_from") or f"{edge.get('from_collection')}/{edge.get('from_id')}").partition("/")
    return key if collection == _USERS and key else None
