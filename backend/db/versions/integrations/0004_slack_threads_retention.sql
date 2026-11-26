-- A thread's link to its conversation lapses after a quiet period (the sweeper removes it as the jobs role, across
-- organisations), and goes with the conversation when that is purged.
SELECT kernel.apply_rls('integrations.slack_threads', 'org', p_jobs => true);
GRANT USAGE ON SCHEMA integrations TO pipeshub_jobs;
GRANT SELECT, DELETE ON integrations.slack_threads TO pipeshub_jobs;

-- Its indexes are built in the .py (ensure_index): the table exists before this revision.
