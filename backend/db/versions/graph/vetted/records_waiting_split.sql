-- generated from the manifest by python -m db.lib.vetted render: edit the manifest, not this file
GRANT pipeshub_vetted_graph TO pipeshub_owner WITH SET TRUE;
GRANT USAGE ON SCHEMA graph TO pipeshub_vetted_graph;           -- the body names objects of its own schema
GRANT CREATE ON SCHEMA graph TO pipeshub_vetted_graph;
SET LOCAL ROLE pipeshub_vetted_graph;
CREATE FUNCTION graph.records_waiting_split(p_kind text, p_connector_id text, p_status text, p_bound numeric DEFAULT 0, p_after_clock numeric DEFAULT 0, p_after text DEFAULT '', p_limit int DEFAULT 1000)
RETURNS TABLE (node_id text, doc jsonb) LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, graph, pg_temp
SET standard_conforming_strings = on
SET plan_cache_mode = force_custom_plan
AS $fn$
DECLARE v_org text := NULLIF(current_setting('app.org_id', true), '');
BEGIN
  IF p_kind IS NULL THEN RAISE EXCEPTION 'records_waiting_split: p_kind is required' USING ERRCODE = '22023'; END IF;
  IF length(p_kind) NOT BETWEEN 1 AND 20 THEN RAISE EXCEPTION 'records_waiting_split: p_kind length must be 1..20' USING ERRCODE = '22023'; END IF;
  IF p_connector_id IS NULL THEN RAISE EXCEPTION 'records_waiting_split: p_connector_id is required' USING ERRCODE = '22023'; END IF;
  IF length(p_connector_id) NOT BETWEEN 0 AND 200 THEN RAISE EXCEPTION 'records_waiting_split: p_connector_id length must be 0..200' USING ERRCODE = '22023'; END IF;
  IF p_status IS NULL THEN RAISE EXCEPTION 'records_waiting_split: p_status is required' USING ERRCODE = '22023'; END IF;
  IF length(p_status) NOT BETWEEN 1 AND 20 THEN RAISE EXCEPTION 'records_waiting_split: p_status length must be 1..20' USING ERRCODE = '22023'; END IF;
  IF p_bound IS NULL THEN RAISE EXCEPTION 'records_waiting_split: p_bound is required' USING ERRCODE = '22023'; END IF;
  IF p_bound NOT BETWEEN 0 AND 9999999999999999 THEN RAISE EXCEPTION 'records_waiting_split: p_bound must be 0..9999999999999999' USING ERRCODE = '22023'; END IF;
  IF p_after_clock IS NULL THEN RAISE EXCEPTION 'records_waiting_split: p_after_clock is required' USING ERRCODE = '22023'; END IF;
  IF p_after_clock NOT BETWEEN 0 AND 9999999999999999 THEN RAISE EXCEPTION 'records_waiting_split: p_after_clock must be 0..9999999999999999' USING ERRCODE = '22023'; END IF;
  IF p_after IS NULL THEN RAISE EXCEPTION 'records_waiting_split: p_after is required' USING ERRCODE = '22023'; END IF;
  IF length(p_after) NOT BETWEEN 0 AND 200 THEN RAISE EXCEPTION 'records_waiting_split: p_after length must be 0..200' USING ERRCODE = '22023'; END IF;
  IF p_limit IS NULL THEN RAISE EXCEPTION 'records_waiting_split: p_limit is required' USING ERRCODE = '22023'; END IF;
  IF p_limit NOT BETWEEN 1 AND 1000 THEN RAISE EXCEPTION 'records_waiting_split: p_limit must be 1..1000' USING ERRCODE = '22023'; END IF;
  IF v_org IS NULL THEN RETURN; END IF;       -- no org (or someone else's): no rows, the same answer
  IF p_status NOT IN ('QUEUED', 'NOT_STARTED') THEN RAISE EXCEPTION 'records_waiting_split: p_status must be QUEUED or NOT_STARTED' USING ERRCODE = '22023'; END IF;
  IF p_kind = 'due' THEN
    RETURN QUERY SELECT n.id, n.doc FROM graph.nodes n
      WHERE n.org_id = v_org AND n.coll = 'records' AND n.doc->>'indexingStatus' = p_status AND n.doc->>'connectorId' = p_connector_id
        AND jsonb_typeof(n.doc->'queuedAtTimestamp') = 'number' AND n.doc->'queuedAtTimestamp' <= to_jsonb(p_bound)
        AND n.doc->'queuedAtTimestamp' >= to_jsonb(p_after_clock)       -- a lower bound at the cursor's clock: the index starts there, so a page costs a page at any depth
        AND (n.doc->'queuedAtTimestamp' > to_jsonb(p_after_clock) OR (n.doc->'queuedAtTimestamp' = to_jsonb(p_after_clock) AND n.id COLLATE ucs_basic > p_after COLLATE ucs_basic))
      ORDER BY n.doc->>'indexingStatus', n.doc->>'connectorId', n.doc->'queuedAtTimestamp', n.id COLLATE ucs_basic LIMIT p_limit;
  ELSIF p_kind = 'deferral' THEN
    RETURN QUERY SELECT n.id, n.doc FROM graph.nodes n
      WHERE n.org_id = v_org AND n.coll = 'records' AND n.doc->>'indexingStatus' = p_status AND n.doc->>'deferralPending' = 'true'
        AND jsonb_typeof(n.doc->'retryNotBefore') = 'number' AND n.doc->'retryNotBefore' <= to_jsonb(p_bound)
        AND n.doc->'retryNotBefore' >= to_jsonb(p_after_clock)
        AND (n.doc->'retryNotBefore' > to_jsonb(p_after_clock) OR (n.doc->'retryNotBefore' = to_jsonb(p_after_clock) AND n.id COLLATE ucs_basic > p_after COLLATE ucs_basic))
      ORDER BY n.doc->>'indexingStatus', n.doc->'retryNotBefore', n.id COLLATE ucs_basic LIMIT p_limit;
  ELSIF p_kind = 'upload' THEN
    RETURN QUERY SELECT n.id, n.doc FROM graph.nodes n
      WHERE n.org_id = v_org AND n.coll = 'records' AND n.doc->>'indexingStatus' = p_status AND n.doc->>'connectorId' = p_connector_id AND n.doc->>'strandRepublish' = 'true'
        AND (p_after = '' OR n.id COLLATE ucs_basic > p_after COLLATE ucs_basic)
      ORDER BY n.doc->>'connectorId', n.doc->>'indexingStatus', n.id COLLATE ucs_basic LIMIT p_limit;
  ELSE
    RAISE EXCEPTION 'records_waiting_split: p_kind must be due, deferral or upload' USING ERRCODE = '22023';
  END IF;
END $fn$;
REVOKE ALL ON FUNCTION graph.records_waiting_split(text, text, text, numeric, numeric, text, int) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION graph.records_waiting_split(text, text, text, numeric, numeric, text, int) TO pipeshub_connectors;
GRANT EXECUTE ON FUNCTION graph.records_waiting_split(text, text, text, numeric, numeric, text, int) TO pipeshub_indexing;
SET LOCAL ROLE pipeshub_owner;
REVOKE CREATE ON SCHEMA graph FROM pipeshub_vetted_graph;
REVOKE pipeshub_vetted_graph FROM pipeshub_owner;
SELECT kernel.register_function('graph.records_waiting_split(text, text, text, numeric, numeric, text, int)', 'read', NULL, 'org', true);
