-- generated from the manifest by python -m db.lib.vetted render: edit the manifest, not this file
GRANT pipeshub_vetted_graph TO pipeshub_owner WITH SET TRUE;
GRANT USAGE ON SCHEMA graph TO pipeshub_vetted_graph;           -- the body names objects of its own schema
GRANT CREATE ON SCHEMA graph TO pipeshub_vetted_graph;
SET LOCAL ROLE pipeshub_vetted_graph;
CREATE FUNCTION graph.records_owed_due(p_stage text, p_due bigint, p_limit int, p_after_due bigint DEFAULT NULL, p_after_id text DEFAULT '')
RETURNS TABLE (node_id text, doc jsonb) LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, graph, pg_temp
SET standard_conforming_strings = on
SET plan_cache_mode = force_custom_plan
AS $fn$
DECLARE v_org text := NULLIF(current_setting('app.org_id', true), '');
BEGIN
  IF p_stage IS NULL THEN RAISE EXCEPTION 'records_owed_due: p_stage is required' USING ERRCODE = '22023'; END IF;
  IF p_stage NOT IN ('classify', 'entities') THEN RAISE EXCEPTION 'records_owed_due: p_stage is not one of the allowed values' USING ERRCODE = '22023'; END IF;
  IF p_due IS NULL THEN RAISE EXCEPTION 'records_owed_due: p_due is required' USING ERRCODE = '22023'; END IF;
  IF p_limit IS NULL THEN RAISE EXCEPTION 'records_owed_due: p_limit is required' USING ERRCODE = '22023'; END IF;
  IF p_limit NOT BETWEEN 1 AND 1000 THEN RAISE EXCEPTION 'records_owed_due: p_limit must be 1..1000' USING ERRCODE = '22023'; END IF;
  IF p_after_id IS NULL THEN RAISE EXCEPTION 'records_owed_due: p_after_id is required' USING ERRCODE = '22023'; END IF;
  IF length(p_after_id) NOT BETWEEN 0 AND 200 THEN RAISE EXCEPTION 'records_owed_due: p_after_id length must be 0..200' USING ERRCODE = '22023'; END IF;
  IF v_org IS NULL THEN RETURN; END IF;       -- no org (or someone else's): no rows, the same answer
  IF p_stage = 'classify' THEN
    RETURN QUERY SELECT n.id, n.doc FROM graph.nodes n
      WHERE n.org_id = v_org AND n.coll = 'records' AND n.doc->>'classifyOwedDueAt' IS NOT NULL AND n.doc->'classifyOwedDueAt' <= to_jsonb(p_due)
        AND (p_after_due IS NULL OR (n.doc->'classifyOwedDueAt', n.id) > (to_jsonb(p_after_due), p_after_id))
      ORDER BY n.doc->'classifyOwedDueAt', n.id LIMIT p_limit;
  ELSE
    RETURN QUERY SELECT n.id, n.doc FROM graph.nodes n
      WHERE n.org_id = v_org AND n.coll = 'records' AND n.doc->>'entitiesOwedDueAt' IS NOT NULL AND n.doc->'entitiesOwedDueAt' <= to_jsonb(p_due)
        AND (p_after_due IS NULL OR (n.doc->'entitiesOwedDueAt', n.id) > (to_jsonb(p_after_due), p_after_id))
      ORDER BY n.doc->'entitiesOwedDueAt', n.id LIMIT p_limit;
  END IF;
END $fn$;
REVOKE ALL ON FUNCTION graph.records_owed_due(text, bigint, int, bigint, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION graph.records_owed_due(text, bigint, int, bigint, text) TO pipeshub_connectors;
GRANT EXECUTE ON FUNCTION graph.records_owed_due(text, bigint, int, bigint, text) TO pipeshub_indexing;
SET LOCAL ROLE pipeshub_owner;
REVOKE CREATE ON SCHEMA graph FROM pipeshub_vetted_graph;
REVOKE pipeshub_vetted_graph FROM pipeshub_owner;
SELECT kernel.register_function('graph.records_owed_due(text, bigint, int, bigint, text)', 'read', NULL, 'org', true);
