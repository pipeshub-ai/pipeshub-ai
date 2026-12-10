/**
 * The conversation and saved-search repositories on PostgreSQL (Alembic head, row-level security,
 * through PgBouncer): the same contract suites the Mongo stores meet.
 *
 *   PG_TEST_BINS=… PG_TEST_PGBOUNCER=… PG_TEST_MIGRATE_PYTHON=… npm run test:pg-stores
 */
import 'reflect-metadata';
import { expect } from 'chai';
import { PgConversationRepository } from '../../src/libs/repositories/conversation/pg';
import { PgSemanticSearchRepository } from '../../src/libs/repositories/semantic-search/pg';
import { describeConversationContract } from './contract/conversation.contract';
import { describeSemanticSearchContract } from './contract/semantic-search.contract';
import { OrgLedger, PG_BINS, PgStack, haveStack, newId, scoped, scopedUow, startPgStack } from './pg-store-harness';

const suite = haveStack ? describe : describe.skip;

for (const bin of PG_BINS.length ? PG_BINS : ['none']) {
  suite(`PostgreSQL conversation stores (${bin}) behind PgBouncer`, function () {
    this.timeout(120_000);
    let stack: PgStack;
    const ledger = new OrgLedger();

    before(async () => {
      stack = await startPgStack(bin, undefined, { jobs: true }); // the jobs login reads the harness sweeps across orgs
    });
    after(async () => {
      await stack?.stop();
    });

    describe('ConversationRepository contract', () => {
      describeConversationContract({
        repo: scoped(new PgConversationRepository(), ledger, {
          findIdsByContent: 0, listArtifactMarkerContents: 1, updateUserQueryContent: 1, patchTurnSession: 1, reserveChangeRevs: 1, retireMessages: 1, findLive: 2, findDetail: 2, renameSession: 2, softDeleteGranted: 1, softDeleteAgent: 1, setArchived: 2, applyEditionUpdate: 2, countByProject: 0, listVisibleSummaries: 0, appendMessages: 1, replaceMessage: 1, deleteMessages: 1,
          appendFeedback: 1, findMessage: 1, findOpeningMessage: 1, replaceTitle: 1, countMessages: 1, findLatestQuestionBefore: 1, findAnswers: 1, getCitations: 1, deleteCitations: 1, discardSession: 1,
          listMessageLabels: 0, listMessagesOfRuns: 0, listAnswerClosures: 0, saveAnswerClosures: 0, listShareMarks: 0,
          findGranted: 2, findHarnessSession: 1, setHarnessFields: 1, listIdleSessions: 0, expireIdleSession: 0, sessionDeletionStates: 0,
          listUserSessionsAfter: 0, markAttachmentsRemoved: 0, findAttachmentCarriers: 0, redactRecordText: 0, listCitedRecordIds: 0, listReadRecordIds: 0,
          listOwnedForHandover: 0, transferOwners: 0, markDeletedForErasure: 0, listSessionIdsAfter: 0, deleteOrgCitations: 0, bumpAclVersion: 0,
          softDeleteByAgent: 0, softDeleteByProject: 0, softDeleteByOwner: 0, citationIdsInUse: 0, markAccessRevoked: 0, markEphemeral: 0,
          listSessionAttachmentRefs: 0, listCarriedAttachments: 0, liveSessionIdsOfProject: 0,
        }),
        uow: scopedUow(),
        transactional: true,
        stripsNul: true,
        aclVersions: false,
        newId,
        storeRawAppliedFilters: (sessionId, appliedFilters) =>
          stack.admin(async (c) => {
            const { rowCount } = await c.query(
              'UPDATE conversation.chat_messages SET applied_filters = $2::jsonb WHERE session_id = $1',
              [sessionId, JSON.stringify(appliedFilters)],
            );
            expect(rowCount).to.be.greaterThan(0);
          }),
        stampsOf: (ref) =>
          stack.admin(async (c) => {
            const { rows } = await c.query<{ rev: string; change_rev: string; updated_at: Date }>(
              `SELECT s.rev, m.change_rev, m.updated_at FROM conversation.chat_sessions s JOIN conversation.chat_messages m ON m.session_id = s.id AND m.org_id = s.org_id
                WHERE s.id = $1 AND m.id = $2`,
              [ref.sessionId, ref.messageId],
            );
            return { rev: Number(rows[0]?.rev), changeRev: Number(rows[0]?.change_rev), updatedAt: rows[0]?.updated_at.getTime() };
          }),
      });
    });

    describe('a discarded chat', () => {
      it('is locked before its messages: a write that holds the chat first is never kept waiting by its messages', async () => {
        const conversations = scoped(new PgConversationRepository(), ledger, { discardSession: 1 });
        const org = newId(), user = newId();
        const s = await conversations.openSession(
          { orgId: org, userId: user, initiator: user, title: 'chat', lastActivityAt: Date.now(), status: 'Complete', sessionType: 'chat' } as never,
          { messageType: 'user_query', content: 'q' } as never,
        );
        await stack.admin(async (c) => {
          await c.query('BEGIN');
          let discard: Promise<unknown> | undefined;
          try {
            // what a write that takes the chat's stamp holds before it writes a message
            await c.query('SELECT id FROM conversation.chat_sessions WHERE org_id = $1 AND id = $2 FOR UPDATE', [org, s._id]);
            discard = conversations.discardSession(s._id, org);
            await new Promise((resolve) => setTimeout(resolve, 500));
            // the discard waits on the chat, so it holds none of its messages yet
            const { rowCount } = await c.query(
              'SELECT id FROM conversation.chat_messages WHERE org_id = $1 AND session_id = $2 FOR UPDATE NOWAIT',
              [org, s._id],
            );
            expect(rowCount).to.equal(1);
            await c.query('COMMIT');
          } catch (e) {
            await c.query('ROLLBACK');
            await discard?.catch(() => undefined);
            throw e;
          }
          expect(await discard).to.deep.equal({ sessions: 1, messages: 1 });
        });
      });
    });

    describe('SemanticSearchRepository contract', () => {
      describeSemanticSearchContract({
        repo: scoped(new PgSemanticSearchRepository(), ledger, {
          findVisible: 0, listVisible: 0, unarchive: 0, delete: 0, deleteVisible: 0, findCitations: 0, dropRecords: 0,
        }),
        uow: scopedUow(),
        newId,
        countHits: (ids) =>
          stack.admin(async (c) => Number((await c.query('SELECT count(*)::int AS n FROM conversation.citations WHERE id = ANY($1::text[])', [ids])).rows[0].n)),
        setCreatedAt: (id, at) =>
          stack.admin(async (c) => { await c.query('UPDATE conversation.semantic_searches SET created_at = $2 WHERE id = $1', [id, at]) }),
      });
    });
  });
}
