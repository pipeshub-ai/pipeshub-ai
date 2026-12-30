"""A connector's declaration of what its records carry, kept on its app node (``IGraphDBProvider.get_connector_declarations``).

Every method resolves the ambient org first (before any ``try``); every statement is a literal with bound parameters, so
the property is spelled out (``CONNECTOR_DECLARATION_FIELD``; a test pins that the two agree).
"""
from __future__ import annotations

from app.core.org_context import current_org_id
from app.exceptions.graph_db_exceptions import GraphQueryError
from app.services.graph_db.postgres.base import PgBase

_GET = """/* pipeshub:graph.get_connector_declarations */ SELECT id, doc->>'connectorDeclaration' AS text
    FROM graph.nodes WHERE org_id = $1 AND coll = 'apps' AND id = ANY($2::text[])"""
# The row is locked before it is compared, so two writers of one connector cannot both read the old text; the update
# runs only when the text differs, so an unchanged declaration writes nothing.
_SET = """/* pipeshub:graph.set_connector_declaration */ WITH a AS (
      SELECT id, doc->>'connectorDeclaration' AS text FROM graph.nodes
      WHERE org_id = $1 AND coll = 'apps' AND id = $2 FOR UPDATE),
    w AS (
      UPDATE graph.nodes n SET doc = jsonb_set(n.doc, '{connectorDeclaration}', to_jsonb($3::text))
      FROM a WHERE n.org_id = $1 AND n.coll = 'apps' AND n.id = a.id AND a.text IS DISTINCT FROM $3
      RETURNING 1)
    SELECT (SELECT count(*) FROM a) AS found, (SELECT count(*) FROM w) AS written"""


class ConnectorDeclarationsMixin(PgBase):
    async def get_connector_declarations(self, org_id: str, app_ids: list[str]) -> dict[str, str | None]:
        """See :meth:`IGraphDBProvider.get_connector_declarations`."""
        org = current_org_id()
        if not app_ids or org_id != org:
            return {}
        try:
            rows = await self._q(lambda tx: tx.fetch(_GET, org, list(app_ids)), None)
        except Exception as e:
            raise GraphQueryError("Could not read connector declarations") from e
        return {r["id"]: r["text"] for r in rows}

    async def set_connector_declaration(self, org_id: str, app_id: str, declaration: str) -> bool | None:
        """See :meth:`IGraphDBProvider.set_connector_declaration`."""
        org = current_org_id()
        if org_id != org:
            return None
        row = await self._q(lambda tx: tx.fetchrow(_SET, org, app_id, declaration), None, write=True)
        if not row or not row["found"]:
            return None
        return bool(row["written"])
