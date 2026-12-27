-- generated from the manifest by python -m db.lib.vetted render: edit the manifest, not this file
GRANT pipeshub_vetted_graph TO pipeshub_owner WITH SET TRUE;
GRANT USAGE ON SCHEMA graph TO pipeshub_vetted_graph;           -- the body names objects of its own schema
GRANT CREATE ON SCHEMA graph TO pipeshub_vetted_graph;
SET LOCAL ROLE pipeshub_vetted_graph;
CREATE FUNCTION graph.records_version_time_pending(p_connector_id text, p_limit int, p_before_at bigint DEFAULT NULL, p_before_id text DEFAULT '')
RETURNS TABLE (node_id text, doc jsonb) LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, graph, pg_temp
SET standard_conforming_strings = on
SET plan_cache_mode = force_custom_plan
AS $fn$
DECLARE v_org text := NULLIF(current_setting('app.org_id', true), '');
BEGIN
  IF p_connector_id IS NULL THEN RAISE EXCEPTION 'records_version_time_pending: p_connector_id is required' USING ERRCODE = '22023'; END IF;
  IF length(p_connector_id) NOT BETWEEN 1 AND 200 THEN RAISE EXCEPTION 'records_version_time_pending: p_connector_id length must be 1..200' USING ERRCODE = '22023'; END IF;
  IF p_limit IS NULL THEN RAISE EXCEPTION 'records_version_time_pending: p_limit is required' USING ERRCODE = '22023'; END IF;
  IF p_limit NOT BETWEEN 1 AND 1000 THEN RAISE EXCEPTION 'records_version_time_pending: p_limit must be 1..1000' USING ERRCODE = '22023'; END IF;
  IF p_before_id IS NULL THEN RAISE EXCEPTION 'records_version_time_pending: p_before_id is required' USING ERRCODE = '22023'; END IF;
  IF length(p_before_id) NOT BETWEEN 0 AND 200 THEN RAISE EXCEPTION 'records_version_time_pending: p_before_id length must be 0..200' USING ERRCODE = '22023'; END IF;
  IF v_org IS NULL THEN RETURN; END IF;       -- no org (or someone else's): no rows, the same answer
  RETURN QUERY SELECT n.id, n.doc FROM graph.nodes n
    WHERE n.org_id = v_org AND n.coll = 'records' AND (n.doc->>'connectorId') COLLATE ucs_basic = p_connector_id AND n.doc->>'sourceVersionPendingAt' IS NOT NULL
      AND (p_before_at IS NULL OR (n.doc->'sourceVersionPendingAt', n.id COLLATE ucs_basic) < (to_jsonb(p_before_at), p_before_id COLLATE ucs_basic))
    ORDER BY (n.doc->>'connectorId') COLLATE ucs_basic DESC, n.doc->'sourceVersionPendingAt' DESC, n.id COLLATE ucs_basic DESC LIMIT p_limit;
END $fn$;
REVOKE ALL ON FUNCTION graph.records_version_time_pending(text, int, bigint, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION graph.records_version_time_pending(text, int, bigint, text) TO pipeshub_connectors;
SET LOCAL ROLE pipeshub_owner;
REVOKE CREATE ON SCHEMA graph FROM pipeshub_vetted_graph;
REVOKE pipeshub_vetted_graph FROM pipeshub_owner;
SELECT kernel.register_function('graph.records_version_time_pending(text, int, bigint, text)', 'read', NULL, 'org', true);
