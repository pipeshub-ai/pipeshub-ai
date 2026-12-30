"""Sync state and page tokens: a user's and a drive's sync state, the page token of a watched channel, the indexed-copy flag of a record and the
status resets and promotions the indexing service makes.

Every method resolves the ambient org first (before any ``try``, so a missing org is an error and never "not found"); every statement is a
literal with bound parameters. A sweep over every org (the flag backfill) runs under a system context only, one org at a time.
"""
from __future__ import annotations

from app.config.constants.arangodb import CollectionNames, ProgressStatus
from app.core.org_context import MissingOrgContext, current_org_id
from app.modules.indexing.record_diagnostics import (
    WriteKind,
    reference,
    sql_patch,
    with_run_patch,
)
from app.modules.pipeline import parser_identity
from app.schema.node_validator import SchemaValidationError
from app.services.graph_db.common.record_visibility import (
    HAS_INDEXED_COPY,
    RecordVisibility,
    indexed_copy_fields,
    reference_still_stands,
    revision_fields_of_copy,
    taken_index_fields,
)
from app.services.graph_db.interface.graph_db_provider import (
    DUPLICATE_RECONCILE_ATTEMPTS_FIELD,
    DUPLICATE_RECONCILE_DUE_AT_FIELD,
    DUPLICATE_RECONCILE_GRACE_MS,
    DUPLICATE_RECONCILE_PENDING_FIELD,
    DUPLICATE_RECONCILE_TOKEN_FIELD,
    EXTRACTION_WAITING_KINDS,
    OWED_FIELDS,
    OWED_SINCE_FIELD,
    copy_enrichment_fields,
    next_reconcile_token,
    other_owed_marker,
)
from app.services.graph_db.postgres.base import PgBase, _arango, _doc, _j
from app.services.graph_db.postgres.records import _vis
from app.utils import error_class
from app.utils.time_conversion import get_epoch_timestamp_in_ms

_RECONCILED_STATUSES = frozenset({ProgressStatus.COMPLETED.value, ProgressStatus.EMPTY.value})
_ORG_FIELD = "orgId"     # the org property of a stored record, compared with the reference record's; the org of a call is the ambient one
_DRIVES = CollectionNames.DRIVES.value
_TOKENS = CollectionNames.PAGE_TOKENS.value


def _relation(doc: object, from_id: str, to_id: str) -> dict:
    return {**_doc(doc), "from_id": from_id, "from_collection": "users", "to_id": to_id, "to_collection": "apps"}


#: The largest page ``graph.records_owed_due`` answers (its p_limit range).
OWED_DUE_PAGE_MAX = 1000


class SyncStateMixin(PgBase):
    # ---- a user's sync state on an app (the relation edge of the user to the app of that name) ----------------------
    async def get_user_sync_state(self, user_email: str, service_type: str, transaction: str | None = None, *, org_id: str) -> dict | None:
        org = current_org_id()
        if not org_id:
            raise MissingOrgContext("the org argument is required")
        if org_id != org:
            return None
        try:
            r = await self._q(lambda tx: tx.fetchrow("""/* pipeshub:graph.get_user_sync_state */ SELECT e.doc, e.from_id, e.to_id FROM graph.edges e
                JOIN graph.nodes u ON u.org_id = e.org_id AND u.coll = 'users' AND u.id = e.from_id AND u.doc->>'email' = $2
                JOIN graph.nodes a ON a.org_id = e.org_id AND a.coll = 'apps' AND a.id = e.to_id AND a.doc->>'name' = $3
                WHERE e.org_id = $1 AND e.coll = 'userAppRelation' AND e.from_coll = 'users' AND e.to_coll = 'apps' AND e.ekey = '' ORDER BY e.from_id, e.to_id LIMIT 1""",
                                                      org, user_email, service_type), transaction)
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False, op="get_user_sync_state")
            return None
        return _relation(r["doc"], r["from_id"], r["to_id"]) if r else None

    async def update_user_sync_state(self, user_email: str, state: str, service_type: str, transaction: str | None = None, *, org_id: str) -> dict | None:
        org = current_org_id()
        if not org_id:
            raise MissingOrgContext("the org argument is required")
        if org_id != org:
            return None
        change = {"syncState": state, "lastSyncUpdate": get_epoch_timestamp_in_ms()}
        self._validator.validate_edge_update(CollectionNames.USER_APP_RELATION.value, change)
        try:
            rows = await self._q(lambda tx: tx.fetch("""/* pipeshub:graph.update_user_sync_state */ UPDATE graph.edges e SET doc = e.doc || $4::jsonb FROM graph.nodes u, graph.nodes a
                WHERE e.org_id = $1 AND e.coll = 'userAppRelation' AND e.from_coll = 'users' AND e.to_coll = 'apps' AND e.ekey = ''
                  AND u.org_id = e.org_id AND u.coll = 'users' AND u.id = e.from_id AND u.doc->>'email' = $2
                  AND a.org_id = e.org_id AND a.coll = 'apps' AND a.id = e.to_id AND a.doc->>'name' = $3
                RETURNING e.doc, e.from_id, e.to_id""",
                                                     org, user_email, service_type, _j(change)), transaction, write=True)
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="update_user_sync_state")
            return None
        if not rows:
            return None
        first = min(rows, key=lambda r: (r["from_id"], r["to_id"]))
        return _relation(first["doc"], first["from_id"], first["to_id"])

    # ---- a drive's sync state ----------------------------------------------------------------------------------------
    async def get_drive_sync_state(self, drive_id: str, transaction: str | None = None) -> dict | None:
        org = current_org_id()
        try:
            d = await self._one("/* pipeshub:graph.get_drive_sync_state */ SELECT doc FROM graph.nodes WHERE org_id = $1 AND coll = 'drives' AND id = $2", org, drive_id, transaction=transaction)
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False, op="get_drive_sync_state")
            return None
        return _arango(d, _DRIVES) if d else None

    async def update_drive_sync_state(self, drive_id: str, state: str, transaction: str | None = None) -> dict | None:
        org = current_org_id()
        try:
            r = await self._q(lambda tx: tx.fetchrow("""/* pipeshub:graph.update_drive_sync_state */ UPDATE graph.nodes SET doc = doc || $3::jsonb
                WHERE org_id = $1 AND coll = 'drives' AND id = $2 RETURNING doc""",
                                                      org, drive_id, _j({"sync_state": state, "last_sync_update": get_epoch_timestamp_in_ms()})), transaction, write=True)
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="update_drive_sync_state")
            return None
        return _arango(_doc(r["doc"]), _DRIVES) if r else None

    # ---- page tokens -------------------------------------------------------------------------------------------------
    async def store_page_token(self, channel_id: str, resource_id: str, user_email: str, token: str, expiration: str | None = None,
                               transaction: str | None = None) -> dict | None:
        """One token per (user, channel, resource): storing again replaces it. The token is not logged."""
        current_org_id()
        try:
            key = f"page_token_{user_email}_{channel_id}_{resource_id}"
            await self.batch_upsert_nodes([{"id": key, "channelId": channel_id, "resourceId": resource_id, "userEmail": user_email, "token": token,
                                            "createdAtTimestamp": get_epoch_timestamp_in_ms(), "expiration": expiration}], _TOKENS, transaction=transaction)
            return await self.get_document(key, _TOKENS, transaction=transaction, raise_on_error=True)
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False, op="store_page_token")
            return None

    async def get_page_token_db(self, channel_id: str | None = None, resource_id: str | None = None, user_email: str | None = None,
                                transaction: str | None = None) -> dict | None:
        """The newest token matching the filters given (an empty filter is not a filter)."""
        org = current_org_id()
        try:
            d = await self._one("""/* pipeshub:graph.get_page_token_db */ SELECT doc FROM graph.nodes WHERE org_id = $1 AND coll = 'pageTokens'
                AND ($2::text IS NULL OR doc->>'channelId' = $2) AND ($3::text IS NULL OR doc->>'resourceId' = $3) AND ($4::text IS NULL OR doc->>'userEmail' = $4)
                ORDER BY doc->'createdAtTimestamp' DESC, id LIMIT 1""", org, channel_id or None, resource_id or None, user_email or None, transaction=transaction)
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False, op="get_page_token_db")
            return None
        return _arango(d, _TOKENS) if d else None

    # ---- indexing status ---------------------------------------------------------------------------------------------
    async def records_accept_indexed_copy(self) -> bool:
        return True      # documents hold any property

    async def backfill_indexed_copy_flags(self, batch_size: int = 10_000) -> int:
        """Mark COMPLETED records that have no ``hasIndexedCopy`` yet, in batches; the ambient org, or every org under a system context."""
        batch, total, errors = max(batch_size, 1), 0, []
        for org in await self._sweep_orgs():
            with self._sweep(org, errors):
                while True:
                    marked = await self._q(lambda tx: tx.fetchval("""/* pipeshub:graph.backfill_indexed_copy_flags */ WITH b AS (SELECT n.id FROM graph.nodes n
                        WHERE n.org_id = $1 AND n.coll = 'records' AND n.doc->>'indexingStatus' = $2 AND n.doc->$4::text IS NULL ORDER BY n.id LIMIT $3 FOR UPDATE SKIP LOCKED),
                        u AS (UPDATE graph.nodes n SET doc = n.doc || jsonb_build_object($4::text, true) FROM b WHERE n.org_id = $1 AND n.coll = 'records' AND n.id = b.id RETURNING 1)
                        SELECT count(*) FROM u""", current_org_id(), ProgressStatus.COMPLETED.value, batch, HAS_INDEXED_COPY), None, write=True)
                    total += marked
                    if marked < batch:
                        break
        self._raise_failed(errors)
        return total

    async def reset_indexing_status_for_connector(self, connector_id: str, status: str, exclude_statuses: list[str] | None = None, transaction: str | None = None, *,
                                                  only_statuses: list[str] | None = None, reason: str | None = None,
                                                  visibility: RecordVisibility = RecordVisibility.ALL) -> None:
        """Set the status of the connector's records (those in ``only_statuses`` when given, not those in ``exclude_statuses``). A record keeps its
        previous indexed copy, so the flag is not touched. A failure raises: the rebuild that follows must not run on stale statuses."""
        org = current_org_id()
        if not connector_id:
            return
        excluded = [s for s in (exclude_statuses or []) if isinstance(s, str) and s]
        included = [s for s in (only_statuses or []) if isinstance(s, str) and s]
        if only_statuses is not None and not included:
            return
        self._validator.validate_node_update(CollectionNames.RECORDS.value, {"indexingStatus": status, **({"reason": reason} if reason is not None else {})})
        try:
            run = sql_patch("n.doc", WriteKind.STATUS_VAR, now="$8::bigint", status="$3::text")
            await self._q(lambda tx: tx.execute(with_run_patch("""/* pipeshub:graph.reset_indexing_status_for_connector */ UPDATE graph.nodes n
                SET doc = n.doc || jsonb_build_object('indexingStatus', $3::text) || CASE WHEN $7::text IS NULL THEN '{}'::jsonb ELSE jsonb_build_object('reason', $7::text) END || {RUN_PATCH}
                WHERE n.org_id = $1 AND n.coll = 'records' AND n.doc->>'connectorId' = $2
                  AND (cardinality($4::text[]) = 0 OR NOT coalesce(n.doc->>'indexingStatus', '') = ANY($4::text[]))
                  AND ($5::text[] IS NULL OR n.doc->>'indexingStatus' = ANY($5::text[]))
                  AND ($6::int = 0 OR coalesce((n.doc->>'isDeleted')::boolean, false) = ($6::int = 2))""", run),
                                                 org, connector_id, status, excluded, included or None, _vis(visibility), reason, get_epoch_timestamp_in_ms()), transaction, write=True)
        except Exception:
            raise

    async def _promote_queued_copies(self, updates: list[dict], transaction: str | None,
                                     promoted_ids: list[str] | None = None) -> int:
        """Write each copy's new status only while it is still QUEUED, has the ``md5Checksum`` its update names and holds no
        Force reindex request, in the statement that checks it (what was stored after the copies were read is not
        overwritten). Returns how many copies were written; ``promoted_ids``, when given, gets their ids."""
        org = current_org_id()
        items = [{"id": u["id"], "doc": {f: v for f, v in u.items() if f != "id"}} for u in updates]
        for it in items:
            self._validator.validate_node_update("records", it["doc"])
        if not items:
            return 0
        rows = await self._q(lambda tx: tx.fetch("""/* pipeshub:graph.promote_queued_copies */ UPDATE graph.nodes n SET doc = (SELECT coalesce(jsonb_object_agg(_nv.key, _nv.value), '{}'::jsonb) FROM jsonb_each(n.doc || x.doc) AS _nv WHERE _nv.value <> 'null'::jsonb)
            FROM jsonb_to_recordset($2::jsonb) AS x(id text, doc jsonb)
            WHERE n.org_id = $1 AND n.coll = 'records' AND n.id = x.id AND n.doc->>'indexingStatus' = 'QUEUED' AND n.doc->>'refreshIntentId' IS NULL
              AND n.doc->>'md5Checksum' = x.doc->>'md5Checksum'
            RETURNING n.id""", org, _j(items)), transaction, write=True)
        written = rows or []
        if promoted_ids is not None:
            promoted_ids.extend(r["id"] for r in written)
        return len(written)

    async def update_queued_duplicates_status(self, record_id: str, new_indexing_status: str, virtual_record_id: str | None = None,
                                              transaction: str | None = None, reason: str | None = None, *, entities_owed: bool = False,
                                              promoted_ids: list[str] | None = None, run_md5: str | None) -> int:
        """Give the QUEUED live records of the same org with the reference record's md5 (and size, when it has one) its new status. One statement
        writes the status, the vrid and ``copy_enrichment_fields`` (the owed markers and due times) of every promoted copy, so a copy never holds
        COMPLETED without the markers of the enrichment it still owes. The count updated; -1 on a failure; 0 when the reference record has no md5
        or org. ``promoted_ids``, when given, gets the ids of the records updated.
        ``run_md5`` is the checksum of the content the status is about: 0 when the reference record holds other content by now, or it is None."""
        org = current_org_id()
        try:
            ref = await self._one("/* pipeshub:graph.queued_duplicates_ref */ SELECT doc FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = 'records' AND n.id = $2"
                                  " AND coalesce(n.doc->'isDeleted', 'null'::jsonb) <> 'true'::jsonb", org, record_id, transaction=transaction)
            if not ref or not ref.get("md5Checksum") or not ref.get(_ORG_FIELD):
                return 0      # a record without a checksum has nothing waiting on it; one without an org matches no one (fails closed, as dedup does)
            if not reference_still_stands(ref, new_indexing_status, virtual_record_id, run_md5):
                return 0
            ids = await self._md5_candidates(ref["md5Checksum"], transaction)
            if ids is not None and not ids:
                return 0
            args = [org, ref["md5Checksum"], record_id, ref[_ORG_FIELD], None if ref.get("sizeInBytes") is None else _j(ref["sizeInBytes"])]
            rows = await self._q(lambda tx: tx.fetch("""/* pipeshub:graph.queued_duplicates */ SELECT n.id, n.doc->>'mimeType' AS mime,
                  n.doc->>'recordName' AS record_name, n.doc->>'recordType' AS record_type, f.doc->>'extension' AS extension,
                  n.doc->>'connectorName' AS "connectorName", n.doc->>'externalRevisionId' AS revision, n.doc->>'indexedRevisionId' AS indexed_revision
                FROM graph.nodes n LEFT JOIN graph.nodes f ON f.org_id = n.org_id AND f.coll = 'files' AND f.id = n.id
                WHERE n.org_id = $1 AND n.coll = 'records' AND n.doc->>'md5Checksum' = $2 AND n.id <> $3 AND n.doc->>'indexingStatus' = 'QUEUED'
                  AND n.doc->>'orgId' = $4 AND coalesce(n.doc->'isDeleted', 'null'::jsonb) <> 'true'::jsonb
                  AND n.doc->>'refreshIntentId' IS NULL __NARROW__
                  AND ($5::jsonb IS NULL OR n.doc->'sizeInBytes' = $5::jsonb) ORDER BY n.id""".replace("__NARROW__", "AND n.id = ANY($6::text[])" if ids is not None else ""),
                                                  *args, *([ids] if ids is not None else [])), transaction)
            if not rows:
                return 0
            now = get_epoch_timestamp_in_ms()
            # A duplicate read by another parser than this copy's stays QUEUED (its own event, or the stranded-record sweep, releases it).
            queued = [{"id": r["id"], "mimeType": r["mime"], "recordName": r["record_name"], "recordType": r["record_type"]} for r in rows]
            files = {r["id"]: {"extension": r["extension"]} for r in rows}
            plan = None
            if new_indexing_status == "COMPLETED" and parser_identity.identity_write_enabled():
                plan = parser_identity.plan_promotions(ref, queued, files, at=now, vrid=virtual_record_id)
            rows = [r for r in rows if plan is None or r["id"] in plan]
            if not rows:
                return 0
            enrichment = copy_enrichment_fields(new_indexing_status, _arango(ref, "records"), now, entities_owed=entities_owed)
            updates = [{"id": r["id"], "indexingStatus": new_indexing_status, **indexed_copy_fields(new_indexing_status),
                        **revision_fields_of_copy({"connectorName": r["connectorName"], "externalRevisionId": r["revision"],
                                                   "indexedRevisionId": r["indexed_revision"]}, new_indexing_status),
                        "lastIndexTimestamp": now,
                        "isDirty": False, **taken_index_fields(new_indexing_status, virtual_record_id), "md5Checksum": ref["md5Checksum"], **enrichment, **({"reason": reason} if reason else {}),
                        **reference({}, WriteKind.STATUS_VAR, now, status=new_indexing_status), **(plan or {}).get(r["id"], {})}
                       for r in rows]
            if new_indexing_status in _RECONCILED_STATUSES:     # first: a crash between the writes leaves a marker that finds no copies, never promoted copies with nothing to trigger their taxonomy
                bookkeeping_ok = await self.batch_update_nodes([{"id": record_id, DUPLICATE_RECONCILE_PENDING_FIELD: True, DUPLICATE_RECONCILE_ATTEMPTS_FIELD: 0, DUPLICATE_RECONCILE_TOKEN_FIELD: next_reconcile_token(_arango(ref, "records")),
                                                                 DUPLICATE_RECONCILE_DUE_AT_FIELD: now + DUPLICATE_RECONCILE_GRACE_MS}], "records", transaction)
                if not bookkeeping_ok:
                    return -1
            return await self._promote_queued_copies(updates, transaction, promoted_ids)
        except SchemaValidationError:
            raise
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="update_queued_duplicates_status")
            return -1

    # ---- duplicate copies that owe a stage's enrichment ------------------------------------------------------------------
    @staticmethod
    def _owed(stage: str) -> tuple[str, str]:
        """The (marker, due-time) field names of ``stage``. They are constants of the interface, formatted into a statement (not bound), so that the
        partial index of the field is the one the planner reads."""
        if stage not in OWED_FIELDS:
            raise ValueError(f"unknown stage {stage!r}")
        return OWED_FIELDS[stage]

    async def owed_copies_for_revision(self, org_id: str, virtual_record_id: str, rev: str, stage: str, after_key: str, limit: int) -> list[dict]:
        org = current_org_id()
        marker, _due = self._owed(stage)
        if not org_id or org_id != org or limit <= 0:
            return []
        if not virtual_record_id:
            return []
        # Through the vetted reads by virtual record: under row-level security a plain statement cannot seek ``doc->>'virtualRecordId'`` (not
        # leakproof) and reads the whole org. A revision's records are few; the marker and the page are applied to them.
        if rev:
            sql = """/* pipeshub:graph.owed_copies_for_revision */ SELECT r.doc FROM graph.records_by_revision(ARRAY[$1]::text[], ARRAY[$2]::text[]) r
                WHERE coalesce(r.doc->>'contentRev', '') = $2 AND r.doc->>$3::text = 'true' AND r.node_id > $4 ORDER BY r.node_id LIMIT $5"""
        else:
            sql = """/* pipeshub:graph.owed_copies_for_revision */ SELECT r.doc FROM graph.records_by_virtual_id(ARRAY[$1]::text[]) r
                WHERE coalesce(r.doc->>'contentRev', '') = $2 AND r.doc->>$3::text = 'true' AND r.node_id > $4 ORDER BY r.node_id LIMIT $5"""
        rows = await self._q(lambda tx: tx.fetch(sql, virtual_record_id, rev, marker, after_key, limit), None)
        return [_arango(_doc(r["doc"]), "records") for r in rows]

    async def get_extraction_waiting_page(self, org_id: str, kind: str, after_key: str | None, limit: int) -> list[dict]:
        """One literal statement per set: its partial index (``nodes_record_extraction_queued`` / ``_deferred``) is chosen only when the
        predicate names its fields in the text; the page is a seek of the index in its own ``(org_id, id)`` order."""
        if kind not in EXTRACTION_WAITING_KINDS:
            raise ValueError(f"get_extraction_waiting_page pages {EXTRACTION_WAITING_KINDS}, not {kind!r}")
        org = current_org_id()
        if not org_id or org_id != org or limit <= 0:
            return []
        if kind == "queued":
            sql = """/* pipeshub:graph.extraction_waiting_page */ SELECT n.doc FROM graph.nodes n
                WHERE n.org_id = $1 AND n.coll = 'records' AND n.doc->>'indexingStatus' = 'COMPLETED' AND n.doc->>'extractionStatus' = 'QUEUED'
                  AND n.id > $2 ORDER BY n.id LIMIT $3"""
        else:
            sql = """/* pipeshub:graph.extraction_waiting_page */ SELECT n.doc FROM graph.nodes n
                WHERE n.org_id = $1 AND n.coll = 'records' AND n.doc->>'indexingStatus' = 'COMPLETED' AND n.doc->>'extractionStatus' = 'NOT_STARTED'
                  AND n.doc->>'extractionDeferred' = 'true' AND n.id > $2 ORDER BY n.id LIMIT $3"""
        rows = await self._q(lambda tx: tx.fetch(sql, org, after_key or "", limit), None)
        return [_arango(_doc(r["doc"]), "records") for r in rows]

    async def owed_copies_due(self, org_id: str, stage: str, due_at_or_before_ms: int, after: tuple[int, str] | None, limit: int) -> list[dict]:
        """Through the vetted ``graph.records_owed_due`` (graph_0039): under row-level security a plain statement cannot seek the due bound (a cast
        of ``->>``, not leakproof) and reads every owed row of the org; the function reads the stage's partial index from the bound."""
        org = current_org_id()
        self._owed(stage)
        if not org_id or org_id != org or limit <= 0:
            return []
        if limit > OWED_DUE_PAGE_MAX:
            raise ValueError(f"owed_copies_due pages at most {OWED_DUE_PAGE_MAX} rows (the vetted function's limit), not {limit}")
        after_due, after_id = after if after is not None else (None, "")
        rows = await self._q(lambda tx: tx.fetch(
            "/* pipeshub:graph.owed_copies_due */ SELECT doc FROM graph.records_owed_due($1, $2, $3, $4, $5)",
            stage, due_at_or_before_ms, limit, after_due, after_id), None)
        return [_arango(_doc(r["doc"]), "records") for r in rows]

    async def settle_owed_copy(self, record_id: str, rev: str, stage: str, fields: dict, *, keep_marker: bool = False,
                               expected_due_ms: int | None = None, fence_due: bool = False) -> bool:
        org = current_org_id()
        marker, due = self._owed(stage)
        self._validator.validate_node_update("records", fields)
        dropped = [due] if keep_marker else [marker, due]
        # owedSince leaves with the last marker: when this one goes and the other stage's is absent.
        since = "" if keep_marker else OWED_SINCE_FIELD
        return bool(await self._q(lambda tx: tx.fetchval("""/* pipeshub:graph.settle_owed_copy */ WITH u AS (UPDATE graph.nodes n
            SET doc = (SELECT coalesce(jsonb_object_agg(_nv.key, _nv.value), '{}'::jsonb) FROM jsonb_each((n.doc || $4::jsonb) - $5::text[]
                - CASE WHEN n.doc->>$11::text IS NULL THEN $10::text ELSE '' END) AS _nv WHERE _nv.value <> 'null'::jsonb)
            WHERE n.org_id = $1 AND n.coll = 'records' AND n.id = $2 AND n.doc->>'indexingStatus' = 'COMPLETED' AND coalesce(n.doc->>'contentRev', '') = $3
              AND n.doc->>$6::text = 'true' AND (NOT $9::boolean OR n.doc->>$7::text IS NOT DISTINCT FROM $8::bigint::text) RETURNING 1) SELECT count(*) FROM u""",
                                                  org, record_id, rev, _j(fields), dropped, marker, due, expected_due_ms, fence_due, since,
                                                  other_owed_marker(stage)), None, write=True))

    async def set_owed_due_time(self, record_id: str, rev: str, stage: str, due_at_ms: int | None, *, expected_due_ms: int | None = None,
                                fence_due: bool = False) -> bool:
        org = current_org_id()
        marker, due = self._owed(stage)
        return bool(await self._q(lambda tx: tx.fetchval("""/* pipeshub:graph.set_owed_due_time */ WITH u AS (UPDATE graph.nodes n
            SET doc = CASE WHEN $4::bigint IS NULL THEN n.doc - $6::text ELSE n.doc || jsonb_build_object($6::text, $4::bigint) END
            WHERE n.org_id = $1 AND n.coll = 'records' AND n.id = $2 AND coalesce(n.doc->>'contentRev', '') = $3 AND n.doc->>$5::text = 'true'
              AND (NOT $8::boolean OR n.doc->>$6::text IS NOT DISTINCT FROM $7::bigint::text) RETURNING 1) SELECT count(*) FROM u""",
                                                  org, record_id, rev, due_at_ms, marker, due, expected_due_ms, fence_due), None, write=True))

    async def remove_orphan_owed_markers(self, record_id: str, rev: str) -> bool:
        org = current_org_id()
        keys = [name for pair in OWED_FIELDS.values() for name in pair] + [OWED_SINCE_FIELD]
        return bool(await self._q(lambda tx: tx.fetchval("""/* pipeshub:graph.remove_orphan_owed_markers */ WITH u AS (UPDATE graph.nodes n
            SET doc = n.doc - $4::text[]
            WHERE n.org_id = $1 AND n.coll = 'records' AND n.id = $2
              AND n.doc->>'indexingStatus' IS DISTINCT FROM 'COMPLETED' AND coalesce(n.doc->>'contentRev', '') = $3
              AND n.doc ?| $4::text[] RETURNING 1) SELECT count(*) FROM u""", org, record_id, rev, keys), None, write=True))
