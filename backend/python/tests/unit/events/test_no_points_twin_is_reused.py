"""A finished twin that is a repository file indexed to no points on purpose is reused without asking the store for its points.

A translation catalog or a text file under ``locale/`` is COMPLETED with no vector points. The "has the twin lost its vectors" probe
answered "none" for it every time, so each same-bytes copy was parsed and indexed again (to no points) behind a warning that
nothing was wrong with. Any other twin is still probed, and still not reused when its points are gone: a table under ``locale/``
is one of them, since only text blocks are left without points there.
"""
from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.core.org_context import OrgContext, bind
from app.events.dedup import DuplicateMatch
from app.models.blocks import Block, BlocksContainer, BlockType, DataFormat
from app.modules.parsers.text.plain_text_parser import plain_text_to_blocks
from app.modules.pipeline import parser_identity as pi
from tests.support.parser_identity_world import T0, World

TWIN_VRID = "vr-twin"
LINES = plain_text_to_blocks('msgid "a"\nmsgstr "b"\n')
MARKDOWN = BlocksContainer(blocks=[Block(index=0, type=BlockType.TEXT, format=DataFormat.MARKDOWN, data='msgid "a" msgstr "b"')])
REPO = {"connectorName": "GITHUB", "recordType": "FILE", "mimeType": "text/plain"}


@pytest.fixture(autouse=True)
def _identity_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RECORD_PARSER_IDENTITY_WRITE", raising=False)
    monkeypatch.delenv("USE_PARSING_SERVICE", raising=False)
    pi.end_run_identity()


def _twin(name: str, path: str) -> dict[str, Any]:
    return {
        **REPO, "_key": "rec-9", "orgId": "org-1", "recordName": name, "externalRecordId": path,
        "indexingStatus": "COMPLETED", "hasIndexedCopy": True, "virtualRecordId": TWIN_VRID, "lastIndexTimestamp": T0 + 7,
        "contentRev": "rev-twin", "extractionStatus": "COMPLETED", "summaryDocumentId": "sum",
    }


#: (organisation, id) of the finished copies these tests take as given: each is of the content its record names.
FINISHED_COPIES = {(twin["orgId"], twin["virtualRecordId"]) for twin in (_twin("notes.txt", "docs/notes.txt"),)}


def _world(name: str, path: str, *, real_parser_check: bool = False) -> World:
    """A record of the same bytes at ``path``, not yet on the twin's virtual record, and a store with no point of the twin's."""
    world = World(node={**REPO, "recordName": name, "externalRecordId": path, "contentRev": "older", "indexingStatus": "QUEUED"})
    ep = world.ep
    if not real_parser_check:
        ep._twin_shares_parser = AsyncMock(return_value=True)
    ep._twin_connector_gone = AsyncMock(return_value=False)
    ep.mark_record_status = AsyncMock()
    ep._copy_twin_edges = AsyncMock()
    ep._clear_pending = AsyncMock()
    ep.sync_vector_membership = AsyncMock()
    ep._sync_entities_for_attached_copy = AsyncMock()
    ep._vrid_has_stored_content = AsyncMock(return_value=True)
    ep._vrid_has_points_in = AsyncMock(return_value=False)
    ep._reread_twin = AsyncMock(side_effect=lambda match, _doc: dict(match.record))
    ep.update_record_fields = AsyncMock(side_effect=lambda doc, fields, **_k: world.state.update(fields) or True)
    return world


def _match(twin: dict[str, Any]) -> DuplicateMatch:
    return DuplicateMatch(record=twin, same_collection=True, is_processed=True)


@pytest.mark.usefixtures("finished_copies_are_of_the_content")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("twin_at", "copy_at"),
    [
        (("django.po", "locale/de/django.po"), ("django.po", "locale/at/django.po")),
        (("notes.txt", "locale/en/notes.txt"), ("notes.txt", "locale/us/notes.txt")),
        (("Helvetica.afm", "fonts/Helvetica.afm"), ("Helvetica.afm", "vendor/fonts/Helvetica.afm")),
    ],
    ids=["catalog", "under-locale", "font-metrics"],
)
async def test_a_copy_of_a_repo_file_without_points_attaches_without_a_points_probe(
    twin_at: tuple[str, str], copy_at: tuple[str, str]
) -> None:
    world = _world(*copy_at)

    decision = await world.ep._reuse_finished_duplicate(world.state, _match(_twin(*twin_at)))

    assert decision.skip_indexing is True
    assert decision.virtual_record_id == TWIN_VRID
    assert decision.rebuild_shared_vrid is False
    world.ep._vrid_has_points_in.assert_not_awaited()  # neither before the attach nor after the membership sync
    assert world.state["virtualRecordId"] == TWIN_VRID
    assert world.state["indexingStatus"] == "COMPLETED"


@pytest.mark.asyncio
async def test_a_twin_that_should_have_points_and_has_none_is_still_not_reused() -> None:
    world = _world("notes.txt", "docs/copy/notes.txt")
    world.ep._attach_to_finished_twin = AsyncMock()

    decision = await world.ep._reuse_finished_duplicate(world.state, _match(_twin("notes.txt", "docs/notes.txt")))

    assert decision.skip_indexing is False
    assert decision.virtual_record_id is None
    world.ep._vrid_has_points_in.assert_awaited_once()
    world.ep._attach_to_finished_twin.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "mime"),
    [
        ("prices.csv", "text/csv"), ("prices.csv", "text/plain"), ("prices.tsv", "text/tab-separated-values"),
        ("terms.md", "text/markdown"), ("guide.pdf", "application/pdf"),
    ],
)
async def test_a_locale_file_that_can_hold_a_table_is_still_probed(name: str, mime: str) -> None:
    """Its text blocks have no points but its table rows do: a twin that lost them is not reused."""
    world = _world(name, f"locale/us/{name}")
    world.state["mimeType"] = mime
    world.ep._attach_to_finished_twin = AsyncMock()

    decision = await world.ep._reuse_finished_duplicate(
        world.state, _match({**_twin(name, f"locale/en/{name}"), "mimeType": mime}))

    assert decision.skip_indexing is False
    world.ep._vrid_has_points_in.assert_awaited_once()
    world.ep._attach_to_finished_twin.assert_not_awaited()


@pytest.mark.usefixtures("finished_copies_are_of_the_content")
@pytest.mark.asyncio
async def test_a_twin_with_points_is_attached_with_the_check_after_the_membership_sync() -> None:
    world = _world("notes.txt", "docs/copy/notes.txt")
    world.ep._vrid_has_points_in = AsyncMock(return_value=True)

    decision = await world.ep._reuse_finished_duplicate(world.state, _match(_twin("notes.txt", "docs/notes.txt")))

    assert decision.skip_indexing is True
    assert world.ep._vrid_has_points_in.await_count == 2  # before the attach, and after the membership sync


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "stored", "twin_fields", "reused"),
    [
        ("django.po", LINES, {}, True),
        ("notes.txt", LINES, {}, True),
        ("django.po", MARKDOWN, {}, False),  # built before catalogs were read as lines; re-embedded, it has no points either
        ("django.po", None, {}, False),
        ("django.po", RuntimeError("storage is down"), {}, False),
        ("django.po", LINES, {"recordName": "django.json"}, False),  # its lines are packed: another parser's copy
        ("django.po", LINES, {pi.IDENTITY_FIELD: "inproc:txt@1", pi.IDENTITY_AT_FIELD: T0 + 7, pi.IDENTITY_VRID_FIELD: TWIN_VRID}, False),
    ],
    ids=["catalog", "under-locale", "older-rendering", "nothing-stored", "unreadable", "packed-lines", "labelled-as-another-parser"],
)
async def test_the_real_parser_check_shares_an_unlabelled_copy_only_when_it_holds_the_files_lines(
    name: str, stored: BlocksContainer | Exception | None, twin_fields: dict[str, Any], reused: bool,
) -> None:
    """No label is written by default, so the check reads the stored copy; that it has no points says nothing."""
    world = _world(name, f"locale/fr/{name}", real_parser_check=True)
    world.ep.processor.load_stored_blocks = AsyncMock(
        **({"side_effect": stored} if isinstance(stored, Exception) else {"return_value": stored}))
    world.ep.processor.sink_orchestrator.blob_storage.get_record_from_storage = AsyncMock(return_value={"md5_hash": "md5-1"})

    with bind(OrgContext("org-1", None, "service", "envelope", "-")):
        decision = await world.ep._reuse_finished_duplicate(
            world.state, _match({**_twin(name, f"locale/de/{name}"), "md5Checksum": "md5-1", **twin_fields}))

    if stored is LINES and not twin_fields:
        world.ep.processor.load_stored_blocks.assert_awaited_once_with(TWIN_VRID, "org-1")
    assert decision.skip_indexing is reused


@pytest.mark.asyncio
async def test_the_real_parser_check_still_refuses_an_ordinary_unlabelled_copy() -> None:
    world = _world("notes.txt", "docs/copy/notes.txt", real_parser_check=True)

    decision = await world.ep._reuse_finished_duplicate(world.state, _match(_twin("notes.txt", "docs/notes.txt")))

    assert decision.skip_indexing is False
    world.ep._vrid_has_points_in.assert_not_awaited()
