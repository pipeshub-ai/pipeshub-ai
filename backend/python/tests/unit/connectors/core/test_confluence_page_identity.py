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


# A Data Center site served at the root, or under a context path of its own, writes its short links at
# ``<site><context>/x/TINY``. The URL alone cannot tell that from another site's ``/x/`` path, so the scheme does not
# read it: a paste of it is a generic address. The page publishes that address as one more key, so the two meet.
ROOT_SITE = "https://wiki.corp.example"
CUSTOM_SITE = "https://h.example"


def _keys(url: str) -> set[str]:
    return {k.key for k in keys_of(ORG, _page(url)).keys}


@pytest.mark.parametrize(("stored", "short"), [
    (f"{ROOT_SITE}/spaces/OPS/pages/12345", f"{ROOT_SITE}/x/OT"),
    (f"{ROOT_SITE}/spaces/OPS/pages/12345/Runbook", f"{ROOT_SITE}/x/OT/"),
    (f"{CUSTOM_SITE}/docs/spaces/OPS/pages/12345", f"{CUSTOM_SITE}/docs/x/OT"),
    (f"{CUSTOM_SITE}/docs/pages/viewpage.action?pageId=12345", f"{CUSTOM_SITE}/docs/x/OT"),
], ids=["root context", "root context, titled page, pasted with a slash", "custom context", "custom context, viewpage"])
def test_a_page_on_a_root_or_custom_context_is_found_by_its_short_link(stored: str, short: str) -> None:
    assert _tiny(12345) == "OT"

    assert _reference(short) in _keys(stored)


def test_a_short_link_on_another_site_names_no_page() -> None:
    reference = _reference("https://example.com/x/status")

    assert all(reference not in _keys(url) for url in (
        f"{ROOT_SITE}/spaces/OPS/pages/12345", f"{CUSTOM_SITE}/docs/spaces/OPS/pages/12345", STORED,
        "https://example.com/spaces/OPS/pages/12345",
    ))


def test_a_short_link_keeps_its_case() -> None:
    upper, lower = _reference(f"{ROOT_SITE}/x/OT"), _reference(f"{ROOT_SITE}/x/ot")

    assert upper != lower
    assert lower not in _keys(f"{ROOT_SITE}/spaces/OPS/pages/12345")


def test_a_cloud_page_gains_no_key() -> None:
    assert ConfluenceScheme().also_served_at(ConfluenceScheme().parse(address_parts(STORED))) == ()
    assert len(_keys(STORED)) == 1
    assert len(_keys("https://wiki.corp.example/confluence/spaces/OPS/pages/12345")) == 1


@pytest.mark.parametrize("page_id", [1, 9, 64, 4096, 12345, 7340036, 2_147_483_647, 98_765_432_101,
                                     *(7 ** n for n in range(1, 22)), *(2 ** n for n in range(1, 63))])
def test_the_short_link_a_page_publishes_is_the_one_its_site_writes(page_id: int) -> None:
    [served] = ConfluenceScheme().also_served_at(
        ConfluenceScheme().parse(address_parts(f"{ROOT_SITE}/spaces/OPS/pages/{page_id}")))

    assert served == f"{ROOT_SITE}/x/{_tiny(page_id)}"
    assert tiny_page_id(_tiny(page_id)) == str(page_id)


def test_a_reader_that_folds_path_case_adds_no_short_link(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.connectors.core.base.data_processor import record_refs

    real = record_refs.read_address

    def folding(url: str, *, generic_only: bool = False):  # noqa: ANN202
        scheme, target = real(url, generic_only=generic_only)
        if generic_only and target is not None:
            return scheme, type(target)(target.url.lower(), target.candidates, target.record_type)
        return scheme, target

    monkeypatch.setattr(record_refs, "read_address", folding)

    assert len(_keys(f"{ROOT_SITE}/spaces/OPS/pages/12345")) == 1


@pytest.mark.parametrize("page_id", ["18446744073709551616", "99999999999999999999999", "0123"])
def test_a_page_id_with_no_short_link_publishes_none(page_id: str) -> None:
    """An id the short-link form cannot hold (more than eight bytes, or a leading zero that would not read back) gives
    the page its own key alone, instead of failing the save or the backfill page it is on."""
    stored = f"{CUSTOM_SITE}/spaces/OPS/pages/{page_id}"

    assert ConfluenceScheme().also_served_at(ConfluenceScheme().parse(address_parts(stored))) == ()
    assert len(_keys(stored)) == 1
