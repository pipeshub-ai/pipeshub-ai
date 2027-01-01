"""A copy a review chooses to cite is read back from the graph, where a shared mailbox's link holds a placeholder for
the viewer's address: the copy is handed on with the viewer's own address in it, as the search's hits are."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.config.constants.arangodb import Connectors
from app.models.entities import USER_EMAIL_PLACEHOLDER
from app.modules.retrieval.retrieved_review import ReviewAdmission
from app.modules.retrieval.search_admission import Admitted
from tests.support.bound_org import bind_test_org

MAIL = f"https://mail.google.com/mail/u/{USER_EMAIL_PLACEHOLDER}/#all/abc"


@pytest.fixture(autouse=True)
def _bound_org():  # noqa: ANN202 - a pytest fixture
    yield from bind_test_org("o1")


class _Admission:
    async def admit(self, vrids: Any) -> Admitted:  # noqa: ANN401
        return Admitted(records={"v": "r1"}, copies={"v": ("r1", "r2")})


def _graph(connector: str, user: Any) -> AsyncMock:  # noqa: ANN401
    graph = AsyncMock()
    graph.get_records_by_record_ids = AsyncMock(return_value=[
        {"_key": "r2", "id": "r2", "virtualRecordId": "v", "connectorName": connector, "webUrl": MAIL},
    ])
    graph.get_user_by_user_id = AsyncMock(return_value=user)
    return graph


async def _cited(graph: AsyncMock) -> dict[str, Any] | None:
    admission = ReviewAdmission([_Admission()], {"v": "r1"})
    await admission.read_cited({"graph_provider": graph, "user_id": "u1"}, {"v": "r2"})
    return admission.cited_doc("v", "r2")


@pytest.mark.asyncio
async def test_a_mailbox_copy_carries_the_viewers_address() -> None:
    graph = _graph(Connectors.GOOGLE_MAIL.value, {"email": "ann@example.com"})
    doc = await _cited(graph)
    assert doc is not None
    assert doc["webUrl"] == "https://mail.google.com/mail/u/ann@example.com/#all/abc"
    assert graph.get_user_by_user_id.await_args.kwargs.get("org_id") == "o1"


@pytest.mark.asyncio
async def test_a_viewer_that_cannot_be_read_leaves_the_placeholder() -> None:
    graph = _graph(Connectors.GOOGLE_MAIL.value, None)
    doc = await _cited(graph)
    assert doc is not None and USER_EMAIL_PLACEHOLDER in doc["webUrl"]


@pytest.mark.asyncio
async def test_another_apps_link_is_left_as_stored() -> None:
    graph = _graph("CONFLUENCE", {"email": "ann@example.com"})
    doc = await _cited(graph)
    assert doc is not None and doc["webUrl"] == MAIL
