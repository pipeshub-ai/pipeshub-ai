"""A shared chat's files open while the chat opens, against a real PostgreSQL.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""

from __future__ import annotations

import pytest

from tests.integration.graph_db.shared_chat_files_support import ChatFiles, check
from tests.support.shared_chats import SharedChats

pytestmark = pytest.mark.integration


async def test_a_shared_chats_files_open_while_the_chat_opens(orgs, org_ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    made = orgs()
    with org_ctx(made.org):
        world = ChatFiles(made.p, made.org)
        await world.seed()
        await check(world, SharedChats(monkeypatch))
