"""A Confluence page is found by its id, whatever form of its address was pasted.

Tickets paste a page's address with its title, without it, as its editor, as its short link or as
``viewpage.action?pageId=``; the page is stored under its address with the title it had when it
synced. Every form keys the page by its site and id, so each finds the page.
"""

from __future__ import annotations

import base64

import pytest

from app.config.constants.arangodb import Connectors, OriginTypes, RecordRelations
from app.connectors.core.base.data_processor.record_refs import keys_of, references_of
from app.connectors.core.interfaces.connector.addresses import address_parts
from app.connectors.sources.atlassian.core.addresses import (
    ConfluenceScheme,
    tiny_page_id,
)
from app.models.entities import RecordType, RelatedExternalRecord, WebpageRecord

ORG = "org-1"
SITE = "https://acme.atlassian.net"
PAGE_ID = 7340036
STORED = f"{SITE}/wiki/spaces/ENG/pages/{PAGE_ID}/Release+plan+2027"


def _tiny(page_id: int) -> str:
    """Confluence's short link of a page id, as its site writes it."""
    raw = base64.b64encode(page_id.to_bytes(8, "little")).decode()
    return raw.rstrip("=").rstrip("A").replace("/", "-").replace("+", "_")


PASTED_FORMS = {
    "with its title": STORED,
    "with an old title": f"{SITE}/wiki/spaces/ENG/pages/{PAGE_ID}/Draft+plan",
    "without a title": f"{SITE}/wiki/spaces/ENG/pages/{PAGE_ID}",
    "without a title, trailing slash": f"{SITE}/wiki/spaces/ENG/pages/{PAGE_ID}/",
    "in another space after a move": f"{SITE}/wiki/spaces/OPS/pages/{PAGE_ID}/Release+plan",
    "its editor": f"{SITE}/wiki/spaces/ENG/pages/edit-v2/{PAGE_ID}",
    "its short link": f"{SITE}/wiki/x/{_tiny(PAGE_ID)}",
    "viewpage.action": f"{SITE}/wiki/pages/viewpage.action?pageId={PAGE_ID}",
    "with a comment anchor": f"{SITE}/wiki/spaces/ENG/pages/{PAGE_ID}/Release+plan?focusedCommentId=99#comment-99",
}


def _page(url: str) -> WebpageRecord:
    return WebpageRecord(
        id="page-1", org_id=ORG, record_name="Release plan", record_type=RecordType.CONFLUENCE_PAGE,
        external_record_id=str(PAGE_ID), version=1, origin=OriginTypes.CONNECTOR, connector_name=Connectors.CONFLUENCE,
        connector_id="conf", mime_type="text/html", weburl=url,
    )


def _reference(url: str) -> str:
    [ref] = references_of(ORG, [RelatedExternalRecord(
        external_record_id=url, record_type=RecordType.WEBPAGE, relation_type=RecordRelations.LINKED_TO, weburl=url)])
    return ref.key


@pytest.mark.parametrize("pasted", list(PASTED_FORMS.values()), ids=list(PASTED_FORMS))
def test_every_form_of_a_page_address_names_the_key_the_page_lives_at(pasted: str) -> None:
    [lives_at] = keys_of(ORG, _page(STORED)).keys

    assert _reference(pasted) == lives_at.key


def test_a_page_stored_without_its_title_is_found_by_a_link_with_one() -> None:
    [lives_at] = keys_of(ORG, _page(f"{SITE}/wiki/spaces/ENG/pages/{PAGE_ID}")).keys

    assert _reference(STORED) == lives_at.key


@pytest.mark.parametrize("other", [
    f"{SITE}/wiki/spaces/ENG/pages/{PAGE_ID + 1}/Release+plan",
    f"https://other.atlassian.net/wiki/spaces/ENG/pages/{PAGE_ID}/Release+plan",
    f"{SITE}/wiki/x/{_tiny(PAGE_ID + 1)}",
])
def test_another_page_or_the_same_id_on_another_site_is_another_key(other: str) -> None:
    [lives_at] = keys_of(ORG, _page(STORED)).keys

    assert _reference(other) != lives_at.key


@pytest.mark.parametrize("page_id", [1, 9, 12345, 7340036, 2_147_483_647, 98_765_432_101])
def test_a_short_link_reads_back_the_page_id(page_id: int) -> None:
    assert tiny_page_id(_tiny(page_id)) == str(page_id)


@pytest.mark.parametrize("address", [
    "https://example.com/x/status",            # /x/ outside a Confluence context path
    f"{SITE}/wiki/x/",                          # no short link
    f"{SITE}/wiki/pages/viewpage.action",       # no page id
    f"{SITE}/wiki/pages/viewpage.action?pageId=abc",
    f"{SITE}/wiki/pages/viewpage.action?pageId=1&pageId=2",
])
def test_an_address_that_names_no_page_is_not_read_as_one(address: str) -> None:
    parts = address_parts(address)
    assert parts is not None
    assert ConfluenceScheme().parse(parts) is None
