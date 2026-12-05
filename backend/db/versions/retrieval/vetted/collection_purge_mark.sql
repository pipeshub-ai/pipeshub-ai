-- generated from the manifest by python -m db.lib.vetted render: edit the manifest, not this file
GRANT pipeshub_vetted_retrieval TO pipeshub_owner WITH SET TRUE;
GRANT USAGE ON SCHEMA retrieval TO pipeshub_vetted_retrieval;           -- the body names objects of its own schema
GRANT CREATE ON SCHEMA retrieval TO pipeshub_vetted_retrieval;
SET LOCAL ROLE pipeshub_vetted_retrieval;
CREATE FUNCTION retrieval.collection_purge_mark(p_id smallint, p_grace_s int)
RETURNS TABLE (purged_id smallint) LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, retrieval, pg_temp
SET standard_conforming_strings = on
AS $fn$
BEGIN
  IF p_id IS NULL THEN RAISE EXCEPTION 'collection_purge_mark: p_id is required' USING ERRCODE = '22023'; END IF;
  IF p_id NOT BETWEEN 1 AND 32767 THEN RAISE EXCEPTION 'collection_purge_mark: p_id must be 1..32767' USING ERRCODE = '22023'; END IF;
  IF p_grace_s IS NULL THEN RAISE EXCEPTION 'collection_purge_mark: p_grace_s is required' USING ERRCODE = '22023'; END IF;
  IF p_grace_s NOT BETWEEN 600 AND 31536000 THEN RAISE EXCEPTION 'collection_purge_mark: p_grace_s must be 600..31536000' USING ERRCODE = '22023'; END IF;
  -- the LATERAL ... LIMIT 1 keeps each probe on the (org, collection, ...) index of one org: no index leads with the collection
  RETURN QUERY WITH u AS (
    UPDATE retrieval.collections c SET purged_at = now()
     WHERE c.collection_id = p_id AND c.status = 'deleting' AND c.purged_at IS NULL
       AND c.deleting_since < now() - p_grace_s * interval '1 second'
       AND NOT EXISTS (SELECT 1 FROM (SELECT DISTINCT s.org_id FROM retrieval.org_spaces s) o
             CROSS JOIN LATERAL (SELECT 1 FROM retrieval.points p WHERE p.org_id = o.org_id AND p.collection_id = p_id LIMIT 1) x)
       AND NOT EXISTS (SELECT 1 FROM (SELECT DISTINCT s.org_id FROM retrieval.org_spaces s) o
             CROSS JOIN LATERAL (SELECT 1 FROM retrieval.point_groups g WHERE g.org_id = o.org_id AND g.collection_id = p_id LIMIT 1) x)
       AND NOT EXISTS (SELECT 1 FROM (SELECT DISTINCT s.org_id FROM retrieval.org_spaces s) o
             CROSS JOIN LATERAL (SELECT 1 FROM retrieval.postings q WHERE q.org_id = o.org_id AND q.collection_id = p_id LIMIT 1) x)
     RETURNING c.collection_id)
    SELECT u.collection_id FROM u LIMIT 1;
END $fn$;
REVOKE ALL ON FUNCTION retrieval.collection_purge_mark(smallint, int) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION retrieval.collection_purge_mark(smallint, int) TO pipeshub_jobs;
SET LOCAL ROLE pipeshub_owner;
REVOKE CREATE ON SCHEMA retrieval FROM pipeshub_vetted_retrieval;
REVOKE pipeshub_vetted_retrieval FROM pipeshub_owner;
SELECT kernel.register_function('retrieval.collection_purge_mark(smallint, int)', 'jobs', NULL, 'global', false);
