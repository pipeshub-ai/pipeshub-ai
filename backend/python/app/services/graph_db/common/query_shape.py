"""Query text vocabulary: the only values a Cypher statement may carry in its text.

The Neo4j parser keeps a cache entry (ANTLR DFA states) for every distinct statement text for the life of the process, and
the server has no setting that bounds it. So the set of statement texts PipesHub can send has to be small and closed:
values travel as parameters, and only identifiers from closed sets (labels, relationship types, fixed clauses) or numbers
that Cypher does not accept as parameters (variable-length path bounds) are written into the text. This module holds the
one way to write such a number, so that its range, and so the number of texts it can produce, is stated and bounded.
"""

from __future__ import annotations

# Largest variable-length bound any statement carries. Texts differing only in this number: at most this many per statement.
MAX_HOPS = 100


def clamp_hops(value: int, *, ceiling: int = MAX_HOPS, floor: int = 0) -> int:
    """A path length bound for a statement text, forced into [floor, min(ceiling, MAX_HOPS)]."""
    return max(floor, min(int(value), ceiling, MAX_HOPS))
