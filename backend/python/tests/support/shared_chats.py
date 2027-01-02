"""What Node answers when the access check asks which files of shared chats a person may open."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.config.constants.service import TokenScopes
from app.modules.authz import shared_chat_files
from app.modules.authz.chat_content_access import NoChatContentAccess
from app.modules.authz.shared_chat_files import READABLE_FILES_PATH

if TYPE_CHECKING:
    import pytest


class SharedChats:
    """Stands in for Node's route: ``opens`` holds the (org, reader's user id, record id) a live chat opens now,
    ``undecided`` the record ids that are in more chats than it looks through, ``held_for`` the one owner a record's chats
    hold it for, as Node opens a file only through a chat that holds it for the owner it is told (none said: any). The check asks Node only where a chat's
    grant counts, so that access is set here and not taken from what the build installs."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.opens: set[tuple[str, str, str]] = set()
        self.undecided: set[str] = set()
        self.held_for: dict[str, str] = {}
        self.asked: list[dict[str, Any]] = []
        self.failure: BaseException | None = None
        monkeypatch.setattr(shared_chat_files, "get_chat_content_access", NoChatContentAccess)
        monkeypatch.setattr("app.services.janitor.node_call.post_to_node", self._answer)

    async def _answer(
        self, _config: object, org_id: str, scope: TokenScopes, path: str, body: dict[str, Any],
    ) -> dict[str, list[str]]:
        assert (scope, path) == (TokenScopes.CONVERSATION_FILE_READERS, READABLE_FILES_PATH)
        self.asked.append({"orgId": org_id, **body})
        if self.failure:
            raise self.failure
        asked = [f["recordId"] for f in body["files"] if self.held_for.get(f["recordId"], f["ownerId"]) == f["ownerId"]]
        return {
            "readable": [rid for rid in asked if (org_id, body["readerId"], rid) in self.opens],
            "undecided": [rid for rid in asked if rid in self.undecided],
        }
