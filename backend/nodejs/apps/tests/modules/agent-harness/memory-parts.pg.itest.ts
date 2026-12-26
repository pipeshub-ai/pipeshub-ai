/**
 * MEM-V2 V1.1 PR 3 on PostgreSQL in the harness suite (Alembic head, row-level security, PgBouncer in transaction mode):
 * the parts registry contract over PostgreSQL conversations, as `tests/stores/pg-conversation.itest.ts` runs it, plus the
 * person's and the org's erasure of the registry rows and another org seeing none of them.
 *
 *   PG_TEST_BINS=… PG_TEST_PGBOUNCER=… PG_TEST_MIGRATE_PYTHON=… npm run test:pg-harness
 */
import 'reflect-metadata';
import { expect } from 'chai';
import { PgConversationRepository } from '../../../src/libs/repositories/conversation/pg';
import { setConversationRepository } from '../../../src/libs/repositories/conversation';
import { PgPartRegistry } from '../../../src/libs/repositories/agent-harness/memory-parts/pg';
import { registrationOf } from '../../../src/modules/agent-harness/domain/memory-parts';
import { newObjectId } from '../../../src/libs/repositories/ids';
import { describePartRegistryContract } from './support/part-registry-contract';
import { describeMemoryIndexFeedContract } from './support/memory-index-feed-contract';
import { PgMemoryIndexFeed } from '../../../src/libs/repositories/agent-harness/memory-index-feed/pg';
import { PgOutboxRepository } from '../../../src/libs/repositories/outbox/pg';
import { BrokerTopic } from '../../../src/libs/types/messaging.types';
import { describeMemoryPartsContract, type MemoryPartsFixture } from '../../stores/contract/memory-parts.contract';
import { PgStack, hexOrg, inOrg, pgBins, pgSuite, resetHarnessPg, startHarnessPg } from './support/harness-pg';

for (const bin of pgBins()) {
  pgSuite(`MEM-V2 parts registry on PostgreSQL (${bin}) behind PgBouncer`, function () {
    this.timeout(120_000);
    let stack: PgStack;
    before(async () => {
      stack = await startHarnessPg(bin, 'harness_memory_parts');
      setConversationRepository(new PgConversationRepository());
    });
    after(async () => {
      setConversationRepository();
      await stack?.stop();
    });

    const partsFixture: MemoryPartsFixture = {
      repo: new PgConversationRepository(),
      registry: new PgPartRegistry(),
      docStore: 'postgres',
      marking: {
        registry: (marks) => new PgPartRegistry(marks),
        feed: new PgMemoryIndexFeed(),
        outbox: new PgOutboxRepository(),
        wakeUps: (partitionKey) =>
          stack.admin(async (c) =>
            Number(
              (await c.query<{ n: string }>('SELECT count(*) AS n FROM platform.outbox WHERE topic = $1 AND msg_key = $2', [
                BrokerTopic.MEMORY_INDEX_EVENTS,
                partitionKey,
              ])).rows[0]!.n,
            ),
          ),
      },
      newId: newObjectId,
      rewritePartsLikeOldCode: (orgId, messageId, parts) =>
        stack.admin(async (c) => {
          const { rowCount } = await c.query('UPDATE conversation.chat_messages SET parts = $3::jsonb WHERE org_id = $1 AND id = $2', [
            orgId,
            messageId,
            JSON.stringify(parts),
          ]);
          expect(rowCount).to.equal(1);
        }),
      dropHolderRow: (orgId, sessionId, messageId) =>
        stack.admin(async (c) => {
          const { rowCount } = await c.query(
            'DELETE FROM harness.memory_part_holders WHERE org_id = $1 AND session_id = $2 AND message_id = $3',
            [orgId, sessionId, messageId],
          );
          expect(rowCount).to.equal(1);
        }),
      rewriteLikeOldCode: (orgId, messageId, text) =>
        stack.admin(async (c) => {
          const { rowCount } = await c.query('UPDATE conversation.chat_messages SET content = $3 WHERE org_id = $1 AND id = $2', [
            orgId,
            messageId,
            text,
          ]);
          expect(rowCount).to.equal(1);
        }),
    };
    describeMemoryPartsContract(partsFixture);
    describePartRegistryContract(partsFixture);
    describeMemoryIndexFeedContract({ feed: () => new PgMemoryIndexFeed(), newId: hexOrg });

    describe('erasure and org isolation', () => {
      beforeEach(() => resetHarnessPg(stack));
      const part = (author: string, text: string, sessionId = newObjectId()) =>
        registrationOf(
          sessionId,
          author,
          { messageId: newObjectId(), messageType: 'user_query', content: text, createdAt: 1_000 },
          { contentRev: 0, suspended: false, projectId: null, agentKey: null },
        )!;

      it("a person's erasure takes their contents with every holder; the org's takes the rest; another org sees nothing", async () => {
        const [org, other] = [hexOrg(), hexOrg()];
        const registry = new PgPartRegistry();
        const [alice, bob] = [newObjectId(), newObjectId()];
        await inOrg(org, () => registry.putHolders(org, [part(alice, 'a1'), part(alice, 'a2'), part(bob, 'b1')]));
        await inOrg(other, () => registry.putHolders(other, [part(alice, 'a1')]));
        expect(await inOrg(other, () => registry.byContentKeys(other, [part(alice, 'a1').part.contentKey]))).to.have.length(1);
        expect(await inOrg(org, () => registry.eraseAuthor(org, alice))).to.equal(2);
        expect(await inOrg(org, () => registry.counts(org))).to.deep.equal({ parts: 1, holders: 1 });
        expect(await inOrg(org, () => registry.eraseOrg(org))).to.equal(1);
        expect(await inOrg(org, () => registry.counts(org))).to.deep.equal({ parts: 0, holders: 0 });
        expect(await inOrg(other, () => registry.counts(other))).to.deep.equal({ parts: 1, holders: 1 });
      });
    });
  });
}
