"""Which graph stores custom sources are offered on, and what is answered on any other. Reads no database."""

from __future__ import annotations

import os

#: Not a setting: an installation cannot add one.
STORES = frozenset({"neo4j", "postgres"})
NOT_ON_THIS_STORE = "Custom sources are not supported on ArangoDB yet."


class CustomSourcesNotSupported(RuntimeError):
    """A write that an organization with a custom source needs, on a graph store that does not offer them. Nothing was written."""

    def __init__(self) -> None:
        super().__init__(NOT_ON_THIS_STORE)


def offered_on(store: str) -> bool:
    return store.lower() in STORES


def offered_here() -> bool:
    """For the graph store this installation names, read as ``GraphDBProviderFactory`` does; any other name is a no."""
    return offered_on(os.getenv("DATA_STORE", "arangodb"))
