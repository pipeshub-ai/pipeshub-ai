/** PG_TEST_BINS, PG_TEST_PGBOUNCER and PG_TEST_MIGRATE_PYTHON as in pg-store-harness.ts; skipped without them. */
import 'reflect-metadata';
import { PgActivityRepository } from '../../src/libs/repositories/activity/pg';
import { setActivityRepository } from '../../src/libs/repositories/activity';
import { PgDocumentRepository } from '../../src/libs/repositories/document/pg';
import { PgOrgRepository } from '../../src/libs/repositories/org/pg';
import { setOrgRepository } from '../../src/libs/repositories/org';
import { PgSessionFamilyRepository } from '../../src/libs/repositories/session-family/pg';
import { setSessionFamilyRepository } from '../../src/libs/repositories/session-family';
import { PgUserRepository } from '../../src/libs/repositories/user/pg';
import { setUserRepository } from '../../src/libs/repositories/user';
import { describeSessionEndingClock } from './contract/session-ending-clock.contract';
import { IdentityWorld } from './pg-identity-harness';
import { OrgLedger, PG_BINS, PgStack, haveStack, newId, startPgStack } from './pg-store-harness';

const suite = haveStack ? describe : describe.skip;

for (const bin of PG_BINS.length ? PG_BINS : ['none']) {
  suite(`PostgreSQL session clock (${bin}) behind PgBouncer`, function () {
    this.timeout(180_000);
    let stack: PgStack;
    const world = new IdentityWorld(undefined as never, new OrgLedger());
    const docs = new PgDocumentRepository();

    before(async () => {
      stack = await startPgStack(bin, 'session_clock', {});
      world.stack = stack;
      setActivityRepository(new PgActivityRepository());
      setUserRepository(new PgUserRepository());
      setOrgRepository(new PgOrgRepository());
      setSessionFamilyRepository(new PgSessionFamilyRepository());
    });
    after(async () => {
      setActivityRepository();
      setUserRepository();
      setOrgRepository();
      setSessionFamilyRepository();
      await stack?.stop();
    });

    describeSessionEndingClock('PostgreSQL', () => ({
      person: async () => {
        const orgId = await world.newOrg();
        const userId = newId();
        const email = `p-${userId}@example.com`;
        await stack.admin((c) =>
          c.query(
            `INSERT INTO identity.users (org_id, id, slug, full_name, email, role, created_at, updated_at) VALUES ($1, $2, $3, 'Person', $4, 'member', now(), now())`,
            [orgId, userId, `user-${userId}`, email],
          ),
        );
        return { orgId, userId, email };
      },
      setDisabled: async (orgId, userId, disabled) => {
        await stack.admin((c) => c.query('UPDATE identity.users SET is_disabled = $3 WHERE org_id = $1 AND id = $2', [orgId, userId, disabled]));
      },
      clock: () => docs.serverClockMs(),
    }));
  });
}
