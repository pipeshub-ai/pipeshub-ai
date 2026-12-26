"""The deletion log: a hard delete of a record, record group or app leaves a row, written in the statement or transaction
that removes the node, so a reader of the change feed learns of deletes it would otherwise never see (a deleted node has no
``changedAt`` to be found by).

One row per removed node (``scope = node``). A connector purge or an org purge writes one row of its own scope instead of a
row per node: its reader drops everything of that connector or org at once. Rows older than ``RETENTION_S`` are trimmed
(``app/connectors/services/deletion_log_trim.py``), and an org's erase removes all of its rows once the org is gone.

Rows are written only while ``attr_rev.ATTR_REV_WRITE`` is on: the log is the delete half of the change feed that switch
starts, and nothing reads it before then.

Store layout: ArangoDB collection ``deletionLog``, Neo4j label ``DeletionLog``, PostgreSQL table ``graph.deletion_log`` (filled by
a trigger on ``graph.nodes``, so every delete statement is covered there).
"""

from __future__ import annotations

from app.config.constants.arangodb import CollectionNames

DELETION_LOG = "deletionLog"
DELETION_LOG_NEO4J_LABEL = "DeletionLog"

#: The collections whose hard deletes are logged: the subjects of the record index.
LOGGED_COLLECTIONS = (CollectionNames.RECORDS.value, CollectionNames.RECORD_GROUPS.value, CollectionNames.APPS.value)

SCOPE_NODE = "node"
SCOPE_CONNECTOR = "connector"
SCOPE_ORG = "org"
SCOPES = (SCOPE_NODE, SCOPE_CONNECTOR, SCOPE_ORG)

#: How long a row outlives the slowest reader's watermark.
TOMBSTONE_TTL_S = 86_400

#: Rows older than this go whatever the readers' watermarks say. The log's reader is the projector that keeps the record index;
#: it is meant to lag by a minute, so a week is several times the longest outage it should see (a weekend, a slow release). A
#: reader further behind cannot trust the log alone anyway: the planned rolling rebuild of the index passes every document in a
#: week and drops the ghosts a lost row left. Kept by time, not watermark, until that reader exists.
RETENTION_S = 7 * 86_400

#: The fields of a row as ``IGraphDBProvider.read_deletion_log`` returns it. ``rowId`` breaks ties between rows of one
#: ``deletedAt`` (a statement that deletes many nodes stamps them all alike), so a reader can page through them: ArangoDB
#: ``_key``, Neo4j ``elementId``, PostgreSQL the row's identity.
ROW_FIELDS = ("orgId", "scope", "coll", "connectorId", "nodeId", "deletedAt", "rowId")
