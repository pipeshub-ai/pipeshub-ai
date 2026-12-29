/** The contract in ./contract/repeated-answer.contract on PostgreSQL (PG_TEST_BINS, PG_TEST_PGBOUNCER, PG_TEST_MIGRATE_PYTHON). */
import 'reflect-metadata';
import { setConversationRepository } from '../../src/libs/repositories/conversation';
import { PgConversationRepository } from '../../src/libs/repositories/conversation/pg';
import { describeRepeatedAnswerContract } from './contract/repeated-answer.contract';
import { PG_BINS, PgStack, haveStack, newId, startPgStack } from './pg-store-harness';

for (const bin of PG_BINS.length ? PG_BINS : ['none']) {
  (haveStack ? describe : describe.skip)(`an answer that repeats an earlier one, on PostgreSQL (${bin})`, function () {
    this.timeout(180_000);
    let stack: PgStack;
    const store = process.env.DOC_STORE;
    const repo = new PgConversationRepository();
    before(async () => {
      process.env.DOC_STORE = 'postgres';
      stack = await startPgStack(bin, 'repeated_answer');
      setConversationRepository(repo);
    });
    after(async () => {
      if (store === undefined) delete process.env.DOC_STORE;
      else process.env.DOC_STORE = store;
      setConversationRepository();
      await stack?.stop();
    });
    describeRepeatedAnswerContract({
      repo,
      newId,
      asStoredBefore: (id) => stack.admin((c) => c.query(
        `UPDATE conversation.chat_messages SET provenance = NULL, label_ver = NULL, label_history = '[]',
           in_reply_to = NULL, requested_by = NULL, author_user_id = NULL,
           harness = harness - ARRAY['sourcesRead', 'sourcesGiven', 'earlierResults', 'memoryServable', 'runId', 'runOutcome']
         WHERE session_id::text = $1`,
        [id],
      )),
    });
  });
}
