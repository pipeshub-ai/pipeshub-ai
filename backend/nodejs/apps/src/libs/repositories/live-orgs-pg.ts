import { system } from '../context/orgContext';
import { withJobsUow } from '../db';

/**
 * Every organisation that is not removed, by id, read as the jobs role through the vetted `identity.gauge_live_orgs()`
 * (the jobs role reads no identity table itself). A cross-org clean-up lists them here and then works as each one.
 */
export function pgLiveOrgIds(job: string): Promise<string[]> {
  return system(job, () =>
    withJobsUow({ write: false }, async (k) => {
      const { rows } = await k.query<{ org_id: string }>(
        '/* pipeshub:identity.live_org_ids */ SELECT org_id FROM identity.gauge_live_orgs() ORDER BY org_id',
      );
      return rows.map((r) => r.org_id);
    }),
  );
}
