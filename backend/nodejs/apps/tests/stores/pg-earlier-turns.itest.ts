/**
 * What the model is told of a chat's earlier turns, over PostgreSQL behind PgBouncer.
 *
 *   PG_TEST_BINS=… PG_TEST_PGBOUNCER=… PG_TEST_MIGRATE_PYTHON=… mocha … tests/stores/pg-earlier-turns.itest.ts
 */
import 'reflect-metadata';
import { PgConversationRepository } from '../../src/libs/repositories/conversation/pg';
import { setConversationRepository } from '../../src/libs/repositories/conversation';
import { describeEarlierTurnsContract } from './contract/earlier-turns.contract';
import { PG_BINS, PgStack, haveStack, newId, startPgStack } from './pg-store-harness';

const suite = haveStack ? describe : describe.skip;

for (const bin of PG_BINS.length ? PG_BINS : ['none']) {
  suite(`the earlier turns a model is told of, on PostgreSQL (${bin})`, function () {
    this.timeout(240_000);
    let stack: PgStack;
    const repo = new PgConversationRepository();
    const savedDocStore = process.env.DOC_STORE;

    before(async () => {
      stack = await startPgStack(bin, 'earlier_turns', { pool: 4, clientPool: 16 });
      process.env.DOC_STORE = 'postgres';
      setConversationRepository(repo);
    });
    after(async () => {
      setConversationRepository();
      if (savedDocStore === undefined) delete process.env.DOC_STORE;
      else process.env.DOC_STORE = savedDocStore;
      await stack?.stop();
    });

    describeEarlierTurnsContract({
      repo, newId, transactional: true, branches: false,
      withoutVersions: (sessionId) =>
        stack.admin(async (c) => {
          await c.query('UPDATE conversation.chat_messages SET label_ver = NULL WHERE session_id = $1', [sessionId]);
        }),
    });
  });
}
