"""Who is given a report, on every way to an artifact there is: a person it was given to who can open every source now, its
maker held to the same, and nobody but the maker where the sources are not all of it."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.models.entities import ArtifactType, LifecycleStatus
from app.modules.dashboards.report import MOST_SOURCES
from app.services.artifact_registry.access import (
    AccessDeniedError,
    ArtifactLookupError,
    ArtifactNotFoundError,
    ArtifactStaysAsItIsError,
)
from app.services.artifact_registry.copies import ArtifactCopier, CopyRequest
from app.services.artifact_registry.erasure import ArtifactEraser
from app.services.artifact_registry.gallery import ArtifactListQuery
from app.services.artifact_registry.models import Actor, ArtifactProvenance
from app.services.artifact_registry.sharing import (
    ArtifactSharingService,
    InvalidShareTargetError,
)
from harness_core.artifacts.types import MAX_PROVENANCE_SOURCES
from tests.unit.services.artifact_registry.test_source_access import (  # noqa: F401 - the last three are fixtures
    ARTIFACTS,
    CHAT,
    MAKER,
    ORG,
    PERMISSION,
    READER,
    RECORDS,
    World,
    _ways,
    chats,
    published,
    world,
)

if TYPE_CHECKING:
    from app.harness.knowledge.service import KnowledgePublications

STRANGER = Actor(org_id=ORG, user_id="stranger")
SOURCES = ["other", "src"]
CONTENT = b'{"title":"Escalations at Initech"}'


async def _report(world: World, sources: list[str], *, known: bool = True) -> str:  # noqa: F811
    """As the writer stores one, but in a chat, so that the ways that go through a chat are ways to it too."""
    made = await world.registry.register(
        actor=MAKER, name="Report 2026-06-15 12.00.json", artifact_type=ArtifactType.DASHBOARD_SNAPSHOT,
        mime_type="application/json", content=CONTENT, conversation_id=CHAT, provenance=ArtifactProvenance(
            version=1, run_id="", task_id="dashboard-report", source_record_ids=sources if known else None,
            named_record_ids=None if known else sources, made_for_another=True))
    world.graph.access.grant(made.artifact_id, user="maker", role="OWNER")
    return made.artifact_id


# What becomes of the sources once the report is there and given, by what it does to the maker and to the reader.
AFTER: dict[str, set[str]] = {
    "nothing": set(), "the maker lost one": {"maker"}, "the reader lost one": {"reader"}, "both lost one": {"maker", "reader"},
    "one is in the trash": {"maker", "reader"}, "one is gone": {"maker", "reader"},
}


@pytest.mark.parametrize("known", [True, False], ids=["may-be-shared", "for-its-maker-only"])
@pytest.mark.parametrize("after", AFTER)
async def test_every_way_gives_a_report_to_whoever_can_open_all_of_it(world: World, after: str, known: bool) -> None:  # noqa: F811
    world.graph.add_user("stranger")
    world.graph.access.user("stranger", ORG).grant("src", user="stranger")
    world.graph.access.grant("other", user="stranger")
    report = await _report(world, SOURCES, known=known)
    await world.give(report)
    if after == "one is in the trash":
        world.graph.nodes[RECORDS]["src"]["isDeleted"] = True
    elif after == "one is gone":
        del world.graph.nodes[RECORDS]["src"]
        world.lose("src", "maker")
        world.lose("src", "reader")
    else:
        for user in AFTER[after]:
            world.lose("src", user)
    closed = AFTER[after]
    for who, opens in ((MAKER, "maker" not in closed), (READER, known and "reader" not in closed), (STRANGER, False)):
        ways = await _ways(world, report, who)
        assert {way: got for way, got in ways.items() if got is not opens} == {}, (who.user_id, after)
        assert (await world.viewer.decide(who, [report]))[report] == "readable" or not opens


async def test_a_record_that_is_only_published_to_its_maker_opens_no_report(
    world: World, published: KnowledgePublications,  # noqa: F811
) -> None:
    """Of a file made in a chat it does; here its maker is held to what a reader is."""
    report, file = await _report(world, ["src"]), await world.make(["src"], name="notes.md")
    assert (await world.opens(file), await world.opens(report)) == (True, False)


async def test_nothing_outside_the_content_holds_a_word_of_it(world: World) -> None:  # noqa: F811
    report = await _report(world, SOURCES)
    await world.give(report)
    assert "Initech" not in json.dumps([world.graph.nodes, world.graph.edges], default=str)
    assert (await world.content(report, READER)) == CONTENT


async def test_no_signed_link_is_made_for_a_report(world: World) -> None:  # noqa: F811
    report = await _report(world, SOURCES)
    world.blob.get_download_url = AsyncMock(side_effect=AssertionError("a signed link"))
    assert (await world.registry.get_download_url(actor=MAKER, artifact_id=report)).endswith(f"/stream/record/{report}")
    with pytest.raises(ArtifactStaysAsItIsError):
        await world.registry.get_upload_grant(
            actor=MAKER, artifact_id=report, declared_size=1, declared_sha256="0", mime_type="application/json")


def _written(world: World) -> str:  # noqa: F811
    graph = world.graph
    return json.dumps([{k: v for k, v in kept.items() if v} for kept in (graph.nodes, graph.edges)], default=str)


async def test_a_report_is_neither_copied_nor_written_over(world: World) -> None:  # noqa: F811
    report = await _report(world, SOURCES)
    await world.give(report)
    before = _written(world)
    for who in (MAKER, READER):
        with pytest.raises(ArtifactStaysAsItIsError):
            await world.registry.copy_to_conversation(actor=who, artifact_id=report, up_to_version=1, conversation_id="conv-2")
        (copied,) = await ArtifactCopier(world.registry, world.graph).copy(
            actor=who, from_conversation_id=CHAT, to_conversation_id="conv-2", refs=[CopyRequest(report, 1)])
        assert (copied.copy_id, copied.reason) == (None, "not_permitted")
    with pytest.raises(ArtifactStaysAsItIsError):
        await world.registry.add_version(actor=MAKER, artifact_id=report, content=b"another")
    with pytest.raises(AccessDeniedError):
        await world.registry.add_version(actor=READER, artifact_id=report, content=b"another")
    assert _written(world) == before
    # To somebody who may not open it, it is not there, rather than something that cannot be copied.
    world.lose("src", "reader")
    with pytest.raises(ArtifactNotFoundError):
        await world.registry.copy_to_conversation(actor=READER, artifact_id=report, up_to_version=1, conversation_id="conv-2")


@pytest.mark.parametrize(("how", "refused"), [("it can't be read", ArtifactLookupError), ("it is gone", ArtifactNotFoundError)])
async def test_a_report_that_is_not_known_as_one_any_more_is_not_copied(
    monkeypatch: pytest.MonkeyPatch, world: World, how: str, refused: type[Exception],  # noqa: F811
) -> None:
    """One read fails, or finds no artifact, once the report was found: then nothing says that it takes no copy."""
    report = await _report(world, SOURCES)
    before, resolve, get = _written(world), world.registry.resolve, world.graph.get_document
    asked: list[str] = []

    async def resolved(**kw: Any) -> Any:  # noqa: ANN401
        got = await resolve(**kw)
        asked.append("found")
        return got

    async def read(key: str, collection: str, *args: Any, raise_on_error: bool = False, **kw: Any) -> Any:  # noqa: ANN401
        if asked != ["found"] or (key, collection) != (report, ARTIFACTS):
            return await get(key, collection, *args, raise_on_error=raise_on_error, **kw)
        asked.append("read")
        if raise_on_error and how == "it can't be read":
            raise ConnectionError("graph down")
        return None

    monkeypatch.setattr(world.registry, "resolve", resolved)
    monkeypatch.setattr(world.graph, "get_document", read)
    with pytest.raises(refused):
        await world.registry.copy_to_conversation(actor=MAKER, artifact_id=report, up_to_version=1, conversation_id="conv-2")
    assert asked == ["found", "read"]
    assert _written(world) == before


# --- sharing ----------------------------------------------------------------------------------------------------------------------


@pytest.fixture
def notices(world: World) -> tuple[ArtifactSharingService, AsyncMock]:  # noqa: F811
    world.graph.add_user("second")
    world.graph.access.user("second", ORG)
    for user in ("maker", "reader", "second"):
        world.graph.users[user]["orgId"] = ORG
    for source in SOURCES:
        world.graph.access.grant(source, user="second")
    notifications = AsyncMock()
    return ArtifactSharingService(world.graph, notifications), notifications.publish_notification


async def test_a_share_with_one_person_who_cannot_open_all_of_it_reaches_nobody(
    world: World, notices: tuple[ArtifactSharingService, AsyncMock],  # noqa: F811
) -> None:
    sharing, sent = notices
    report = await _report(world, SOURCES)
    world.lose("src", "reader")
    before = list(world.graph.edges[PERMISSION])
    with pytest.raises(InvalidShareTargetError, match="Not everyone you chose can open all records"):
        await sharing.share(MAKER, report, ["second", "reader"])
    assert world.graph.edges[PERMISSION] == before
    sent.assert_not_awaited()

    assert await sharing.share(MAKER, report, ["second"]) == 1
    world.restore("src", "reader")
    assert await sharing.share(MAKER, report, ["reader"]) == 1
    assert "Initech" not in str(sent.await_args_list)
    # The page of a report also says that it is closed; the list of files would say that there is no such file.
    assert [notice.kwargs["redirect_link"] for notice in sent.await_args_list] == [f"/artifacts/report/?artifactId={report}"] * 2


async def test_a_report_for_its_maker_only_is_shared_with_nobody(
    world: World, notices: tuple[ArtifactSharingService, AsyncMock],  # noqa: F811
) -> None:
    sharing, sent = notices
    report = await _report(world, SOURCES, known=False)
    with pytest.raises(InvalidShareTargetError, match="for you only"):
        await sharing.share(MAKER, report, ["second"])
    sent.assert_not_awaited()


async def test_a_share_that_cannot_be_checked_is_not_made(
    world: World, notices: tuple[ArtifactSharingService, AsyncMock],  # noqa: F811
) -> None:
    sharing, sent = notices
    report = await _report(world, SOURCES)
    before = list(world.graph.edges[PERMISSION])
    world.graph.access.fail_with(ConnectionError("graph down"))
    with pytest.raises((ConnectionError, PermissionVerificationUnavailableError)):
        await sharing.share(MAKER, report, ["second"])
    assert world.graph.edges[PERMISSION] == before
    sent.assert_not_awaited()


async def test_any_other_file_is_shared_as_before(
    world: World, notices: tuple[ArtifactSharingService, AsyncMock],  # noqa: F811
) -> None:
    sharing, sent = notices
    file = await world.make(["src"])
    world.lose("src", "reader")
    assert await sharing.share(MAKER, file, ["reader"]) == 1
    assert sent.await_args.kwargs["redirect_link"] == f"/artifacts/?tab=shared&artifactId={file}"
    assert (await world.registry.copy_to_conversation(
        actor=MAKER, artifact_id=file, up_to_version=1, conversation_id="conv-2")).versions == {1: 1}


# --- deleted records -------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("sources", "known"), [(2500, False), (MAX_PROVENANCE_SOURCES, True), (MOST_SOURCES, False)])
async def test_the_deletion_of_any_source_takes_the_content(world: World, sources: int, known: bool) -> None:  # noqa: F811
    """Also of one that is past the number up to which a report may be shared."""
    ids = sorted(f"rec-{n}" for n in range(sources))
    for record_id in ids:
        world.graph.add_record(record_id, org_id=ORG, readers=("maker",))
    report = await _report(world, ids, known=known)
    document = world.graph.nodes[RECORDS][report]["externalRecordId"]
    assert await world.opens(report)
    eraser = ArtifactEraser(world.graph, world.blob)
    assert (await eraser.redact_records(ORG, ["another"], [])).artifacts == 0

    assert (await eraser.redact_records(ORG, [ids[-1]], [])).artifacts == 1
    assert world.graph.nodes[ARTIFACTS][report]["lifecycleStatus"] == LifecycleStatus.SOURCE_REMOVED.value
    assert document not in world.blob.documents
    with pytest.raises(Exception, match=r".*"):
        await world.content(report)


async def test_a_deleted_source_is_told_from_a_closed_one_by_nobody(world: World, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    """Not by the maker either, before and after the content was erased, nor by how often the store is asked."""
    report = await _report(world, SOURCES)
    await world.give(report)
    asked: list[Any] = []
    real = world.graph.check_access

    async def check(*args: Any, node_ids: Any, **more: Any) -> Any:  # noqa: ANN401
        asked.append(sorted(node_ids))
        return await real(*args, node_ids=node_ids, **more)

    async def answers() -> list[Any]:
        got: list[Any] = []
        for who in (MAKER, READER):
            got.append({way: opened for way, opened in (await _ways(world, report, who)).items() if opened})
            got.append((await world.viewer.decide(who, [report]))[report])
            got.append((await world.viewer.decide_versions(who, [report]))[report])
            asked.clear()      # but for the files of a chat, where no report is
            got.append((await world.gallery.list(who, ArtifactListQuery())).counts)
            for ask in (world.registry.access.authorize_version, world.gallery.get, world.sharing.list_members):
                with pytest.raises(ArtifactNotFoundError) as refused:
                    await ask(who, report)
                got.append(str(refused.value).replace(report, "it"))
            got.append(sum("other" in ids for ids in asked))
        return got

    for user in ("maker", "reader"):
        world.lose("src", user)
    monkeypatch.setattr(world.graph, "check_access", check)
    closed = await answers()
    world.graph.nodes[RECORDS]["src"]["isDeleted"] = True
    trashed = await answers()
    del world.graph.nodes[RECORDS]["src"]
    deleted = await answers()
    assert (await ArtifactEraser(world.graph, world.blob).redact_records(ORG, ["src"], [])).artifacts == 1
    erased = await answers()
    assert closed[0] == {} and closed[1] == "denied"
    assert trashed == deleted == erased == closed
    # A record by the same id that comes back does not bring the content back.
    world.graph.add_record("src", org_id=ORG, readers=("maker", "reader"))
    assert await answers() == closed


async def test_the_maker_of_any_other_file_is_told_that_its_source_was_deleted(world: World) -> None:  # noqa: F811
    file = await world.make(["src"], name="notes.md")
    del world.graph.nodes[RECORDS]["src"]
    world.lose("src", "maker")
    assert (await ArtifactEraser(world.graph, world.blob).redact_records(ORG, ["src"], [])).artifacts == 1
    assert (await world.gallery.get(MAKER, file)).source_removed


async def test_a_file_whose_sources_are_not_all_known_is_redacted_as_before(world: World) -> None:  # noqa: F811
    file = await world.make(None, named_record_ids=["src"])
    assert (await ArtifactEraser(world.graph, world.blob).redact_records(ORG, ["src"], [])).artifacts == 0
    assert await world.opens(file)


async def test_what_an_answer_wants_of_the_store_is_one_check(world: World, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    report, asked = await _report(world, SOURCES), []
    real = world.graph.check_access

    async def check(*args: Any, node_ids: Any, **more: Any) -> Any:  # noqa: ANN401
        asked.append(sorted(node_ids))
        return await real(*args, node_ids=node_ids, **more)

    monkeypatch.setattr(world.graph, "check_access", check)
    assert await world.opens(report)
    assert asked == [SOURCES]
