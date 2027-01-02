"""What the row read of the record query takes from the graph, as Neo4j and ArangoDB are sent it: built, not looked for in the
source, since the names in it come from a table (``record_fields.ROW_NODES``)."""

from __future__ import annotations


def row_reads() -> dict[str, str]:
    """The statement part that builds a row, by the file of the provider that sends it."""
    from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

    # Neither needs a connection to put its text together.
    return {"neo4j_provider.py": object.__new__(Neo4jProvider)._record_query_row({}, {}),
            "arango_http_provider.py": object.__new__(ArangoHTTPProvider)._record_query_hydration({}, {})}
