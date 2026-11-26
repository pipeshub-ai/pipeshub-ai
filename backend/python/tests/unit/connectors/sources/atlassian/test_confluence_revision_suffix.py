"""Turning comment indexing on or off reads as a content change, so the page is indexed again."""

from app.connectors.sources.atlassian.confluence_cloud.connector import (
    ConfluenceConnector,
)


def test_comment_setting_changes_revision() -> None:
    on = ConfluenceConnector._page_revision(5, True)
    off = ConfluenceConnector._page_revision(5, False)
    assert on == "5:c1" and off == "5:c0" and on != off
    assert ConfluenceConnector._page_revision(6, True) != on
    assert ConfluenceConnector._page_revision(None, True) is None
