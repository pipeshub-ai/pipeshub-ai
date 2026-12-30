"""The Jira issues and other records a Confluence page's body names, as the page's related records.

A page body (Atlassian document format) names an issue by a link mark or a smart link (``inlineCard``,
``blockCard``, ``embedCard``) whose address is the issue's ``/browse/KEY``, by an address typed as text, or by a key
typed as text. ``record_links.mentions_in`` reads all of them, as it reads a Jira description, so a page and an issue
that name each other are joined the same way from both sides.

The Jira issue macro is not read. It keeps its key in its parameters with the Jira server it was inserted from, as
``server`` (a display name) and ``serverId`` (an application link id), and neither says which site that is. The same
key on another site is another issue, so read as a bare key the macro could be joined to whichever synced site holds
the key. A macro joins nothing until its server can be named as a site; a typed copy of its address still joins.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from app.connectors.core.base.data_processor.record_links import mentions_in

if TYPE_CHECKING:
    from app.models.entities import RelatedExternalRecord


def page_mentions(adf: Any) -> list[RelatedExternalRecord] | None:  # noqa: ANN401 - a parsed body or its JSON text
    """The records a page body names, or None when the body cannot be read (the page's stored links are kept)."""
    if isinstance(adf, str):
        try:
            adf = json.loads(adf)
        except ValueError:
            return None
    if not isinstance(adf, (dict, list)):
        return None
    return mentions_in(adf)
