"""Which files are read as their own lines, not rewritten by a reader that renders them.

A file of a repository is source: a question about it quotes its lines. The text reader makes a ``*``
comment line a list item, the JSON and YAML readers flatten a file to a table of values, and the HTML reader
keeps only the text a browser would show. Each of those serves a document and loses the file. For a file
a repository connector indexes, those readers give way to plain text: every line kept as it is, with its
line number.

A repository connector says so in its metadata (``ConnectorBuilder.as_code_repository``); the set is read from the
connector registry.
"""
from __future__ import annotations

from functools import lru_cache

from app.config import file_types
from app.config.file_types import Route

__all__ = ["REWRITING_ROUTES", "SOURCE_TEXT_ROUTE", "is_document_name", "is_repository_connector", "reads_as_source_text", "repository_connector_names"]

#: The parser label of a copy built this way (``parser_identity``): a record of a repository connector read by one of the
#: rewriting readers before has another label, so only those records are rebuilt when the labels are compared.
SOURCE_TEXT_ROUTE = "source_text"

# The readers that rewrite what they are given (a .log or .cfg is capped to a head and tail). Markdown, tables and code keep their own.
REWRITING_ROUTES = frozenset({Route.TXT, Route.JSON, Route.YAML, Route.HTML, Route.PLAIN_TEXT})


# Read as documents even in a repository: Markdown keeps its structure, and a table its rows.
# `.markdown` is Markdown's other name; the file-type registry (pinned by its own tests) does not list it.
_MARKDOWN_ALIAS = "markdown"
_DOCUMENT_ROUTES = frozenset({Route.MD, Route.MDX, Route.CSV, Route.TSV})


def is_document_name(record_name: str | None) -> bool:
    """Whether a repository file's name is one of the types that keep their own reader."""
    _, dot, ext = (record_name or "").rpartition(".")
    if not dot:
        return False
    if ext.lower() == _MARKDOWN_ALIAS:
        return True
    found = file_types.by_extension(ext.lower())
    return found is not None and found.route in _DOCUMENT_ROUTES


@lru_cache(maxsize=1)
def repository_connector_names() -> frozenset[str]:
    """The ``connectorName`` of every registered connector that is flagged a code repository (upper case, as records carry it)."""
    from app.connectors.core.factory.connector_factory import ConnectorFactory

    names: set[str] = set()
    for cls in ConnectorFactory.list_connectors().values():
        metadata = getattr(cls, "_connector_metadata", None)
        if isinstance(metadata, dict) and metadata.get("name") and metadata.get("isCodeRepository") is True:
            names.add(str(metadata["name"]).strip().upper())
    return frozenset(names)


def is_repository_connector(connector_name: str | None) -> bool:
    return bool(connector_name) and connector_name.strip().upper() in repository_connector_names()


def reads_as_source_text(connector_name: str | None, route: Route | None, record_name: str | None = None) -> bool:
    """Whether a file of this connector, routed to ``route``, is indexed as plain lines (a Markdown file keeps its reader)."""
    return route in REWRITING_ROUTES and is_repository_connector(connector_name) and not is_document_name(record_name)
