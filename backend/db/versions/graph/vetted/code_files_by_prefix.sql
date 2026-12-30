-- generated from the manifest by python -m db.lib.vetted render: edit the manifest, not this file
GRANT pipeshub_vetted_graph TO pipeshub_owner WITH SET TRUE;
GRANT USAGE ON SCHEMA graph TO pipeshub_vetted_graph;           -- the body names objects of its own schema
GRANT CREATE ON SCHEMA graph TO pipeshub_vetted_graph;
SET LOCAL ROLE pipeshub_vetted_graph;
CREATE FUNCTION graph.code_files_by_prefix(p_connector_id text, p_group_id text, p_prefix text, p_limit int)
RETURNS TABLE (node_id text, doc jsonb) LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, graph, pg_temp
SET standard_conforming_strings = on
SET plan_cache_mode = force_custom_plan
AS $fn$
DECLARE v_org text := NULLIF(current_setting('app.org_id', true), '');
BEGIN
  IF p_connector_id IS NULL THEN RAISE EXCEPTION 'code_files_by_prefix: p_connector_id is required' USING ERRCODE = '22023'; END IF;
  IF length(p_connector_id) NOT BETWEEN 1 AND 200 THEN RAISE EXCEPTION 'code_files_by_prefix: p_connector_id length must be 1..200' USING ERRCODE = '22023'; END IF;
  IF p_group_id IS NULL THEN RAISE EXCEPTION 'code_files_by_prefix: p_group_id is required' USING ERRCODE = '22023'; END IF;
  IF length(p_group_id) NOT BETWEEN 0 AND 200 THEN RAISE EXCEPTION 'code_files_by_prefix: p_group_id length must be 0..200' USING ERRCODE = '22023'; END IF;
  IF p_prefix IS NULL THEN RAISE EXCEPTION 'code_files_by_prefix: p_prefix is required' USING ERRCODE = '22023'; END IF;
  IF length(p_prefix) NOT BETWEEN 0 AND 4096 THEN RAISE EXCEPTION 'code_files_by_prefix: p_prefix length must be 0..4096' USING ERRCODE = '22023'; END IF;
  IF p_limit IS NULL THEN RAISE EXCEPTION 'code_files_by_prefix: p_limit is required' USING ERRCODE = '22023'; END IF;
  IF p_limit NOT BETWEEN 1 AND 20000 THEN RAISE EXCEPTION 'code_files_by_prefix: p_limit must be 1..20000' USING ERRCODE = '22023'; END IF;
  IF v_org IS NULL THEN RETURN; END IF;       -- no org (or someone else's): no rows, the same answer
  RETURN QUERY SELECT n.id, n.doc FROM graph.nodes n
    WHERE n.org_id = v_org AND n.coll = 'codeFiles' AND n.doc->>'connectorId' = p_connector_id
      AND (p_group_id = '' OR n.doc->>'recordGroupId' = p_group_id)
      AND n.doc->>'filePath' ~>=~ p_prefix AND n.doc->>'filePath' ~<~ (p_prefix || chr(1114111)) LIMIT p_limit;
END $fn$;
REVOKE ALL ON FUNCTION graph.code_files_by_prefix(text, text, text, int) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION graph.code_files_by_prefix(text, text, text, int) TO pipeshub_connectors;
GRANT EXECUTE ON FUNCTION graph.code_files_by_prefix(text, text, text, int) TO pipeshub_indexing;
GRANT EXECUTE ON FUNCTION graph.code_files_by_prefix(text, text, text, int) TO pipeshub_query;
SET LOCAL ROLE pipeshub_owner;
REVOKE CREATE ON SCHEMA graph FROM pipeshub_vetted_graph;
REVOKE pipeshub_vetted_graph FROM pipeshub_owner;
SELECT kernel.register_function('graph.code_files_by_prefix(text, text, text, int)', 'read', NULL, 'org', true);
