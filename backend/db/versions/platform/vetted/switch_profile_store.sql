-- generated from the manifest by python -m db.lib.vetted render: edit the manifest, not this file
GRANT pipeshub_vetted_platform TO pipeshub_owner WITH SET TRUE;
GRANT USAGE ON SCHEMA platform TO pipeshub_vetted_platform;           -- the body names objects of its own schema
GRANT CREATE ON SCHEMA platform TO pipeshub_vetted_platform;
SET LOCAL ROLE pipeshub_vetted_platform;
CREATE FUNCTION platform.switch_profile_store(p_epoch int, p_kind text, p_backend text)
RETURNS int LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, platform, pg_temp
SET standard_conforming_strings = on
AS $fn$
BEGIN
  IF p_epoch IS NULL THEN RAISE EXCEPTION 'switch_profile_store: p_epoch is required' USING ERRCODE = '22023'; END IF;
  IF p_epoch NOT BETWEEN 1 AND 2147483646 THEN RAISE EXCEPTION 'switch_profile_store: p_epoch must be 1..2147483646' USING ERRCODE = '22023'; END IF;
  IF p_kind IS NULL THEN RAISE EXCEPTION 'switch_profile_store: p_kind is required' USING ERRCODE = '22023'; END IF;
  IF p_kind NOT IN ('graph') THEN RAISE EXCEPTION 'switch_profile_store: p_kind is not one of the allowed values' USING ERRCODE = '22023'; END IF;
  IF p_backend IS NULL THEN RAISE EXCEPTION 'switch_profile_store: p_backend is required' USING ERRCODE = '22023'; END IF;
  IF p_backend NOT IN ('arangodb', 'neo4j', 'postgres') THEN RAISE EXCEPTION 'switch_profile_store: p_backend is not one of the allowed values' USING ERRCODE = '22023'; END IF;
  IF EXISTS (SELECT 1 FROM platform.deployment_profile d WHERE d.epoch = p_epoch + 1 AND d.profile -> 'stores' ->> p_kind = p_backend) THEN
    RETURN p_epoch + 1;
  END IF;
  IF current_setting('lock_timeout') = '0' THEN
    RAISE EXCEPTION 'set lock_timeout before switching: every write unit is refused while the switch waits' USING ERRCODE = '22023';
  END IF;
  PERFORM pg_advisory_xact_lock(7341, 1);
  IF EXISTS (SELECT 1 FROM platform.deployment_profile d WHERE d.epoch = p_epoch + 1 AND d.profile -> 'stores' ->> p_kind = p_backend) THEN
    RETURN p_epoch + 1;
  END IF;
  UPDATE platform.deployment_profile SET epoch = epoch + 1, profile = profile || jsonb_build_object('stores',
      CASE WHEN jsonb_typeof(profile -> 'stores') = 'object' THEN profile -> 'stores' ELSE '{}'::jsonb END || jsonb_build_object(p_kind, p_backend))
    WHERE epoch = p_epoch;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'the deployment profile epoch has moved' USING ERRCODE = '55000';
  END IF;
  RETURN p_epoch + 1;
END $fn$;
REVOKE ALL ON FUNCTION platform.switch_profile_store(int, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION platform.switch_profile_store(int, text, text) TO pipeshub_owner;
SET LOCAL ROLE pipeshub_owner;
REVOKE CREATE ON SCHEMA platform FROM pipeshub_vetted_platform;
REVOKE pipeshub_vetted_platform FROM pipeshub_owner;
SELECT kernel.register_function('platform.switch_profile_store(int, text, text)', 'jobs', NULL, 'global', false);
