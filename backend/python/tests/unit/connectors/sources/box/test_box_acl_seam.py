"""The seam where Box collaborator lists become PipesHub grants.

It lives with the connector (``app/connectors/sources/box/acl.py``), not under an edition-only path, and it pins the two
rules a later move of this code must keep: a read that did not list every collaboration never replaces the stored
grants (never ``[]``), and an access-only collaboration grants like any other.
"""

from __future__ import annotations

import importlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.sources.box import acl
from app.connectors.sources.box.acl import (
    AclRead,
    AclStatus,
    collabs_to_permissions,
    link_grants,
    read_item_acl,
)
from app.models.permission import EntityType, PermissionType
from app.sources.client.box.box import BoxResponse

BACKEND = Path(__file__).resolve().parents[5]


def collab(user_id: str, role: str = "viewer", **extra: object) -> dict:
    return {"type": "collaboration", "id": f"c-{user_id}", "role": role, "status": "accepted",
            "accessible_by": {"type": "user", "id": user_id, "login": f"{user_id}@acme.test"}, **extra}


def view(*pages: BoxResponse) -> MagicMock:
    ds = MagicMock()
    ds.collaborations_get_file_collaborations = AsyncMock(side_effect=list(pages))
    ds.collaborations_get_folder_collaborations = AsyncMock(side_effect=list(pages))
    return ds


def page(entries: list[dict], next_marker: str | None = None) -> BoxResponse:
    return BoxResponse(success=True, data={"entries": entries, "next_marker": next_marker})


def test_the_seam_is_shared_code() -> None:
    """Not under ``app/ee/`` (edition-only): the rules below hold in every edition."""
    path = Path(acl.__file__).resolve().relative_to(BACKEND)
    assert path.as_posix() == "app/connectors/sources/box/acl.py"
    assert "ee" not in path.parts
    assert importlib.import_module("app.connectors.sources.box.connector").read_item_acl is read_item_acl


async def test_refused_on_403_and_partial_on_a_cut_page() -> None:
    refused = await read_item_acl(view(BoxResponse(success=False, error="403 denied", status=403)), "f-1", "file")
    assert refused.status is AclStatus.REFUSED and refused.permissions == ()

    cut = await read_item_acl(view(page([collab("u-1")], next_marker="m-2"), BoxResponse(success=False, status=503)), "f-1", "file")
    assert cut.status is AclStatus.PARTIAL and not cut.complete

    full = await read_item_acl(view(page([collab("u-1")], next_marker="m-2"), page([collab("u-2")])), "f-1", "file")
    assert full.complete and [p.external_id for p in full.permissions] == ["u-1", "u-2"]


async def test_a_marker_that_repeats_is_not_a_list_read_to_its_end() -> None:
    read = await read_item_acl(view(page([collab("u-1")], "m"), page([collab("u-2")], "m")), "fold-1", "folder")
    assert read.status is AclStatus.PARTIAL


def test_only_an_explicit_false_skips_the_read() -> None:
    """Box answers ``has_collaborations`` true for inherited shares too, and an entry without the field says
    nothing; only false means a complete, empty list."""
    assert acl.has_no_collaborations({"has_collaborations": False}) is True
    assert acl.has_no_collaborations({"has_collaborations": True}) is False
    assert acl.has_no_collaborations({}) is False
    assert acl.has_no_collaborations({"has_collaborations": None}) is False


def test_access_only_grants_like_any_collaboration() -> None:
    """An access-only grantee opens the folder and what is under it; it is only kept out of their All Files."""
    permissions = collabs_to_permissions([collab("u-1", is_access_only=True)], "fold-1")
    assert [(p.external_id, p.type, p.entity_type) for p in permissions] == [("u-1", PermissionType.READ, EntityType.USER)]


def test_what_a_collaboration_grants() -> None:
    entries = [
        collab("u-viewer"), collab("u-editor", "editor"), collab("u-co", "Co-Owner"), collab("u-up", "uploader"),
        collab("u-pending", status="pending"), collab("u-above", item={"type": "folder", "id": "fold-0"}),
        {**collab("g-eng"), "accessible_by": {"type": "group", "id": "g-eng"}},
    ]
    granted = {p.external_id: (p.type, p.entity_type) for p in collabs_to_permissions(entries, "fold-1")}
    assert granted == {
        "u-viewer": (PermissionType.READ, EntityType.USER),
        "u-editor": (PermissionType.WRITE, EntityType.USER),
        "u-co": (PermissionType.WRITE, EntityType.USER),
        "g-eng": (PermissionType.READ, EntityType.GROUP),
    }


def test_a_company_link_opens_the_item_to_the_organization() -> None:
    assert [(p.external_id, p.entity_type) for p in link_grants({"shared_link": {"access": "company"}}, "org-1")] == [
        ("org-1", EntityType.ORG)
    ]
    assert link_grants({"shared_link": {"access": "open"}}, "org-1") == []


@pytest.mark.parametrize("status", [AclStatus.REFUSED, AclStatus.PARTIAL])
async def test_a_read_that_did_not_list_everything_never_writes_an_empty_list(status: AclStatus) -> None:
    """The record is written adding nothing but the link's grant, so the stored grants stay, even on a full sync's
    first write (which the processor lets replace them unless the write only adds)."""
    from app.config.constants.arangodb import Connectors
    from app.connectors.sources.box.connector import BoxConnector
    from app.connectors.sources.box.walk import KEEP_PARENT, Listing

    connector = BoxConnector.__new__(BoxConnector)
    connector.logger = MagicMock()
    connector.connector_id = "box-1"
    connector.connector_name = Connectors.BOX
    connector._hidden_owners = {}
    connector._synced_box_user_ids = frozenset({"u-owner"})
    connector._user_list_complete = True
    connector.indexing_filters = None
    connector.sync_filters = MagicMock()
    connector._should_include_file = MagicMock(return_value=True)
    connector._read_complete = True
    connector._arrived_at_write = set()
    connector.data_entities_processor = SimpleNamespace(
        org_id="org-1", get_record_by_external_id=AsyncMock(return_value=None),
    )
    entry = {"type": "file", "id": "f-1", "name": "doc.txt", "size": 1, "sha1": "abc", "etag": "1",
             "owned_by": {"type": "user", "id": "u-owner", "login": "owner@acme.test"},
             "shared_link": {"access": "company"}}

    update = await connector._process_box_entry(
        entry, "u-owner", "owner@acme.test", "u-owner", ds=MagicMock(),
        listing=Listing(KEEP_PARENT, (), AclRead(status)),
    )

    assert update.record.rewrite_permissions is False
    assert update.record.adds_permissions is True
    assert [p.entity_type for p in update.new_permissions] == [EntityType.ORG]
