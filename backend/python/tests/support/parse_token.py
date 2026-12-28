"""The parse service token for tests that reach Docling's routes over ASGI, signed with a test secret.

``SecretsConfig`` is a config service that holds only that secret, so code that mints the token
(``table_structure_token``) mints one the route admits; ``docling_accepts_tokens`` points the real Docling app's auth at
it for the duration of a ``with``.
"""
from __future__ import annotations

import logging
from contextlib import contextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import patch

import app.services.docling.docling_service as docling_service
from app.api.middlewares import auth as auth_module

if TYPE_CHECKING:
    from collections.abc import Iterator

SCOPED_SECRET = "scoped-secret-for-tests-0123456789abcdef"
TEST_ORG = "org-1"
JWT_SECRET = "session-secret-for-tests-0123456789abcdef"


class SecretsConfig:
    async def get_config(self, key, **kwargs) -> dict[str, object]:
        if key == auth_module.REPLAY_STATE_KEY:
            return {"state": "done", "at": 1, "instance": "node-1"}
        return {"jwtSecret": JWT_SECRET, "scopedJwtSecret": SCOPED_SECRET}


@contextmanager
def docling_accepts_tokens() -> Iterator[None]:
    container = SimpleNamespace(logger=lambda: logging.getLogger("test-docling"), config_service=SecretsConfig)
    with patch.object(docling_service.app, "container", container, create=True):
        yield


async def parse_token() -> str:
    """A token ``docling_accepts_tokens`` admits, minted the way the table clients' caller mints it."""
    from app.core.org_context import for_org
    from app.modules.parsers.pdf.table_hybrid_client import table_structure_token

    with for_org(TEST_ORG, job="test"):
        return await table_structure_token(SecretsConfig())
