"""For tests of a service account agent's credential routes that are about something else than who may set them."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

if TYPE_CHECKING:
    from collections.abc import Iterator


def caller_administers_the_org() -> Iterator[AsyncMock]:
    """An autouse fixture body: the caller is an org admin, who alone sets a service account agent's credentials
    (``tests/unit/api/routes/test_agent_credentials_admin_only.py`` covers everyone else)."""
    with patch("app.api.routes.toolsets.credential_setter_is_admin", new=AsyncMock(return_value=True)) as check:
        yield check
