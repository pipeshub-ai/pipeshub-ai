-- generated from the manifest by python -m db.lib.vetted render: edit the manifest, not this file
GRANT pipeshub_vetted_graph TO pipeshub_owner WITH SET TRUE;
GRANT USAGE ON SCHEMA graph TO pipeshub_vetted_graph;           -- the body names objects of its own schema
GRANT CREATE ON SCHEMA graph TO pipeshub_vetted_graph;
SET LOCAL ROLE pipeshub_vetted_graph;
CREATE FUNCTION graph.records_indexed_since(p_connector_id text, p_statuses text[], p_since bigint)
RETURNS TABLE (cnt bigint, first_at jsonb) LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, graph, pg_temp
SET standard_conforming_strings = on
SET plan_cache_mode = force_custom_plan
AS $fn$
DECLARE v_org text := NULLIF(current_setting('app.org_id', true), '');
BEGIN
  IF p_connector_id IS NULL THEN RAISE EXCEPTION 'records_indexed_since: p_connector_id is required' USING ERRCODE = '22023'; END IF;
  IF length(p_connector_id) NOT BETWEEN 1 AND 200 THEN RAISE EXCEPTION 'records_indexed_since: p_connector_id length must be 1..200' USING ERRCODE = '22023'; END IF;
  IF p_statuses IS NULL THEN RAISE EXCEPTION 'records_indexed_since: p_statuses is required' USING ERRCODE = '22023'; END IF;
  IF cardinality(p_statuses) > 64 THEN RAISE EXCEPTION 'records_indexed_since: p_statuses takes at most 64 items' USING ERRCODE = '22023'; END IF;
  IF EXISTS (SELECT 1 FROM unnest(p_statuses) e WHERE e IS NULL) THEN RAISE EXCEPTION 'records_indexed_since: p_statuses has a NULL item' USING ERRCODE = '22023'; END IF;
  IF EXISTS (SELECT 1 FROM unnest(p_statuses) e WHERE e IS NOT NULL AND length(e) NOT BETWEEN 1 AND 200) THEN RAISE EXCEPTION 'records_indexed_since: p_statuses has an item of the wrong length' USING ERRCODE = '22023'; END IF;
  IF p_since IS NULL THEN RAISE EXCEPTION 'records_indexed_since: p_since is required' USING ERRCODE = '22023'; END IF;
  IF v_org IS NULL THEN RETURN; END IF;       -- no org (or someone else's): no rows, the same answer
  RETURN QUERY SELECT count(*), (array_agg(n.doc->'lastIndexTimestamp' ORDER BY n.doc->'lastIndexTimestamp'))[1] FROM graph.nodes n
    WHERE n.org_id = v_org AND n.coll = 'records' AND n.doc->>'connectorId' = p_connector_id AND n.doc->>'indexingStatus' = ANY(p_statuses)
      AND jsonb_typeof(n.doc->'lastIndexTimestamp') = 'number' AND n.doc->'lastIndexTimestamp' > to_jsonb(p_since)
    LIMIT 1;
END $fn$;
REVOKE ALL ON FUNCTION graph.records_indexed_since(text, text[], bigint) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION graph.records_indexed_since(text, text[], bigint) TO pipeshub_connectors;
GRANT EXECUTE ON FUNCTION graph.records_indexed_since(text, text[], bigint) TO pipeshub_indexing;
GRANT EXECUTE ON FUNCTION graph.records_indexed_since(text, text[], bigint) TO pipeshub_query;
SET LOCAL ROLE pipeshub_owner;
REVOKE CREATE ON SCHEMA graph FROM pipeshub_vetted_graph;
REVOKE pipeshub_vetted_graph FROM pipeshub_owner;
SELECT kernel.register_function('graph.records_indexed_since(text, text[], bigint)', 'read', NULL, 'org', true);
