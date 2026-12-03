-- generated from the manifest by python -m db.lib.vetted render: edit the manifest, not this file
GRANT pipeshub_vetted_identity TO pipeshub_owner WITH SET TRUE;
GRANT USAGE ON SCHEMA identity TO pipeshub_vetted_identity;           -- the body names objects of its own schema
GRANT CREATE ON SCHEMA identity TO pipeshub_vetted_identity;
SET LOCAL ROLE pipeshub_vetted_identity;
CREATE FUNCTION identity.deleted_orgs(p_after text, p_limit int)
RETURNS TABLE (org_id text, deleted_at timestamptz, deactivated boolean) LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, identity, pg_temp
SET standard_conforming_strings = on
AS $fn$
BEGIN
  IF p_after IS NULL THEN RAISE EXCEPTION 'deleted_orgs: p_after is required' USING ERRCODE = '22023'; END IF;
  IF length(p_after) NOT BETWEEN 0 AND 200 THEN RAISE EXCEPTION 'deleted_orgs: p_after length must be 0..200' USING ERRCODE = '22023'; END IF;
  IF p_limit IS NULL THEN RAISE EXCEPTION 'deleted_orgs: p_limit is required' USING ERRCODE = '22023'; END IF;
  IF p_limit NOT BETWEEN 1 AND 10000 THEN RAISE EXCEPTION 'deleted_orgs: p_limit must be 1..10000' USING ERRCODE = '22023'; END IF;
  RETURN QUERY SELECT o.org_id, o.deleted_at, COALESCE(o.erase ? 'deactivatedAt', false)
    FROM identity.orgs o WHERE o.is_deleted AND NOT COALESCE(o.erase ? 'erasedAt', false) AND o.org_id > p_after
    ORDER BY o.org_id LIMIT p_limit;
END $fn$;
REVOKE ALL ON FUNCTION identity.deleted_orgs(text, int) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION identity.deleted_orgs(text, int) TO pipeshub_node;
SET LOCAL ROLE pipeshub_owner;
REVOKE CREATE ON SCHEMA identity FROM pipeshub_vetted_identity;
REVOKE pipeshub_vetted_identity FROM pipeshub_owner;
SELECT kernel.register_function('identity.deleted_orgs(text, int)', 'read', NULL, 'global', false);
