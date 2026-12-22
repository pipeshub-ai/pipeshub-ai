-- generated from the manifest by python -m db.lib.vetted render: edit the manifest, not this file
GRANT pipeshub_vetted_graph TO pipeshub_owner WITH SET TRUE;
GRANT USAGE ON SCHEMA graph TO pipeshub_vetted_graph;           -- the body names objects of its own schema
GRANT CREATE ON SCHEMA graph TO pipeshub_vetted_graph;
SET LOCAL ROLE pipeshub_vetted_graph;
CREATE FUNCTION graph.records_by_md5(p_md5 text, p_limit int)
RETURNS TABLE (node_id text, doc jsonb) LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, graph, pg_temp
SET standard_conforming_strings = on
SET plan_cache_mode = force_custom_plan
AS $fn$
DECLARE v_org text := NULLIF(current_setting('app.org_id', true), '');
BEGIN
  IF p_md5 IS NULL THEN RAISE EXCEPTION 'records_by_md5: p_md5 is required' USING ERRCODE = '22023'; END IF;
  IF length(p_md5) NOT BETWEEN 1 AND 200 THEN RAISE EXCEPTION 'records_by_md5: p_md5 length must be 1..200' USING ERRCODE = '22023'; END IF;
  IF p_limit IS NULL THEN RAISE EXCEPTION 'records_by_md5: p_limit is required' USING ERRCODE = '22023'; END IF;
  IF p_limit NOT BETWEEN 1 AND 10000 THEN RAISE EXCEPTION 'records_by_md5: p_limit must be 1..10000' USING ERRCODE = '22023'; END IF;
  IF v_org IS NULL THEN RETURN; END IF;       -- no org (or someone else's): no rows, the same answer
  RETURN QUERY SELECT n.id, n.doc FROM graph.nodes n
    WHERE n.org_id = v_org AND n.coll = 'records' AND n.doc->>'md5Checksum' = p_md5
    LIMIT p_limit;
END $fn$;
REVOKE ALL ON FUNCTION graph.records_by_md5(text, int) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION graph.records_by_md5(text, int) TO pipeshub_connectors;
GRANT EXECUTE ON FUNCTION graph.records_by_md5(text, int) TO pipeshub_indexing;
GRANT EXECUTE ON FUNCTION graph.records_by_md5(text, int) TO pipeshub_query;
SET LOCAL ROLE pipeshub_owner;
REVOKE CREATE ON SCHEMA graph FROM pipeshub_vetted_graph;
REVOKE pipeshub_vetted_graph FROM pipeshub_owner;
SELECT kernel.register_function('graph.records_by_md5(text, int)', 'read', NULL, 'org', true);
