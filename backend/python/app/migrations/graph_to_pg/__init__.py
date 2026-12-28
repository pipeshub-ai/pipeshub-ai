"""Copy this install's knowledge graph from ArangoDB (or Neo4j) into the PostgreSQL graph, then prove the copy equal.

``python -m app.migrations.graph_to_pg <command>``; the commands are in ``__main__``. A source store is one ``SourceGraphReader``
(``ports``); the rest is shared: the row shape and fold (``model``), the writer and reader of the PostgreSQL side (``pg``), the job
state (``checkpoints``), the comparison (``oracle``) and the steps (``stage``).
"""
