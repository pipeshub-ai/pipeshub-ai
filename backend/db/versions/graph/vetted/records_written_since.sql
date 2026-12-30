-- generated from the manifest by python -m db.lib.vetted render: edit the manifest, not this file
GRANT pipeshub_vetted_graph TO pipeshub_owner WITH SET TRUE;
GRANT USAGE ON SCHEMA graph TO pipeshub_vetted_graph;           -- the body names objects of its own schema
GRANT CREATE ON SCHEMA graph TO pipeshub_vetted_graph;
SET LOCAL ROLE pipeshub_vetted_graph;
CREATE FUNCTION graph.records_written_since(p_connector_id text, p_since numeric, p_after_id text DEFAULT '', p_limit int DEFAULT 500)
RETURNS TABLE (node_id text, written_at jsonb) LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, graph, pg_temp
SET standard_conforming_strings = on
SET plan_cache_mode = force_custom_plan
AS $fn$
DECLARE v_org text := NULLIF(current_setting('app.org_id', true), '');
BEGIN
  IF p_connector_id IS NULL THEN RAISE EXCEPTION 'records_written_since: p_connector_id is required' USING ERRCODE = '22023'; END IF;
  IF length(p_connector_id) NOT BETWEEN 1 AND 200 THEN RAISE EXCEPTION 'records_written_since: p_connector_id length must be 1..200' USING ERRCODE = '22023'; END IF;
  IF p_since IS NULL THEN RAISE EXCEPTION 'records_written_since: p_since is required' USING ERRCODE = '22023'; END IF;
  IF p_after_id IS NULL THEN RAISE EXCEPTION 'records_written_since: p_after_id is required' USING ERRCODE = '22023'; END IF;
  IF length(p_after_id) NOT BETWEEN 0 AND 200 THEN RAISE EXCEPTION 'records_written_since: p_after_id length must be 0..200' USING ERRCODE = '22023'; END IF;
  IF p_limit IS NULL THEN RAISE EXCEPTION 'records_written_since: p_limit is required' USING ERRCODE = '22023'; END IF;
  IF p_limit NOT BETWEEN 1 AND 1000 THEN RAISE EXCEPTION 'records_written_since: p_limit must be 1..1000' USING ERRCODE = '22023'; END IF;
  IF v_org IS NULL THEN RETURN; END IF;       -- no org (or someone else's): no rows, the same answer
  RETURN QUERY SELECT n.id, n.doc->'updatedAtTimestamp' FROM graph.nodes n
    WHERE n.org_id = v_org AND n.coll = 'records' AND n.doc->>'connectorId' = p_connector_id
      AND jsonb_typeof(n.doc->'updatedAtTimestamp') = 'number'
      AND (n.doc->'updatedAtTimestamp', n.id COLLATE ucs_basic) > (to_jsonb(p_since), p_after_id COLLATE ucs_basic)
    ORDER BY n.doc->>'connectorId', n.doc->'updatedAtTimestamp', n.id COLLATE ucs_basic LIMIT p_limit;      -- the connector and time in the order, as records_updated_since
END $fn$;
REVOKE ALL ON FUNCTION graph.records_written_since(text, numeric, text, int) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION graph.records_written_since(text, numeric, text, int) TO pipeshub_connectors;
SET LOCAL ROLE pipeshub_owner;
REVOKE CREATE ON SCHEMA graph FROM pipeshub_vetted_graph;
REVOKE pipeshub_vetted_graph FROM pipeshub_owner;
SELECT kernel.register_function('graph.records_written_since(text, numeric, text, int)', 'read', NULL, 'org', true);
