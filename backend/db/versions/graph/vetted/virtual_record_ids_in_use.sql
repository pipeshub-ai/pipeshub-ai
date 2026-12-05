-- generated from the manifest by python -m db.lib.vetted render: edit the manifest, not this file
GRANT pipeshub_vetted_graph TO pipeshub_owner WITH SET TRUE;
GRANT USAGE ON SCHEMA graph TO pipeshub_vetted_graph;           -- the body names objects of its own schema
GRANT CREATE ON SCHEMA graph TO pipeshub_vetted_graph;
SET LOCAL ROLE pipeshub_vetted_graph;
CREATE FUNCTION graph.virtual_record_ids_in_use(p_vrids text[], p_visibility int)
RETURNS TABLE (virtual_record_id text) LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, graph, pg_temp
SET standard_conforming_strings = on
SET plan_cache_mode = force_custom_plan
AS $fn$
DECLARE v_org text := NULLIF(current_setting('app.org_id', true), '');
BEGIN
  IF p_vrids IS NULL THEN RAISE EXCEPTION 'virtual_record_ids_in_use: p_vrids is required' USING ERRCODE = '22023'; END IF;
  IF cardinality(p_vrids) > 1000 THEN RAISE EXCEPTION 'virtual_record_ids_in_use: p_vrids takes at most 1000 items' USING ERRCODE = '22023'; END IF;
  IF EXISTS (SELECT 1 FROM unnest(p_vrids) e WHERE e IS NULL) THEN RAISE EXCEPTION 'virtual_record_ids_in_use: p_vrids has a NULL item' USING ERRCODE = '22023'; END IF;
  IF EXISTS (SELECT 1 FROM unnest(p_vrids) e WHERE e IS NOT NULL AND length(e) NOT BETWEEN 1 AND 200) THEN RAISE EXCEPTION 'virtual_record_ids_in_use: p_vrids has an item of the wrong length' USING ERRCODE = '22023'; END IF;
  IF p_visibility IS NULL THEN RAISE EXCEPTION 'virtual_record_ids_in_use: p_visibility is required' USING ERRCODE = '22023'; END IF;
  IF p_visibility NOT BETWEEN 0 AND 2 THEN RAISE EXCEPTION 'virtual_record_ids_in_use: p_visibility must be 0..2' USING ERRCODE = '22023'; END IF;
  IF v_org IS NULL THEN RETURN; END IF;       -- no org (or someone else's): no rows, the same answer
  -- A lateral read per id: as EXISTS the planner may hash an arm instead, reading the whole leaf once per call to save the probes. Each arm's LIMIT
  -- keeps it a lateral subquery and is above what the planner expects it to match (the key's only statistics are on a partial index, which it
  -- does not read, so it guesses half a percent of the org), so each probe is priced whole. A LIMIT 1 priced the probe to stop at the first of
  -- those guessed matches, where a sequential scan starts cheaper than a bitmap probe, and the planner read the whole leaf once per id.
  RETURN QUERY SELECT DISTINCT k.v FROM (SELECT DISTINCT v FROM unnest(p_vrids) v) k
    CROSS JOIN LATERAL ((SELECT 1 FROM graph.nodes n WHERE n.org_id = v_org AND n.coll = 'records' AND n.doc->>'virtualRecordId' = k.v
        AND (p_visibility = 0 OR (n.doc @> '{"isDeleted": true}') = (p_visibility = 2)) LIMIT 1000)
      UNION ALL (SELECT 1 FROM graph.nodes n WHERE n.org_id = v_org AND n.coll = 'records' AND n.doc ? 'pendingVirtualRecordId'
        AND n.doc->>'pendingVirtualRecordId' = k.v AND n.doc->>'indexingStatus' IN ('IN_PROGRESS', 'QUEUED', 'NOT_STARTED')
        AND (p_visibility = 0 OR (n.doc @> '{"isDeleted": true}') = (p_visibility = 2)) LIMIT 1000)) m
    LIMIT 1000;
END $fn$;
REVOKE ALL ON FUNCTION graph.virtual_record_ids_in_use(text[], int) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION graph.virtual_record_ids_in_use(text[], int) TO pipeshub_connectors;
GRANT EXECUTE ON FUNCTION graph.virtual_record_ids_in_use(text[], int) TO pipeshub_indexing;
GRANT EXECUTE ON FUNCTION graph.virtual_record_ids_in_use(text[], int) TO pipeshub_query;
SET LOCAL ROLE pipeshub_owner;
REVOKE CREATE ON SCHEMA graph FROM pipeshub_vetted_graph;
REVOKE pipeshub_vetted_graph FROM pipeshub_owner;
SELECT kernel.register_function('graph.virtual_record_ids_in_use(text[], int)', 'read', NULL, 'org', false);
