-- generated from the manifest by python -m db.lib.vetted render: edit the manifest, not this file
GRANT pipeshub_vetted_graph TO pipeshub_owner WITH SET TRUE;
GRANT USAGE ON SCHEMA graph TO pipeshub_vetted_graph;           -- the body names objects of its own schema
GRANT CREATE ON SCHEMA graph TO pipeshub_vetted_graph;
SET LOCAL ROLE pipeshub_vetted_graph;
CREATE FUNCTION graph.records_count_by_status(p_connector_id text, p_statuses text[], p_skip_mimes text[], p_reasons boolean DEFAULT false)
RETURNS TABLE (status text, reason text, cnt bigint) LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, graph, pg_temp
SET standard_conforming_strings = on
SET plan_cache_mode = force_custom_plan
AS $fn$
DECLARE v_org text := NULLIF(current_setting('app.org_id', true), '');
BEGIN
  IF p_connector_id IS NULL THEN RAISE EXCEPTION 'records_count_by_status: p_connector_id is required' USING ERRCODE = '22023'; END IF;
  IF length(p_connector_id) NOT BETWEEN 1 AND 200 THEN RAISE EXCEPTION 'records_count_by_status: p_connector_id length must be 1..200' USING ERRCODE = '22023'; END IF;
  IF p_statuses IS NULL THEN RAISE EXCEPTION 'records_count_by_status: p_statuses is required' USING ERRCODE = '22023'; END IF;
  IF cardinality(p_statuses) > 64 THEN RAISE EXCEPTION 'records_count_by_status: p_statuses takes at most 64 items' USING ERRCODE = '22023'; END IF;
  IF EXISTS (SELECT 1 FROM unnest(p_statuses) e WHERE e IS NULL) THEN RAISE EXCEPTION 'records_count_by_status: p_statuses has a NULL item' USING ERRCODE = '22023'; END IF;
  IF EXISTS (SELECT 1 FROM unnest(p_statuses) e WHERE e IS NOT NULL AND length(e) NOT BETWEEN 1 AND 200) THEN RAISE EXCEPTION 'records_count_by_status: p_statuses has an item of the wrong length' USING ERRCODE = '22023'; END IF;
  IF p_skip_mimes IS NULL THEN RAISE EXCEPTION 'records_count_by_status: p_skip_mimes is required' USING ERRCODE = '22023'; END IF;
  IF cardinality(p_skip_mimes) > 64 THEN RAISE EXCEPTION 'records_count_by_status: p_skip_mimes takes at most 64 items' USING ERRCODE = '22023'; END IF;
  IF EXISTS (SELECT 1 FROM unnest(p_skip_mimes) e WHERE e IS NULL) THEN RAISE EXCEPTION 'records_count_by_status: p_skip_mimes has a NULL item' USING ERRCODE = '22023'; END IF;
  IF EXISTS (SELECT 1 FROM unnest(p_skip_mimes) e WHERE e IS NOT NULL AND length(e) NOT BETWEEN 1 AND 200) THEN RAISE EXCEPTION 'records_count_by_status: p_skip_mimes has an item of the wrong length' USING ERRCODE = '22023'; END IF;
  IF p_reasons IS NULL THEN RAISE EXCEPTION 'records_count_by_status: p_reasons is required' USING ERRCODE = '22023'; END IF;
  IF v_org IS NULL THEN RETURN; END IF;       -- no org (or someone else's): no rows, the same answer
  RETURN QUERY SELECT n.doc->>'indexingStatus', CASE WHEN p_reasons THEN n.doc->>'reason' END, count(*) FROM graph.nodes n
    WHERE n.org_id = v_org AND n.coll = 'records' AND n.doc->>'connectorId' = p_connector_id AND n.doc->>'indexingStatus' = ANY(p_statuses)
      AND n.doc->'isInternal' IS DISTINCT FROM to_jsonb(true) AND n.doc->'isPlaceholder' IS DISTINCT FROM to_jsonb(true)
      AND n.doc->'isDeleted' IS DISTINCT FROM to_jsonb(true) AND NOT coalesce(n.doc->>'mimeType', '') = ANY(p_skip_mimes)
    GROUP BY 1, 2 ORDER BY 3 DESC, 1, 2 LIMIT 1000;      -- past the statuses' own number (64) only with p_reasons, whose reader keeps the largest few
END $fn$;
REVOKE ALL ON FUNCTION graph.records_count_by_status(text, text[], text[], boolean) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION graph.records_count_by_status(text, text[], text[], boolean) TO pipeshub_connectors;
GRANT EXECUTE ON FUNCTION graph.records_count_by_status(text, text[], text[], boolean) TO pipeshub_indexing;
GRANT EXECUTE ON FUNCTION graph.records_count_by_status(text, text[], text[], boolean) TO pipeshub_query;
SET LOCAL ROLE pipeshub_owner;
REVOKE CREATE ON SCHEMA graph FROM pipeshub_vetted_graph;
REVOKE pipeshub_vetted_graph FROM pipeshub_owner;
SELECT kernel.register_function('graph.records_count_by_status(text, text[], text[], boolean)', 'read', NULL, 'org', true);
