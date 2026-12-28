-- generated from the manifest by python -m db.lib.vetted render: edit the manifest, not this file
GRANT pipeshub_vetted_graph TO pipeshub_owner WITH SET TRUE;
GRANT USAGE ON SCHEMA graph TO pipeshub_vetted_graph;           -- the body names objects of its own schema
GRANT CREATE ON SCHEMA graph TO pipeshub_vetted_graph;
SET LOCAL ROLE pipeshub_vetted_graph;
CREATE FUNCTION graph.edges_max_generation(p_colls text[], p_kind int, p_group text, p_keys text[], p_vals jsonb[])
RETURNS TABLE (generation text) LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, graph, pg_temp
SET standard_conforming_strings = on
SET plan_cache_mode = force_custom_plan
AS $fn$
DECLARE v_org text := NULLIF(current_setting('app.org_id', true), '');
BEGIN
  IF p_colls IS NULL THEN RAISE EXCEPTION 'edges_max_generation: p_colls is required' USING ERRCODE = '22023'; END IF;
  IF cardinality(p_colls) > 8 THEN RAISE EXCEPTION 'edges_max_generation: p_colls takes at most 8 items' USING ERRCODE = '22023'; END IF;
  IF EXISTS (SELECT 1 FROM unnest(p_colls) e WHERE e IS NULL) THEN RAISE EXCEPTION 'edges_max_generation: p_colls has a NULL item' USING ERRCODE = '22023'; END IF;
  IF EXISTS (SELECT 1 FROM unnest(p_colls) e WHERE e IS NOT NULL AND length(e) NOT BETWEEN 1 AND 100) THEN RAISE EXCEPTION 'edges_max_generation: p_colls has an item of the wrong length' USING ERRCODE = '22023'; END IF;
  IF p_kind IS NULL THEN RAISE EXCEPTION 'edges_max_generation: p_kind is required' USING ERRCODE = '22023'; END IF;
  IF p_kind NOT BETWEEN 0 AND 2 THEN RAISE EXCEPTION 'edges_max_generation: p_kind must be 0..2' USING ERRCODE = '22023'; END IF;
  IF p_group IS NULL THEN RAISE EXCEPTION 'edges_max_generation: p_group is required' USING ERRCODE = '22023'; END IF;
  IF length(p_group) NOT BETWEEN 1 AND 200 THEN RAISE EXCEPTION 'edges_max_generation: p_group length must be 1..200' USING ERRCODE = '22023'; END IF;
  IF p_keys IS NULL THEN RAISE EXCEPTION 'edges_max_generation: p_keys is required' USING ERRCODE = '22023'; END IF;
  IF cardinality(p_keys) > 32 THEN RAISE EXCEPTION 'edges_max_generation: p_keys takes at most 32 items' USING ERRCODE = '22023'; END IF;
  IF EXISTS (SELECT 1 FROM unnest(p_keys) e WHERE e IS NULL) THEN RAISE EXCEPTION 'edges_max_generation: p_keys has a NULL item' USING ERRCODE = '22023'; END IF;
  IF EXISTS (SELECT 1 FROM unnest(p_keys) e WHERE e IS NOT NULL AND length(e) NOT BETWEEN 1 AND 200) THEN RAISE EXCEPTION 'edges_max_generation: p_keys has an item of the wrong length' USING ERRCODE = '22023'; END IF;
  IF p_vals IS NULL THEN RAISE EXCEPTION 'edges_max_generation: p_vals is required' USING ERRCODE = '22023'; END IF;
  IF cardinality(p_vals) > 32 THEN RAISE EXCEPTION 'edges_max_generation: p_vals takes at most 32 items' USING ERRCODE = '22023'; END IF;
  IF EXISTS (SELECT 1 FROM unnest(p_vals) e WHERE e IS NULL) THEN RAISE EXCEPTION 'edges_max_generation: p_vals has a NULL item' USING ERRCODE = '22023'; END IF;
  IF cardinality(p_vals) <> cardinality(p_keys) THEN RAISE EXCEPTION 'edges_max_generation: p_vals must have as many items as p_keys' USING ERRCODE = '22023'; END IF;
  IF v_org IS NULL THEN RETURN; END IF;       -- no org (or someone else's): no rows, the same answer
  -- the highest as text (the longest digit string, then the greatest: no cast in a vetted body), right for any canonical integer of up to
  -- 30 digits; the build writes its counter as a plain integer, so anything else is not a generation. The caller reads it as an integer.
  RETURN QUERY SELECT e.doc->>'buildGeneration' FROM graph.edges e
    WHERE e.org_id = v_org AND e.coll = ANY(p_colls) AND e.doc->>'recordGroupId' = p_group AND e.doc->>'buildGeneration' ~ '^(0|[1-9][0-9]{0,29})$'
      AND (p_kind = 0 OR (p_kind = 1 AND e.ekey = '') OR (p_kind = 2 AND (e.coll = 'recordLinks' OR e.ekey <> '')))
      AND NOT EXISTS (SELECT 1 FROM unnest(p_keys, p_vals) f(k, v) WHERE e.doc->f.k IS DISTINCT FROM f.v)
    ORDER BY length(e.doc->>'buildGeneration') DESC, e.doc->>'buildGeneration' DESC LIMIT 1;
END $fn$;
REVOKE ALL ON FUNCTION graph.edges_max_generation(text[], int, text, text[], jsonb[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION graph.edges_max_generation(text[], int, text, text[], jsonb[]) TO pipeshub_connectors;
GRANT EXECUTE ON FUNCTION graph.edges_max_generation(text[], int, text, text[], jsonb[]) TO pipeshub_indexing;
SET LOCAL ROLE pipeshub_owner;
REVOKE CREATE ON SCHEMA graph FROM pipeshub_vetted_graph;
REVOKE pipeshub_vetted_graph FROM pipeshub_owner;
SELECT kernel.register_function('graph.edges_max_generation(text[], int, text, text[], jsonb[])', 'read', NULL, 'org', false);
