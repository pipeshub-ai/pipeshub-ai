/**
 * A schedule's answered card through the real conversation router, on PostgreSQL.
 *
 *   PG_TEST_BINS=… PG_TEST_PGBOUNCER=… PG_TEST_MIGRATE_PYTHON=… npm run test:pg-harness
 */
import 'reflect-metadata';
import { setConversationRepository } from '../../../src/libs/repositories/conversation';
import { PgConversationRepository } from '../../../src/libs/repositories/conversation/pg';
import { describeAnsweredConnectionRoute } from './support/answered-connection-route';
import { PgStack, haveStack, newId, startPgStack, PG_BINS } from '../../stores/pg-store-harness';

const suite = haveStack ? describe : describe.skip;

for (const bin of PG_BINS.length ? PG_BINS : ['none']) {
  suite(`a schedule’s answered card on PostgreSQL (${bin})`, function () {
    this.timeout(120_000);
    let stack: PgStack;
    let store: string | undefined;

    before(async () => {
      stack = await startPgStack(bin, 'answered_connection');
      store = process.env.DOC_STORE;
      process.env.DOC_STORE = 'postgres';
      setConversationRepository(new PgConversationRepository());
    });
    after(async () => {
      setConversationRepository();
      if (store === undefined) delete process.env.DOC_STORE;
      else process.env.DOC_STORE = store;
      await stack?.stop();
    });

    describeAnsweredConnectionRoute(newId);
  });
}
