-- generated from the manifest by python -m db.lib.vetted render: edit the manifest, not this file
GRANT pipeshub_vetted_retrieval TO pipeshub_owner WITH SET TRUE;
GRANT USAGE ON SCHEMA retrieval TO pipeshub_vetted_retrieval;           -- the body names objects of its own schema
GRANT CREATE ON SCHEMA retrieval TO pipeshub_vetted_retrieval;
SET LOCAL ROLE pipeshub_vetted_retrieval;
CREATE FUNCTION retrieval.collection_purge_due(p_grace_s int)
RETURNS TABLE (collection_id smallint, deleting_since timestamptz) LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, retrieval, pg_temp
SET standard_conforming_strings = on
AS $fn$
BEGIN
  IF p_grace_s IS NULL THEN RAISE EXCEPTION 'collection_purge_due: p_grace_s is required' USING ERRCODE = '22023'; END IF;
  IF p_grace_s NOT BETWEEN 600 AND 31536000 THEN RAISE EXCEPTION 'collection_purge_due: p_grace_s must be 600..31536000' USING ERRCODE = '22023'; END IF;
  RETURN QUERY SELECT c.collection_id, c.deleting_since FROM retrieval.collections c
    WHERE c.status = 'deleting' AND c.purged_at IS NULL AND c.deleting_since < now() - p_grace_s * interval '1 second'
    ORDER BY c.collection_id LIMIT 1000;
END $fn$;
REVOKE ALL ON FUNCTION retrieval.collection_purge_due(int) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION retrieval.collection_purge_due(int) TO pipeshub_jobs;
SET LOCAL ROLE pipeshub_owner;
REVOKE CREATE ON SCHEMA retrieval FROM pipeshub_vetted_retrieval;
REVOKE pipeshub_vetted_retrieval FROM pipeshub_owner;
SELECT kernel.register_function('retrieval.collection_purge_due(int)', 'jobs', NULL, 'global', false);
