"""H07: a toolset whose sign-in fails its setup check tells only the person who signed in."""

from unittest.mock import AsyncMock

import pytest

from app.api.routes.toolsets import _notify_toolset_auth_error
from app.services.notification.types import NotificationType


@pytest.mark.asyncio
async def test_tells_only_the_user_who_set_it_up() -> None:
    service = AsyncMock()

    await _notify_toolset_auth_error(service, "org1", "u1", "jira", "Scope missing")

    kwargs = service.publish_notification.await_args.kwargs
    assert kwargs["type"] == NotificationType.TOOLSET_AUTH_ERROR
    assert kwargs["org_id"] == "org1"
    assert kwargs["recipient_user_ids"] == ["u1"]
    assert kwargs["title"] == "Jira action needs attention"
    assert kwargs["message"] == "Scope missing"


@pytest.mark.asyncio
async def test_names_no_one_without_a_user() -> None:
    service = AsyncMock()

    await _notify_toolset_auth_error(service, "org1", "", "jira", "Scope missing", title="Jira sign-in")

    kwargs = service.publish_notification.await_args.kwargs
    assert kwargs["recipient_user_ids"] is None
    assert kwargs["title"] == "Jira sign-in"


@pytest.mark.asyncio
async def test_a_publish_failure_does_not_fail_the_sign_in() -> None:
    service = AsyncMock()
    service.publish_notification.side_effect = RuntimeError("broker down")

    await _notify_toolset_auth_error(service, "org1", "u1", "jira", "Scope missing")
