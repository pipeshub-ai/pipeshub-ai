"""A refresh runs with the target check on, as in production: these tests' credentials belong to an instance that exists
and whose target has not changed. A test that needs no instance (an orphaned credential), or one whose target moved,
is in tests/unit/agents/test_credential_target.py."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any, Optional

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture(autouse=True)
def _the_credentials_instance_exists(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from app.agents.mcp import service as mcp_service

    async def instance_record(instance_id: str, _owner_id: str, org_id: Optional[str], _config_service: object) -> dict[str, Any]:
        # Never changed its target, so a credential saved before the stamp existed is adopted by it.
        return {"_id": instance_id, "orgId": org_id, "isCustom": True, "transport": "streamable_http", "authMode": "oauth",
                "url": "https://mcp.example.com/mcp", "tokenUrl": "https://example.com/token"}

    monkeypatch.setattr(mcp_service, "instance_record", instance_record)
    yield
