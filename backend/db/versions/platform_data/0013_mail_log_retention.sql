-- the Node janitor's mail log task deletes entries past the retention window in every organisation: the jobs role gets SELECT and
-- DELETE under its own row policy, as it has on platform.notifications. The node role keeps SELECT and INSERT only.
GRANT SELECT, DELETE ON platform.mail_log TO pipeshub_jobs;

DO $$ DECLARE r kernel.rls_registry; BEGIN
  FOR r IN SELECT * FROM kernel.rls_registry WHERE rel = 'platform.mail_log'::regclass
  LOOP PERFORM kernel.apply_rls(r.rel, r.class, true, r.vetted_read, '5s', r.vetted_write); END LOOP;
END $$;
