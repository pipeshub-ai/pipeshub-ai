-- generated from the manifest by python -m db.lib.vetted render: edit the manifest, not this file
GRANT pipeshub_vetted_graph TO pipeshub_owner WITH SET TRUE;
GRANT USAGE ON SCHEMA graph TO pipeshub_vetted_graph;           -- the body names objects of its own schema
GRANT CREATE ON SCHEMA graph TO pipeshub_vetted_graph;
SET LOCAL ROLE pipeshub_vetted_graph;
CREATE FUNCTION graph.system_owed_link_states(p_before jsonb, p_limit int)
RETURNS TABLE (org_id text, node_id text, work text, at_ms text) LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, graph, pg_temp
SET standard_conforming_strings = on
AS $fn$
BEGIN
  IF p_before IS NULL THEN RAISE EXCEPTION 'system_owed_link_states: p_before is required' USING ERRCODE = '22023'; END IF;
  IF p_limit IS NULL THEN RAISE EXCEPTION 'system_owed_link_states: p_limit is required' USING ERRCODE = '22023'; END IF;
  IF p_limit NOT BETWEEN 1 AND 10000 THEN RAISE EXCEPTION 'system_owed_link_states: p_limit must be 1..10000' USING ERRCODE = '22023'; END IF;
  IF current_setting('app.org_id', true) <> '' THEN RETURN; END IF;
  RETURN QUERY SELECT n.org_id, n.id, n.doc->>'work', n.doc->>'workAt' FROM graph.nodes n
    WHERE n.coll = 'linkStates' AND n.doc ? 'work' AND n.doc->'workAt' <= p_before
    ORDER BY n.doc->'workAt', n.id LIMIT p_limit;
END $fn$;
REVOKE ALL ON FUNCTION graph.system_owed_link_states(jsonb, int) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION graph.system_owed_link_states(jsonb, int) TO pipeshub_connectors;
SET LOCAL ROLE pipeshub_owner;
REVOKE CREATE ON SCHEMA graph FROM pipeshub_vetted_graph;
REVOKE pipeshub_vetted_graph FROM pipeshub_owner;
SELECT kernel.register_function('graph.system_owed_link_states(jsonb, int)', 'read', NULL, 'global', false);
