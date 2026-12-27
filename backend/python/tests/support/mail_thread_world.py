"""One scenario for a mail thread against a real graph store, shared by the Neo4j, ArangoDB and PostgreSQL tests.

Two connectors each hold their own copy of one mailbox. The Outlook personal connector finds the stored mail that a
reply of a later sync answers, in its own copy, and ``mail_thread`` lists the thread in the order it was sent.
"""
from __future__ import annotations

import base64
import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from app.config.constants.arangodb import Connectors
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.connectors.sources.microsoft.outlook_individual.connector import (
    OutlookIndividualConnector,
)
from app.models.entities import MailRecord, RecordType
from app.utils.mail_thread import mail_thread
from tests.integration.graph_db.test_record_organizations_real_backends import _base
from tests.support.record_access import InMemoryRecordAccess

logger = logging.getLogger(__name__)


def conversation_index(*replies: int) -> str:
    """Exchange's: 22 bytes for the first mail of a conversation, and five more for each reply on the way to this one."""
    return base64.b64encode(bytes(22) + b"".join(bytes([n]) * 5 for n in replies)).decode()


def mail(org: str, key: str, index: str, sent: int, *, connector: str = "mine", deleted: bool = False) -> MailRecord:
    base = {
        **_base(org, key, "rg"), "connector_id": f"{org}-{connector}", "connector_name": Connectors.OUTLOOK_INDIVIDUAL,
        "is_deleted": deleted,
    }
    return MailRecord(
        record_name=key, record_type=RecordType.MAIL, thread_id=f"{org}-thread", conversation_index=index,
        from_email=f"{key}@example.com", internet_message_id=f"<{key}>", **{**base, "source_created_at": sent},
    )


def personal_connector(provider: Any, org: str) -> OutlookIndividualConnector:  # noqa: ANN401
    connector = OutlookIndividualConnector.__new__(OutlookIndividualConnector)
    connector.logger, connector.connector_id = logger, f"{org}-mine"
    connector.data_store_provider = GraphDataStore(logger, provider)
    return connector


async def run_scenario(provider: Any, org: str) -> None:  # noqa: ANN401
    first, reply, second = conversation_index(), conversation_index(1), conversation_index(1, 2)
    await provider.batch_upsert_records([
        mail(org, "a-copy", first, 1000, connector="theirs"),
        mail(org, "reply", reply, 2000),
        mail(org, "first", first, 1000),
        mail(org, "in-the-trash", second, 3000, deleted=True),
    ])

    find = personal_connector(provider, org)._find_parent_by_conversation_index_from_db
    user = SimpleNamespace(email="me@example.com")
    assert await find(reply, f"{org}-thread", org, user) == f"{org}-first"
    assert await find(second, f"{org}-thread", org, user) == f"{org}-reply"
    assert await find(reply, f"{org}-other-thread", org, user) is None

    access = InMemoryRecordAccess().readable(
        "me", org, *(f"{org}-{key}" for key in ("first", "reply", "a-copy", "in-the-trash")),
    )
    with patch.multiple(provider, check_access=access.check_access, get_user_by_user_id=access.get_user_by_user_id):
        thread = await mail_thread(provider, f"{org}-reply", org, "me")
    assert [(m.id, m.name, m.sender, m.sent_at) for m in thread] == [
        (f"{org}-first", "first", "first@example.com", 1000), (f"{org}-reply", "reply", "reply@example.com", 2000),
    ]
