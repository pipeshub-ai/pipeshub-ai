-- Addresses an account of the organisation once had and gave up. A keyed hash, never the address: the rows outlive the accounts.
CREATE TABLE identity.used_addresses (
  org_id text NOT NULL,
  id identity.oid24 NOT NULL,
  address_hash text NOT NULL,
  created_at timestamptz NOT NULL,
  updated_at timestamptz NOT NULL,
  PRIMARY KEY (org_id, address_hash),
  UNIQUE (org_id, id)
);

SELECT kernel.apply_rls('identity.used_addresses', 'org');
SELECT kernel.grant_import_access('identity.used_addresses');

GRANT SELECT, INSERT, UPDATE, DELETE ON identity.used_addresses TO pipeshub_node;
GRANT SELECT, INSERT, UPDATE, DELETE ON identity.used_addresses TO pipeshub_import;

-- hashUsedAddress of the Node API, so that both write the same row: HMAC-SHA256 keyed by the organisation's id. By hand, because
-- pgcrypto is not among the extensions this schema may ask for.
CREATE FUNCTION identity.used_address_hash(org text, address text) RETURNS text
LANGUAGE plpgsql IMMUTABLE STRICT SET search_path = pg_catalog, pg_temp AS $fn$
DECLARE k bytea := convert_to(org, 'UTF8'); i bytea; o bytea;
BEGIN
  IF length(k) > 64 THEN k := sha256(k); END IF;
  k := k || decode(repeat('00', 64 - length(k)), 'hex');
  i := k; o := k;
  FOR n IN 0..63 LOOP
    i := set_byte(i, n, get_byte(k, n) # 54);
    o := set_byte(o, n, get_byte(k, n) # 92);
  END LOOP;
  RETURN encode(sha256(o || sha256(i || convert_to(lower(btrim(address, E' \t\n\r\f\x0b\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff')), 'UTF8'))), 'hex');
END $fn$;
REVOKE ALL ON FUNCTION identity.used_address_hash(text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION identity.used_address_hash(text, text) TO pipeshub_node;

-- NULL: not known, so a return asks the graph. false is right for every organisation that is there: no release before this one has custom
-- sources, and the way down refuses where the mark is true or not known. A new row is false too, whichever release writes it: a source
-- made later is noted before its first grant. Not so for a copy from a document store: an older copy tool does not name the column, and
-- the organisation may have had a source there. After a restore from a backup the Node API takes the marks back before it answers
-- anything (restored-marks.service.ts).
ALTER TABLE identity.orgs ADD COLUMN IF NOT EXISTS had_custom_source boolean DEFAULT false;
ALTER TABLE identity.orgs ALTER COLUMN had_custom_source SET DEFAULT NULLIF(current_user = 'pipeshub_import', true);

-- The look-up is for a database restored or copied in without its marks. It cannot find everything: a deleted push client goes after its
-- days of grace, and the ledger is here only when the graph is. Every organisation's rows: row security is lifted for this block alone,
-- as kg_0023 does. Under it the update would touch nothing and report no error, so the block refuses to run then.
ALTER TABLE identity.orgs NO FORCE ROW LEVEL SECURITY;
ALTER TABLE oauth.apps NO FORCE ROW LEVEL SECURITY;
DO $$
DECLARE had text[]; pushed text[];
BEGIN
  IF row_security_active('identity.orgs') OR row_security_active('oauth.apps') THEN
    RAISE EXCEPTION 'identity_0014: row security hides rows from this migration';
  END IF;
  SELECT coalesce(array_agg(DISTINCT org_id), '{}') INTO had FROM oauth.apps WHERE 'connector:ingest' = ANY(allowed_scopes);
  IF to_regclass('ingest.ingest_ledger') IS NOT NULL THEN
    ALTER TABLE ingest.ingest_ledger NO FORCE ROW LEVEL SECURITY;
    SELECT coalesce(array_agg(DISTINCT org_id), '{}') INTO pushed FROM ingest.ingest_ledger;
    ALTER TABLE ingest.ingest_ledger FORCE ROW LEVEL SECURITY;
    had := had || pushed;
  END IF;
  UPDATE identity.orgs SET had_custom_source = true WHERE org_id = ANY(had);
END $$;
ALTER TABLE identity.orgs FORCE ROW LEVEL SECURITY;
ALTER TABLE oauth.apps FORCE ROW LEVEL SECURITY;

-- The accounts last, and none of their rows is read or written: every sign-in waits for this lock. A person removed before this has no hold
-- and no life. The first return gives both, and the address is remembered when the account gives it up or is erased (below).
-- push_hold: NULL, 'unchecked', 'directory:<source>:<id>', 'directory-moved:<source>:<id>' or 'full'. push_life is new each time a
-- removal or suspension makes the hold full; push_closed_life is the life the graph was last closed for.
ALTER TABLE identity.users ADD COLUMN IF NOT EXISTS push_hold text, ADD COLUMN IF NOT EXISTS push_life text, ADD COLUMN IF NOT EXISTS push_closed_life text;
-- A step of its own, so the accounts that are there keep NULL: nobody had their address before them. An older release names no hold for
-- an account it makes; 'unchecked' has the address looked up the first time a source names it (a service account is never asked about).
ALTER TABLE identity.users ALTER COLUMN push_hold SET DEFAULT 'unchecked';
-- whatever writes the row: nobody is switched on before the graph was closed for the life they left (identity_0015 validates it)
ALTER TABLE identity.users ADD CONSTRAINT users_return_needs_closing CHECK (is_deleted OR is_disabled OR push_closed_life IS NOT DISTINCT FROM push_life) NOT VALID;

-- What this release's own statements do to a hold, for a write that knows nothing of holds: that of an older release, or one that
-- switches many accounts at once. It never lowers a hold.
--   Leaves (removed or switched off): full, a new life, the address remembered.
--   Moves to another address: the one given up is remembered, the new one is to be looked up.
--   Comes back: on hold with a life to close, as prepareReturn leaves it; an account that is to be looked up stays so. In an organisation that never had a custom source there is
--   nothing to close, so the life counts as closed. The organisation's row is locked against a source noted at the same moment
--   (org_note_custom_source): that write waits for this one, or this one reads what it wrote. true, NULL or no row: the life stays
--   open and the check above refuses.
CREATE FUNCTION identity.hold_unaware_write() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, identity, pg_temp AS $fn$
DECLARE
  leaves boolean := (NEW.is_deleted AND NOT OLD.is_deleted) OR (NEW.is_disabled AND NOT OLD.is_disabled);
  returns boolean := (OLD.is_deleted OR OLD.is_disabled) AND NOT NEW.is_deleted AND NOT NEW.is_disabled;
  moves boolean := NEW.email IS DISTINCT FROM OLD.email;
  had boolean;
BEGIN
  -- 'unchecked' is not proof that the account was never on: the copy of an older release writes it over what a removal left
  IF leaves OR (returns AND (NEW.push_hold IS NULL OR NEW.push_hold NOT IN ('full', 'unchecked'))) THEN
    NEW.push_hold := 'full';
    NEW.push_life := gen_random_uuid()::text;
  ELSIF returns AND NEW.push_life IS NULL THEN
    NEW.push_life := gen_random_uuid()::text;
  ELSIF moves AND NEW.push_hold IS NULL THEN
    NEW.push_hold := 'unchecked';
  ELSIF moves AND NEW.push_hold LIKE 'directory:%' THEN
    NEW.push_hold := 'directory-moved:' || substr(NEW.push_hold, 11);
  END IF;
  IF returns AND NEW.push_closed_life IS DISTINCT FROM NEW.push_life THEN
    SELECT o.had_custom_source INTO had FROM identity.orgs o WHERE o.org_id = NEW.org_id FOR SHARE;
    IF had IS FALSE THEN NEW.push_closed_life := NEW.push_life; END IF;
  END IF;
  IF leaves OR moves THEN
    INSERT INTO identity.used_addresses (org_id, id, address_hash, created_at, updated_at)
      VALUES (OLD.org_id, left(replace(gen_random_uuid()::text, '-', ''), 24), identity.used_address_hash(OLD.org_id, OLD.email),
        date_trunc('milliseconds', now()), date_trunc('milliseconds', now()))
      ON CONFLICT (org_id, address_hash) DO NOTHING;
  END IF;
  RETURN NEW;
END $fn$;
REVOKE ALL ON FUNCTION identity.hold_unaware_write() FROM PUBLIC;
SELECT kernel.exempt_trigger('identity.hold_unaware_write()', 'remembers the address an account gives up, as the role that changed the account and under its row policy, and reads the mark of the account''s own organisation', 'security-review');
-- A write that sets any of the three columns has to do all of it itself. The copy from a document store brings the holds it found.
CREATE TRIGGER hold_unaware_write BEFORE UPDATE ON identity.users FOR EACH ROW
  WHEN (NEW.kind <> 'service' AND current_user <> 'pipeshub_import'
    AND (NEW.is_deleted, NEW.is_disabled, NEW.email) IS DISTINCT FROM (OLD.is_deleted, OLD.is_disabled, OLD.email)
    AND (NEW.push_hold, NEW.push_life, NEW.push_closed_life) IS NOT DISTINCT FROM (OLD.push_hold, OLD.push_life, OLD.push_closed_life))
  EXECUTE FUNCTION identity.hold_unaware_write();

-- An account removed before this release has no life, and the release that erases it may be an older one, which remembers nothing.
CREATE FUNCTION identity.erased_before_noted() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, identity, pg_temp AS $fn$
BEGIN
  INSERT INTO identity.used_addresses (org_id, id, address_hash, created_at, updated_at)
    VALUES (OLD.org_id, left(replace(gen_random_uuid()::text, '-', ''), 24), identity.used_address_hash(OLD.org_id, OLD.email),
      date_trunc('milliseconds', now()), date_trunc('milliseconds', now()))
    ON CONFLICT (org_id, address_hash) DO NOTHING;
  RETURN OLD;
END $fn$;
REVOKE ALL ON FUNCTION identity.erased_before_noted() FROM PUBLIC;
SELECT kernel.exempt_trigger('identity.erased_before_noted()', 'remembers the address of an erased account, as the role that erased it and under its row policy', 'security-review');
-- The Node API's role alone: whoever erases a whole organisation leaves nothing of it.
CREATE TRIGGER erased_before_noted BEFORE DELETE ON identity.users FOR EACH ROW
  WHEN (OLD.is_deleted AND OLD.push_life IS NULL AND OLD.kind <> 'service' AND current_user = 'pipeshub_node')
  EXECUTE FUNCTION identity.erased_before_noted();
