-- generated from the manifest by python -m db.lib.vetted render: edit the manifest, not this file
GRANT pipeshub_vetted_graph TO pipeshub_owner WITH SET TRUE;
GRANT USAGE ON SCHEMA graph TO pipeshub_vetted_graph;           -- the body names objects of its own schema
GRANT CREATE ON SCHEMA graph TO pipeshub_vetted_graph;
SET LOCAL ROLE pipeshub_vetted_graph;
CREATE FUNCTION graph.records_by_external_ids(p_connector_id text, p_external_ids text[])
RETURNS TABLE (external_id text, node_id text, doc jsonb) LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, graph, pg_temp
SET standard_conforming_strings = on
AS $fn$
DECLARE v_org text := NULLIF(current_setting('app.org_id', true), '');
BEGIN
  IF p_connector_id IS NULL THEN RAISE EXCEPTION 'records_by_external_ids: p_connector_id is required' USING ERRCODE = '22023'; END IF;
  IF length(p_connector_id) NOT BETWEEN 1 AND 200 THEN RAISE EXCEPTION 'records_by_external_ids: p_connector_id length must be 1..200' USING ERRCODE = '22023'; END IF;
  IF p_external_ids IS NULL THEN RAISE EXCEPTION 'records_by_external_ids: p_external_ids is required' USING ERRCODE = '22023'; END IF;
  IF cardinality(p_external_ids) > 1000 THEN RAISE EXCEPTION 'records_by_external_ids: p_external_ids takes at most 1000 items' USING ERRCODE = '22023'; END IF;
  IF EXISTS (SELECT 1 FROM unnest(p_external_ids) e WHERE e IS NULL) THEN RAISE EXCEPTION 'records_by_external_ids: p_external_ids has a NULL item' USING ERRCODE = '22023'; END IF;
  IF EXISTS (SELECT 1 FROM unnest(p_external_ids) e WHERE e IS NOT NULL AND length(e) NOT BETWEEN 1 AND 2000) THEN RAISE EXCEPTION 'records_by_external_ids: p_external_ids has an item of the wrong length' USING ERRCODE = '22023'; END IF;
  IF v_org IS NULL THEN RETURN; END IF;       -- no org (or someone else's): no rows, the same answer
  -- a lateral probe per id, each with a LIMIT so the planner prices it whole (see virtual_record_ids_in_use) instead of hashing the org's records once
  RETURN QUERY SELECT k.x, m.id, m.doc FROM (SELECT DISTINCT x FROM unnest(p_external_ids) x) k
    CROSS JOIN LATERAL (SELECT n.id, n.doc FROM graph.nodes n WHERE n.org_id = v_org AND n.coll = 'records' AND n.doc->>'connectorId' = p_connector_id
      AND n.doc->>'externalRecordId' = k.x LIMIT 100) m
    LIMIT 100000;
END $fn$;
REVOKE ALL ON FUNCTION graph.records_by_external_ids(text, text[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION graph.records_by_external_ids(text, text[]) TO pipeshub_connectors;
GRANT EXECUTE ON FUNCTION graph.records_by_external_ids(text, text[]) TO pipeshub_indexing;
GRANT EXECUTE ON FUNCTION graph.records_by_external_ids(text, text[]) TO pipeshub_query;
SET LOCAL ROLE pipeshub_owner;
REVOKE CREATE ON SCHEMA graph FROM pipeshub_vetted_graph;
REVOKE pipeshub_vetted_graph FROM pipeshub_owner;
SELECT kernel.register_function('graph.records_by_external_ids(text, text[])', 'read', NULL, 'org', true);
