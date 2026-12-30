/**
 * The conversation change lane on PostgreSQL (behind PgBouncer): see contract/conversation-change-lane.ts. Rows are
 * woken after their unit commits (`afterCommit`), so nothing waits for the poll.
 *
 *   PG_TEST_BINS=… PG_TEST_PGBOUNCER=… PG_TEST_MIGRATE_PYTHON=… npm run test:pg-stores
 */
import 'reflect-metadata';
import { PgConversationRepository } from '../../src/libs/repositories/conversation/pg';
import { PgOutboxRepository } from '../../src/libs/repositories/outbox/pg';
import { setOutboxRepository } from '../../src/libs/repositories/outbox';
import { describeConversationChangeLane } from './contract/conversation-change-lane';
import { CONVERSATION_ORG_ARGS, OrgLedger, PG_BINS, PgStack, haveStack, inOrg, newId, scoped, startPgStack } from './pg-store-harness';

const suite = haveStack ? describe : describe.skip;

for (const bin of PG_BINS.length ? PG_BINS : ['none']) {
  suite(`The conversation change dispatch lane on PostgreSQL (${bin})`, function () {
    this.timeout(10 * 60_000);
    let stack: PgStack;
    const outbox = new PgOutboxRepository();

    before(async () => {
      stack = await startPgStack(bin, 'change_lane', { jobs: true, pool: 8, clientPool: 20 });
      setOutboxRepository(outbox);
    });
    after(async () => {
      setOutboxRepository();
      await stack?.stop();
    });

    describeConversationChangeLane({
      repo: scoped(new PgConversationRepository(), new OrgLedger(), CONVERSATION_ORG_ARGS),
      newId,
      clear: () => stack.admin(async (c) => {
        await c.query('DELETE FROM platform.outbox');
      }),
      append: (orgId, event) => inOrg(orgId, () => outbox.append(event)),
      lagsOf: (topic, since) =>
        stack.admin(async (c) =>
          (
            await c.query<{ lag: string | null }>(
              'SELECT EXTRACT(EPOCH FROM (published_at - created_at)) * 1000 AS lag FROM platform.outbox WHERE topic = $1 AND created_at >= $2',
              [topic, since],
            )
          ).rows.map((r) => (r.lag === null ? Infinity : Number(r.lag))),
        ),
      undelivered: (topic) =>
        stack.admin(async (c) =>
          Number((await c.query<{ n: string }>("SELECT count(*) AS n FROM platform.outbox WHERE topic = $1 AND status <> 'published'", [topic])).rows[0]!.n),
        ),
    });
  });
}
