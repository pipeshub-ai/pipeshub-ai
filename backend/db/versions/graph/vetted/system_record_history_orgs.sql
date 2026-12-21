-- generated from the manifest by python -m db.lib.vetted render: edit the manifest, not this file
GRANT pipeshub_vetted_graph TO pipeshub_owner WITH SET TRUE;
GRANT USAGE ON SCHEMA graph TO pipeshub_vetted_graph;           -- the body names objects of its own schema
GRANT CREATE ON SCHEMA graph TO pipeshub_vetted_graph;
SET LOCAL ROLE pipeshub_vetted_graph;
CREATE FUNCTION graph.system_record_history_orgs(p_after text DEFAULT '', p_limit int DEFAULT 100)
RETURNS TABLE (org_id text) LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, graph, pg_temp
SET standard_conforming_strings = on
AS $fn$
BEGIN
  IF p_after IS NULL THEN RAISE EXCEPTION 'system_record_history_orgs: p_after is required' USING ERRCODE = '22023'; END IF;
  IF length(p_after) NOT BETWEEN 0 AND 200 THEN RAISE EXCEPTION 'system_record_history_orgs: p_after length must be 0..200' USING ERRCODE = '22023'; END IF;
  IF p_limit IS NULL THEN RAISE EXCEPTION 'system_record_history_orgs: p_limit is required' USING ERRCODE = '22023'; END IF;
  IF p_limit NOT BETWEEN 1 AND 1000 THEN RAISE EXCEPTION 'system_record_history_orgs: p_limit must be 1..1000' USING ERRCODE = '22023'; END IF;
  IF current_setting('app.org_id', true) <> '' THEN RETURN; END IF;
  RETURN QUERY WITH RECURSIVE o(org_id, n) AS (
      (SELECT h.org_id, 1 FROM graph.record_history h WHERE h.org_id > p_after ORDER BY h.org_id LIMIT 1)
      UNION ALL
      SELECT (SELECT h.org_id FROM graph.record_history h WHERE h.org_id > o.org_id ORDER BY h.org_id LIMIT 1), o.n + 1
        FROM o WHERE o.org_id IS NOT NULL AND o.n < p_limit)
    SELECT o.org_id FROM o WHERE o.org_id IS NOT NULL ORDER BY o.org_id LIMIT p_limit;
END $fn$;
REVOKE ALL ON FUNCTION graph.system_record_history_orgs(text, int) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION graph.system_record_history_orgs(text, int) TO pipeshub_connectors;
GRANT EXECUTE ON FUNCTION graph.system_record_history_orgs(text, int) TO pipeshub_indexing;
SET LOCAL ROLE pipeshub_owner;
REVOKE CREATE ON SCHEMA graph FROM pipeshub_vetted_graph;
REVOKE pipeshub_vetted_graph FROM pipeshub_owner;
SELECT kernel.register_function('graph.system_record_history_orgs(text, int)', 'read', NULL, 'global', false);
