"""Node asks this route which of an answer's records its reader may read, by record id alone. A record only published
to the reader is said apart, for as long as the publication holds: it counts for the answers they asked for, and is
never one they can open."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest

from app.api.routes.chatbot import check_viewer_record_access
from harness_core.knowledge.publications import Audience
from tests.support.knowledge_publications import (
    DISCLOSED_READS,
    NOW,
    ORG,
    FailingReads,
    publications_over,
    publish,
)
from tests.unit.api.routes.test_record_access_reader import LIVE, Graph, _request

if TYPE_CHECKING:
    from app.harness.knowledge.service import KnowledgePublications
    from harness_core.knowledge.publications import PublicationMode

KB = "apps/kb-hr"


async def _published(mode: PublicationMode = "answer_only", *, expires: int | None = None) -> KnowledgePublications:
    service = publications_over(None, {KB: {"shared"}})
    await publish(service, KB, {"viewer"}, mode, pid="p1", expires=expires)
    return service


async def _ask(
    service: KnowledgePublications, *, viewer: str = "viewer", org: str = ORG, **body: object,
) -> dict[str, Any]:
    graph = Graph(
        LIVE, opens={"own"}, records={"own": False, "shared": False, "closed": False, "trashed": True},
        elsewhere={"records": {"elsewhere": False}},
    )
    with patch("app.harness.knowledge.service.KnowledgePublications", return_value=service):
        return await check_viewer_record_access(
            _request({"recordIds": ["own", "shared", "closed"], **body}), graph, {"orgId": org, "userId": viewer},
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["answer_only", "full"])
async def test_a_published_record_is_said_apart_and_never_as_readable(mode: PublicationMode) -> None:
    out = await _ask(await _published(mode))
    assert out["published"] == ["shared"]
    assert out["accessible"] == ["own"]
    assert out["names"] == {"own": "name own"}
    assert out["deleted"] == []
    assert out["publishedUnread"] == []


@pytest.mark.asyncio
async def test_a_stranger_gets_nothing_from_it() -> None:
    assert (await _ask(await _published(), viewer="stranger"))["published"] == []


@pytest.mark.asyncio
async def test_another_organization_gets_nothing_from_it() -> None:
    assert (await _ask(await _published(), org="org-2"))["published"] == []


@pytest.mark.asyncio
async def test_a_revoked_publication_closes_the_record_again() -> None:
    service = await _published()
    await service.directory.revoke(ORG, "p1", by="owner", now_ms=NOW)
    assert (await _ask(service))["published"] == []


@pytest.mark.asyncio
async def test_a_publication_that_ended_closes_the_record_again() -> None:
    assert (await _ask(await _published(expires=NOW + 1)))["published"] == ["shared"]
    assert (await _ask(await _published(expires=NOW)))["published"] == []


@pytest.mark.asyncio
async def test_a_person_taken_off_the_audience_loses_it() -> None:
    service = await _published()
    found = await service.directory.get(ORG, "p1")
    assert found is not None
    without = replace(found, audience=Audience(user_ids=frozenset({"someone-else"})))
    service.directory.list_for_org = AsyncMock(return_value=[without])  # type: ignore[method-assign]
    service.directory.get = AsyncMock(return_value=without)  # type: ignore[method-assign]
    assert (await _ask(service))["published"] == []


@pytest.mark.asyncio
async def test_with_publications_off_nothing_is_published() -> None:
    service = await _published()
    service.enabled = AsyncMock(return_value=False)  # type: ignore[method-assign]
    out = await _ask(service)
    assert (out["published"], out["publishedUnread"]) == ([], [])


@pytest.mark.asyncio
async def test_a_lookup_that_fails_is_said_apart_and_takes_nothing_from_what_they_open() -> None:
    service = await _published()
    service.principal = AsyncMock(side_effect=RuntimeError("down"))  # type: ignore[method-assign]
    out = await _ask(service)
    assert out["accessible"] == ["own"]
    assert out["published"] == []
    assert out["publishedUnread"] == ["shared", "closed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("asked", ["closed", "nobody", "elsewhere", "trashed"])
async def test_a_lookup_that_fails_says_the_same_of_an_id_that_is_there_and_of_one_that_is_not(asked: str) -> None:
    """Asked alone, as a question naming one id is: closed to them, naming nothing, another organization's, deleted."""
    service = await _published()
    service.principal = AsyncMock(side_effect=RuntimeError("down"))  # type: ignore[method-assign]
    out = await _ask(service, recordIds=[asked])
    assert (out["accessible"], out["published"], out["publishedUnread"]) == ([], [], [asked])
    # Beside others too, and an id they open is never one of them.
    out = await _ask(service, recordIds=["own", "closed", "nobody", "elsewhere", "trashed"])
    assert out["accessible"] == ["own"]
    assert out["publishedUnread"] == ["closed", "nobody", "elsewhere", "trashed"]


@pytest.mark.asyncio
async def test_a_deleted_record_is_never_said_published() -> None:
    service = publications_over(None, {KB: {"trashed"}})
    await publish(service, KB, {"viewer"}, "full", pid="p1", expires=None)
    out = await _ask(service, recordIds=["trashed"])
    assert (out["published"], out["publishedUnread"], out["deleted"]) == ([], [], ["trashed"])


_READS = [(container, read) for container, reads in DISCLOSED_READS.items() for read in reads]


@pytest.mark.asyncio
@pytest.mark.parametrize("container", list(DISCLOSED_READS))
async def test_every_read_answers_and_the_record_is_said_published(container: str) -> None:
    out = await _ask(FailingReads(container).publications())
    assert (out["published"], out["publishedUnread"]) == (["shared"], [])


@pytest.mark.asyncio
@pytest.mark.parametrize(("container", "read"), _READS)
async def test_any_one_read_that_fails_is_not_known_never_not_published(container: str, read: str) -> None:
    out = await _ask(FailingReads(container, read).publications())
    assert out["accessible"] == ["own"]
    assert (out["published"], out["publishedUnread"]) == ([], ["shared", "closed"])


@pytest.mark.asyncio
async def test_a_search_with_a_setting_it_cannot_read_still_goes_on_without_publications() -> None:
    publications = FailingReads(failing="setting").publications()
    assert await publications.enabled() is False
    with pytest.raises(ConnectionError):
        _ = await publications.enabled(raise_on_error=True)


@pytest.mark.asyncio
async def test_a_request_limited_to_some_sources_gets_nothing_from_it() -> None:
    with patch("app.api.routes.chatbot.outside_connection", AsyncMock(return_value=set())):
        out = await _ask(await _published(), knowledgeLimit={"apps": ["app-1"]})
    assert (out["accessible"], out["published"]) == (["own"], [])


@pytest.mark.asyncio
async def test_provenance_is_read_for_the_records_they_open_only() -> None:
    read = AsyncMock(return_value={})
    with patch("app.api.routes.chatbot._provenance_within", read):
        await _ask(await _published(), include=["provenance"])
    assert read.await_args is not None
    assert read.await_args.args[2] == ["own"]


@pytest.mark.asyncio
async def test_answers_only_still_does_not_open_the_record_itself() -> None:
    service = await _published()
    assert await service.disclosed("viewer", ORG, ["shared", "closed"]) == {"shared"}
    assert await service.read_decision("viewer", ORG, "shared", own=False) == "published_answer_only"


@pytest.mark.asyncio
async def test_a_container_that_is_not_found_closes_the_record_and_erases_nothing() -> None:
    service = await _published()
    service.container = AsyncMock(return_value=None)  # type: ignore[method-assign]
    service.erase_container = AsyncMock()  # type: ignore[method-assign]
    assert await service.disclosed("viewer", ORG, ["shared"]) == set()
    service.erase_container.assert_not_awaited()
