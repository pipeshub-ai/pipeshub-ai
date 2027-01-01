"""Generation 2 of the mails rule on a real graph store, shared by the Neo4j, ArangoDB and PostgreSQL tests.

A generation-1 writer and a generation-2 writer update the same mails during a rolling deploy; each keeps what the other
stored, and a value outside the rule's bounds is refused with nothing written.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.models.mail_state import MAIL_ATTACHMENT_NAMES_STORED_MAX

if TYPE_CHECKING:
    from collections.abc import Awaitable

MAILS = CollectionNames.MAILS.value
STATE = {
    "isRead": False, "flagStatus": "FLAGGED", "importance": "HIGH", "attachmentNames": ["plan.pdf", "budget.xlsx"],
    "listId": "announce.example.com", "recipientsPartial": True,
}


def gen1_mail(key: str) -> dict[str, Any]:
    return {
        "_key": key, "threadId": f"{key}-thread", "isParent": False, "subject": "Q3 plan",
        "fromAddress": "ada@example.com", "fromDomain": "example.com", "toAddresses": ["bo@example.org"],
        "recipientDomains": ["example.org"], "hasAttachments": True,
    }


def _state_of(doc: dict[str, Any] | None) -> dict[str, Any]:
    assert doc is not None
    return {name: doc[name] for name in STATE if name in doc}


async def _refused(write: Awaitable[Any]) -> bool:
    """Neo4j and PostgreSQL raise the validator's error; ArangoDB's batch write answers False for a document it refused."""
    try:
        return not await write
    except Exception as error:  # each store names its own error class
        return "schema" in str(error).lower()


async def run_scenario(provider: Any, org: str) -> None:  # noqa: ANN401
    old, new = f"{org}-old-first", f"{org}-new-first"

    # The older writer stores a mail; the newer writer then adds the state to it, and the older writer updates it again.
    await provider.batch_upsert_nodes([gen1_mail(old)], MAILS)
    assert _state_of(await provider.get_document(old, MAILS)) == {}, "absent is unknown, never a stored null"
    assert await provider.batch_upsert_nodes([{**gen1_mail(old), **STATE}], MAILS)
    assert await provider.update_node(old, MAILS, {"subject": "Q3 plan (v2)", "toAddresses": ["bo@example.org", "cy@example.org"]})
    stored = await provider.get_document(old, MAILS)
    assert stored is not None and stored["subject"] == "Q3 plan (v2)"
    assert _state_of(stored) == STATE, "the older writer's update keeps the state it does not know"

    # The newer writer creates a mail with known-empty answers, which differ from absent.
    await provider.batch_upsert_nodes([{**gen1_mail(new), "isRead": True, "flagStatus": "NONE", "attachmentNames": [], "recipientsPartial": False}], MAILS)
    assert _state_of(await provider.get_document(new, MAILS)) == {
        "isRead": True, "flagStatus": "NONE", "attachmentNames": [], "recipientsPartial": False,
    }

    # Outside the bounds: refused, and the stored mail is unchanged, every field of it (a partial write would show).
    before = await provider.get_document(old, MAILS)
    for bad in (
        {"attachmentNames": [f"f{i}.pdf" for i in range(MAIL_ATTACHMENT_NAMES_STORED_MAX + 1)]},
        {"flagStatus": "flagged"},
        {"listId": "l" * 256},
        {"recipientsPartial": "yes"},
    ):
        assert await _refused(provider.batch_upsert_nodes([{**gen1_mail(old), **bad}], MAILS))
        assert await provider.get_document(old, MAILS) == before
