-- generated from the manifest by python -m db.lib.vetted render: edit the manifest, not this file
GRANT pipeshub_vetted_identity TO pipeshub_owner WITH SET TRUE;
GRANT USAGE ON SCHEMA identity TO pipeshub_vetted_identity;           -- the body names objects of its own schema
GRANT CREATE ON SCHEMA identity TO pipeshub_vetted_identity;
SET LOCAL ROLE pipeshub_vetted_identity;
CREATE FUNCTION identity.next_org(p_after text, p_include_deleted boolean)
RETURNS text LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, identity, pg_temp
SET standard_conforming_strings = on
AS $fn$
BEGIN
  IF p_after IS NULL THEN RAISE EXCEPTION 'next_org: p_after is required' USING ERRCODE = '22023'; END IF;
  IF length(p_after) NOT BETWEEN 0 AND 200 THEN RAISE EXCEPTION 'next_org: p_after length must be 0..200' USING ERRCODE = '22023'; END IF;
  IF p_include_deleted IS NULL THEN RAISE EXCEPTION 'next_org: p_include_deleted is required' USING ERRCODE = '22023'; END IF;
  RETURN (SELECT o.org_id FROM identity.orgs o WHERE o.org_id > p_after AND (p_include_deleted OR NOT o.is_deleted) ORDER BY o.org_id LIMIT 1);
END $fn$;
REVOKE ALL ON FUNCTION identity.next_org(text, boolean) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION identity.next_org(text, boolean) TO pipeshub_node;
SET LOCAL ROLE pipeshub_owner;
REVOKE CREATE ON SCHEMA identity FROM pipeshub_vetted_identity;
REVOKE pipeshub_vetted_identity FROM pipeshub_owner;
SELECT kernel.register_function('identity.next_org(text, boolean)', 'read', NULL, 'global', false);
