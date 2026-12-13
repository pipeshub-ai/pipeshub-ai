/**
 * ADR-UI-01 D2 on PostgreSQL: the seen marks on `conversation.chat_sessions.harness_seen` (conversation_0004), through
 * the conversation repository, as the org each call names (Alembic head, row-level security, PgBouncer).
 *
 *   PG_TEST_BINS=… PG_TEST_PGBOUNCER=… PG_TEST_MIGRATE_PYTHON=… mocha … tests/modules/agent-harness/conversation-seen.pg.itest.ts
 */
import 'reflect-metadata';
import { expect } from 'chai';
import { PgConversationRepository } from '../../../src/libs/repositories/conversation/pg';
import {
  getConversationRepository,
  setConversationRepository,
} from '../../../src/libs/repositories/conversation';
import { conversationSeenMarks } from '../../../src/libs/repositories/agent-harness/conversation-seen';
import { PgHarnessChatSessionRepository } from '../../../src/libs/repositories/agent-harness/chat-session-repository/pg';
import { RunListService } from '../../../src/modules/agent-harness/application/run-lists';
import { SessionRunService } from '../../../src/modules/agent-harness/application/session-run-service';
import { HarnessNotFoundError } from '../../../src/modules/agent-harness/domain/errors';
import { describeConversationSeenContract } from './support/conversation-seen-contract';
import { PgStack, boundStore, hexOrg, inOrg, pgBins, pgSuite, startHarnessPg } from './support/harness-pg';

for (const bin of pgBins()) {
  pgSuite(`conversation seen marks on PostgreSQL (${bin}) behind PgBouncer`, function () {
    this.timeout(120_000);
    let stack: PgStack;
    before(async () => {
      stack = await startHarnessPg(bin, 'harness_conversation_seen');
      setConversationRepository(new PgConversationRepository());
    });
    after(async () => {
      setConversationRepository();
      await stack?.stop();
    });

    describeConversationSeenContract('chat_sessions.harness_seen', () => ({
      marks: boundStore(conversationSeenMarks()),
      conversation: (orgId, userId) =>
        inOrg(orgId, async () =>
          (
            await getConversationRepository().createSession({
              orgId,
              userId,
              initiator: userId,
              title: 'seen',
              lastActivityAt: Date.now(),
              status: 'Complete',
              sessionType: 'chat',
            })
          )._id,
        ),
      updatedAt: (orgId, sessionId) =>
        inOrg(orgId, async () => {
          const row = await getConversationRepository().findHarnessSession(sessionId, orgId);
          return new Date(row?.session.updatedAt ?? 0).getTime();
        }),
      reset: async () => {
        await stack.admin((c) => c.query('TRUNCATE conversation.chat_sessions CASCADE'));
      },
    }));

    it('SEEN-04: the owner marks a chat that has not run on the harness yet; a person it is not shared with gets 404', async () => {
      const orgId = hexOrg();
      const owner = hexOrg();
      const stranger = hexOrg();
      const sessionId = await inOrg(orgId, async () =>
        (
          await getConversationRepository().createSession({
            orgId,
            userId: owner,
            initiator: owner,
            title: 'before the harness',
            lastActivityAt: Date.now(),
            status: 'Complete',
            sessionType: 'chat',
          })
        )._id,
      );
      const seen = boundStore(conversationSeenMarks());
      const service = new RunListService({
        runs: {} as never,
        seen,
        access: new SessionRunService({} as never, new PgHarnessChatSessionRepository()),
        now: () => 7_000,
      });
      expect(await inOrg(orgId, () => service.markSeen({ orgId, actorId: owner, sessionId }))).to.deep.equal({ seenUpTo: 7_000 });
      const refused = await inOrg(orgId, () => service.markSeen({ orgId, actorId: stranger, sessionId })).catch((e: unknown) => e);
      expect(refused).to.be.instanceOf(HarnessNotFoundError);
      expect([...(await seen.read(orgId, stranger, [sessionId]))]).to.deep.equal([]);
    });
  });
}
