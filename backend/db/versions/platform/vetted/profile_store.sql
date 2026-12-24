-- generated from the manifest by python -m db.lib.vetted render: edit the manifest, not this file
GRANT pipeshub_vetted_platform TO pipeshub_owner WITH SET TRUE;
GRANT USAGE ON SCHEMA platform TO pipeshub_vetted_platform;           -- the body names objects of its own schema
GRANT CREATE ON SCHEMA platform TO pipeshub_vetted_platform;
SET LOCAL ROLE pipeshub_vetted_platform;
CREATE FUNCTION platform.profile_store(p_kind text)
RETURNS text LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, platform, pg_temp
SET standard_conforming_strings = on
AS $fn$
BEGIN
  IF p_kind IS NULL THEN RAISE EXCEPTION 'profile_store: p_kind is required' USING ERRCODE = '22023'; END IF;
  IF p_kind NOT IN ('graph') THEN RAISE EXCEPTION 'profile_store: p_kind is not one of the allowed values' USING ERRCODE = '22023'; END IF;
  RETURN (SELECT d.profile -> 'stores' ->> p_kind FROM platform.deployment_profile d);
END $fn$;
REVOKE ALL ON FUNCTION platform.profile_store(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION platform.profile_store(text) TO pipeshub_app;
SET LOCAL ROLE pipeshub_owner;
REVOKE CREATE ON SCHEMA platform FROM pipeshub_vetted_platform;
REVOKE pipeshub_vetted_platform FROM pipeshub_owner;
SELECT kernel.register_function('platform.profile_store(text)', 'read', NULL, 'global', false);
