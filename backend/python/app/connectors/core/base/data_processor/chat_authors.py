"""Authors of chat records stored before their connector linked every writer as ``AUTHORED_BY``.

A chat record is a run of messages; its connector now links each writer that resolves to a person as an author. Records
stored before that hold the writers only as ``INVOLVED_IN`` (member -> record). ``backfill_chat_authors`` copies those
members to ``AUTHORED_BY`` (record -> member) on every record that has no author edge yet, page by page, and stamps the
connector when it has passed every record. Until the stamp is there an author count over the connector is a lower bound.

Only people are copied: a member node that is a service account stays involved, as the connector's writer links no app as
an author. The copy reads edges, not the messages, so it cannot tell a writer it could not link from no writer at all: a
per-record mark of authors that may lack an edge belongs to the linker, which has the writers in hand, and the copy leaves
it unwritten (unknown) on every record it touches.
"""

from __future__ import annotations

from app.config.constants.arangodb import Connectors

# The connectors whose chat records name every writer as author.
CHAT_AUTHOR_WRITERS: frozenset[str] = frozenset({Connectors.SLACK.value, Connectors.SLACK_WORKSPACE.value})

# The connector node's properties: the last record id the backfill has passed, the process paging it and when that hold
# runs out (store clock, ms), and the version written in the same unit as the last page.
CHAT_AUTHORS_CURSOR_FIELD = "chatAuthorsCursor"
CHAT_AUTHORS_CLAIM_FIELD = "chatAuthorsClaim"
CHAT_AUTHORS_CLAIM_UNTIL_FIELD = "chatAuthorsClaimUntil"
CHAT_AUTHORS_VERSION_FIELD = "chatAuthorsVersion"
# What the store's pass writes once it has copied every older record's authors.
CHAT_AUTHORS_COPIED_VERSION = 1
# What the record query asks for: copied, and every chat record of the connector carries ``authorsPartial``
# (``chat_author_backfill``). A record no write has marked since cannot be settled without re-reading the source, so a
# connector that still holds one keeps the copied stamp, and its author answers their line.
CHAT_AUTHORS_VERSION = 2
# Every stamp the copy pass has reached: a claim on a connector stamped with one pages nothing, so a process that read the
# stamp before another settled it never pages the connector again or writes the copied stamp over the settled one.
CHAT_AUTHORS_COPIED_VERSIONS = (CHAT_AUTHORS_COPIED_VERSION, CHAT_AUTHORS_VERSION)

# A stopped process's hold runs out after this, so another process takes the backfill over at the cursor.
CHAT_AUTHORS_CLAIM_TTL_MS = 120_000
# Records read per page: one unit of work that fits a store timeout at any connector size.
CHAT_AUTHORS_PAGE_SIZE = 500


def writes_chat_authors(connector_name: object) -> bool:
    """Whether the records of ``connector_name`` (as stored) name every writer of a chat record as author."""
    return str(getattr(connector_name, "value", connector_name) or "") in CHAT_AUTHOR_WRITERS


__all__ = [
    "CHAT_AUTHORS_CLAIM_FIELD",
    "CHAT_AUTHORS_CLAIM_TTL_MS",
    "CHAT_AUTHORS_CLAIM_UNTIL_FIELD",
    "CHAT_AUTHORS_COPIED_VERSION",
    "CHAT_AUTHORS_COPIED_VERSIONS",
    "CHAT_AUTHORS_CURSOR_FIELD",
    "CHAT_AUTHORS_PAGE_SIZE",
    "CHAT_AUTHORS_VERSION",
    "CHAT_AUTHORS_VERSION_FIELD",
    "CHAT_AUTHOR_WRITERS",
    "writes_chat_authors",
]
