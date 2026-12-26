"""Turning comment indexing on or off reads as a content change, so the page is indexed again."""

from app.connectors.sources.atlassian.confluence_cloud.connector import (
    ConfluenceConnector,
)


def test_comment_setting_changes_revision() -> None:
    on = ConfluenceConnector._page_revision(5, comments_indexed=True)
    off = ConfluenceConnector._page_revision(5, comments_indexed=False)
    assert on == "5:c1" and off == "5:c0" and on != off
    assert ConfluenceConnector._page_revision(6, comments_indexed=True) != on
    assert ConfluenceConnector._page_revision(None, comments_indexed=True) is None


def test_bare_version_stored_before_the_suffix_is_the_same_while_comments_are_indexed() -> None:
    same = ConfluenceConnector._same_revision
    assert same("5", 5, "5:c1"), "an upgrade must not index every page again"
    assert not same("5", 5, "5:c0"), "comments turned off still reads as a change"
    assert not same("5", 6, "6:c1")
    assert same("5:c0", 5, "5:c0") and not same("5:c0", 5, "5:c1")
    assert not same(None, 5, "5:c1")
