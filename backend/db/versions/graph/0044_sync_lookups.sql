-- graph.stats_log_change returns at once on a statement that changed no row (graph_0021's body otherwise).
CREATE OR REPLACE FUNCTION graph.stats_log_change() RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, graph, pg_temp SET enable_nestloop = off SET jit = off AS $fn$
BEGIN
  IF TG_OP = 'DELETE' THEN
    IF NOT EXISTS (SELECT 1 FROM oldtab) THEN RETURN NULL; END IF;
  ELSIF NOT EXISTS (SELECT 1 FROM newtab) THEN RETURN NULL; END IF;
  IF current_user = 'pipeshub_restore' THEN
    RETURN NULL;
  END IF;
  IF TG_TABLE_NAME = 'nodes' THEN
    IF TG_OP = 'INSERT' THEN
      INSERT INTO graph.stats_changes (org_id, keys)
        SELECT n.org_id, array_agg(DISTINCT CASE n.coll WHEN 'records' THEN 'r:' WHEN 'apps' THEN 'a:' ELSE 's:' END || n.id) FROM newtab n
        WHERE n.coll IN ('records', 'apps') OR (n.coll = 'stageStates' AND right(n.id, 9) = ':entities') GROUP BY 1;
    ELSIF TG_OP = 'DELETE' THEN
      INSERT INTO graph.stats_changes (org_id, keys)
        SELECT o.org_id, array_agg(DISTINCT CASE o.coll WHEN 'records' THEN 'r:' WHEN 'apps' THEN 'a:' ELSE 's:' END || o.id) FROM oldtab o
        WHERE o.coll IN ('records', 'apps') OR (o.coll = 'stageStates' AND right(o.id, 9) = ':entities') GROUP BY 1;
    ELSE
      INSERT INTO graph.stats_changes (org_id, keys) SELECT c.org_id, array_agg(DISTINCT CASE c.coll WHEN 'records' THEN 'r:' WHEN 'apps' THEN 'a:' ELSE 's:' END || c.id) FROM (
          SELECT n.org_id, n.coll, n.id FROM newtab n LEFT JOIN oldtab o ON o.org_id = n.org_id AND o.coll = n.coll AND o.id = n.id
          WHERE (n.coll = 'records' AND (o.id IS NULL OR (n.doc->'recordType', n.doc->'indexingStatus', n.doc->'extractionStatus', n.doc->'isInternal', n.doc->'isPlaceholder',
                   n.doc->'isDeleted', n.doc->'mimeType', n.doc->'virtualRecordId', n.doc->'contentRev') IS DISTINCT FROM (o.doc->'recordType', o.doc->'indexingStatus',
                   o.doc->'extractionStatus', o.doc->'isInternal', o.doc->'isPlaceholder', o.doc->'isDeleted', o.doc->'mimeType', o.doc->'virtualRecordId', o.doc->'contentRev')))
             OR (n.coll = 'stageStates' AND right(n.id, 9) = ':entities' AND (o.id IS NULL OR n.doc->'status' IS DISTINCT FROM o.doc->'status'))
             OR (n.coll = 'apps' AND (o.id IS NULL OR n.doc->'type' IS DISTINCT FROM o.doc->'type'))
          UNION ALL SELECT o.org_id, o.coll, o.id FROM oldtab o LEFT JOIN newtab n ON n.org_id = o.org_id AND n.coll = o.coll AND n.id = o.id
          WHERE n.id IS NULL AND (o.coll IN ('records', 'apps') OR (o.coll = 'stageStates' AND right(o.id, 9) = ':entities'))) c
        GROUP BY 1;
    END IF;
  ELSIF TG_OP = 'INSERT' THEN
    INSERT INTO graph.stats_changes (org_id, keys)
      SELECT e.org_id, array_agg(DISTINCT CASE e.from_coll WHEN 'records' THEN 'r:' ELSE 'g:' END || e.from_id) FROM newtab e
      WHERE e.coll = 'belongsTo' AND e.from_coll IN ('records', 'recordGroups') AND e.to_coll IN ('recordGroups', 'apps') GROUP BY 1;
  ELSIF TG_OP = 'DELETE' THEN
    INSERT INTO graph.stats_changes (org_id, keys)
      SELECT e.org_id, array_agg(DISTINCT CASE e.from_coll WHEN 'records' THEN 'r:' ELSE 'g:' END || e.from_id) FROM oldtab e
      WHERE e.coll = 'belongsTo' AND e.from_coll IN ('records', 'recordGroups') AND e.to_coll IN ('recordGroups', 'apps') GROUP BY 1;
  ELSE      -- a link's document does not count: only a link whose ends changed (an update of the key columns) is logged, both its old and its new source
    INSERT INTO graph.stats_changes (org_id, keys) SELECT c.org_id, array_agg(DISTINCT CASE c.from_coll WHEN 'records' THEN 'r:' ELSE 'g:' END || c.from_id) FROM (
        SELECT n.org_id, n.from_coll, n.from_id, n.coll, n.to_coll FROM newtab n WHERE NOT EXISTS (SELECT 1 FROM oldtab o
          WHERE o.org_id = n.org_id AND o.coll = n.coll AND o.from_coll = n.from_coll AND o.from_id = n.from_id AND o.to_coll = n.to_coll AND o.to_id = n.to_id AND o.ekey = n.ekey)
        UNION ALL SELECT o.org_id, o.from_coll, o.from_id, o.coll, o.to_coll FROM oldtab o WHERE NOT EXISTS (SELECT 1 FROM newtab n
          WHERE o.org_id = n.org_id AND o.coll = n.coll AND o.from_coll = n.from_coll AND o.from_id = n.from_id AND o.to_coll = n.to_coll AND o.to_id = n.to_id AND o.ekey = n.ekey)) c
      WHERE c.coll = 'belongsTo' AND c.from_coll IN ('records', 'recordGroups') AND c.to_coll IN ('recordGroups', 'apps') GROUP BY 1;
  END IF;
  RETURN NULL;
END $fn$;
SELECT kernel.exempt_trigger('graph.stats_log_change()', 'inserts the keys of the changed nodes and belongs-to links into graph.stats_changes as the writer of graph.*, in its transaction; reads nothing but its transition tables', 'security-review');
