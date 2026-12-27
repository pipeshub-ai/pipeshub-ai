-- the TTL sweeper removes used reset links an hour past their expiry: an expired link is refused by its signature, so the row guards
-- nothing any more. Org, link hash, user id and expiry only; the jobs role still reads no other identity table.
GRANT SELECT, DELETE ON identity.used_reset_links TO pipeshub_jobs;

DO $$ DECLARE r kernel.rls_registry; BEGIN
  FOR r IN SELECT * FROM kernel.rls_registry WHERE rel = 'identity.used_reset_links'::regclass
  LOOP PERFORM kernel.apply_rls(r.rel, r.class, true, r.vetted_read, '5s', r.vetted_write); END LOOP;
END $$;
