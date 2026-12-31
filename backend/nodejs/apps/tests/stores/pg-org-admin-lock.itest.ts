/**
 * The organization admin lock on PostgreSQL (row-level security behind PgBouncer).
 *
 *   PG_TEST_BINS=… PG_TEST_PGBOUNCER=… PG_TEST_MIGRATE_PYTHON=… npm run test:pg-stores
 */
import 'reflect-metadata';
import { expect } from 'chai';
import { setUserRepository } from '../../src/libs/repositories/user';
import { underOrgAdminLock } from '../../src/modules/user_management/services/org-admin-lock';
import { orgAdminLockContract } from '../modules/user_management/services/org-admin-lock.contract';
import {
  PG_BINS,
  PgStack,
  haveStack,
  inOrg,
  newId,
  startPgStack,
} from './pg-store-harness';

const suite = haveStack ? describe : describe.skip;

for (const bin of PG_BINS.length ? PG_BINS : ['none']) {
  suite(`organization admin lock on PostgreSQL (${bin})`, function () {
    this.timeout(120_000);
    let stack: PgStack;
    const store = process.env.DOC_STORE;
    before(async () => {
      process.env.DOC_STORE = 'postgres';
      stack = await startPgStack(bin, 'org_admin_lock', { pool: 16 });
      setUserRepository();
    });
    after(async () => {
      if (store === undefined) delete process.env.DOC_STORE;
      else process.env.DOC_STORE = store;
      setUserRepository();
      await stack?.stop();
    });
    const organization = async (): Promise<string> => {
      const org = newId();
      await stack.admin((c) =>
        c.query(
          `INSERT INTO identity.orgs (org_id, domain, contact_email, account_type, registered_name, created_at, updated_at)
           VALUES ($1, $1 || '.example', 'a@lock.example', 'business', 'Lock', now(), now())`,
          [org],
        ),
      );
      return org;
    };

    it('says the lock is lost once the store has ended the connection that holds it', async () => {
      const org = await organization();
      await inOrg(org, () =>
        underOrgAdminLock([org], true, async (held) => {
          // Several at once, as a renewal beside the question before a write.
          expect(
            await Promise.all([1, 2, 3].map(() => held.confirm())),
          ).to.deep.equal([true, true, true]);
          const ended = await stack.admin((c) =>
            c.query(
              "SELECT pg_terminate_backend(pid, 5000) FROM (SELECT DISTINCT pid FROM pg_locks WHERE locktype = 'advisory' AND granted) p",
            ),
          );
          expect(ended.rowCount).to.be.above(0);
          expect(await held.confirm()).to.equal(false);
        }),
      );
    });

    orgAdminLockContract({
      organization,
      inOrg: (orgId, fn) => inOrg(orgId, fn),
      rsAvailable: false,
    });
  });
}
