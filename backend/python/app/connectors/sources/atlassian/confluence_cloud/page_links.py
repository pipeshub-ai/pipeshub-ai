"""The Jira issues and other records a Confluence page's body names, as the page's related records.

A page body (Atlassian document format) names an issue four ways: a link mark or a smart link (``inlineCard``,
``blockCard``, ``embedCard``) whose address is the issue's ``/browse/KEY``, an address typed as text, a key typed as
text, and the Jira issue macro. All but the macro are read by ``record_links.mentions_in``, as for a Jira description,
so a page and an issue that name each other are joined the same way from both sides. The macro keeps its key in its
parameters, out of the text: its key is handed to ``mentions_in`` as a bare key. A bare key is resolved only where
the org syncs an issue with that key, so a macro of a server the org does not sync joins nothing.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from app.connectors.core.base.data_processor.record_links import mentions_in

if TYPE_CHECKING:
    from app.models.entities import RelatedExternalRecord

# The Jira issue macro, stored as ``ac:structured-macro ac:name="jira"`` with a ``key`` parameter; in the document
# format an extension node with this key and the parameter under ``parameters.macroParams.key.value``. One with a
# JQL query and no key lists issues by a search, not by name, and names no record.
JIRA_MACRO_KEY = "jira"
_EXTENSION_NODES = frozenset({"extension", "inlineExtension", "bodiedExtension"})
# The document format's nesting is bounded by the editor; this bounds a malformed body.
_MAX_DEPTH = 60


def _macro_keys(node: object, keys: list[str], depth: int = 0) -> None:
    if depth > _MAX_DEPTH:
        return
    if isinstance(node, list):
        for item in node:
            _macro_keys(item, keys, depth + 1)
        return
    if not isinstance(node, dict):
        return
    attrs = node.get("attrs")
    if node.get("type") in _EXTENSION_NODES and isinstance(attrs, dict) and attrs.get("extensionKey") == JIRA_MACRO_KEY:
        parameters = attrs.get("parameters")
        params = parameters.get("macroParams") if isinstance(parameters, dict) else None
        param = params.get("key") if isinstance(params, dict) else None
        value = param.get("value") if isinstance(param, dict) else None
        if isinstance(value, str) and value.strip():
            keys.append(value.strip())
    if "content" in node:
        _macro_keys(node["content"], keys, depth + 1)


def page_mentions(adf: Any) -> list[RelatedExternalRecord] | None:  # noqa: ANN401 - a parsed body or its JSON text
    """The records a page body names, or None when the body cannot be read (the page's stored links are kept)."""
    if isinstance(adf, str):
        try:
            adf = json.loads(adf)
        except ValueError:
            return None
    if not isinstance(adf, (dict, list)):
        return None
    keys: list[str] = []
    _macro_keys(adf, keys)
    # The macro keys first: each is a reference the author made on purpose, and mentions_in keeps a bounded number.
    return mentions_in(" ".join(dict.fromkeys(keys)), adf)
