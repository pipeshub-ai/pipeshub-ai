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
import { OrgLedger, PG_BINS, PgStack, haveStack, inOrg, newId, scoped, scopedUow, startPgStack } from './pg-store-harness';
import { waitUntil } from './admin-delete-race';
import { redactMarkedCitationRows } from '../../src/modules/enterprise_search/utils/fork-conversation';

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
          listUserSessionsAfter: 0, markAttachmentsRemoved: 0, findAttachmentCarriers: 0, redactRecordText: 0, listCitedRecordIds: 0, listReadRecordIds: 0, listRedactedRecordIds: 0,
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

    describe("a deleted record's redaction against a concurrent write", () => {
      const conversations = () => scoped(new PgConversationRepository(), ledger, { redactRecordText: 0, appendMessages: 1 });
      /** How many of the redaction's statements wait on a lock (read from its own connection: a transaction's view of the
       * activity is fixed at its first read). */
      const waitingRedactions = () =>
        stack.admin(async (a) => Number((await a.query(
          `SELECT count(*) AS n FROM pg_stat_activity WHERE wait_event_type = 'Lock' AND query LIKE '%pipeshub:conversation.%'`,
        )).rows[0].n));
      /** `during` runs in a superuser transaction that holds `lock` (a row it locks), once the redaction waits on it. */
      const whileLocked = <T>(lock: [string, string[]], redact: () => Promise<T>, during: (c: import('pg').Client) => Promise<unknown>): Promise<T> =>
        stack.admin(async (c) => {
          await c.query('BEGIN');
          let redaction: Promise<T> | undefined;
          try {
            await c.query(lock[0], lock[1]);
            redaction = redact();
            await waitUntil('the redaction waits on the lock', async () => (await waitingRedactions()) >= 1);
            await during(c);
            await c.query('COMMIT');
          } catch (e) {
            await c.query('ROLLBACK');
            await redaction?.catch(() => undefined);
            throw e;
          }
          return redaction;
        });

      it('a row whose answer a regenerate replaced before the lock, with one that reads another record only, keeps its tool results', async () => {
        const repo = conversations();
        const org = newId(), user = newId();
        const s = await repo.openSession(
          { orgId: org, userId: user, initiator: user, title: 'chat', lastActivityAt: Date.now(), status: 'Complete', sessionType: 'chat' } as never,
          { messageType: 'user_query', content: 'q' } as never,
        );
        const [row] = await repo.appendMessages(s._id, org, [{
          messageType: 'bot_response', content: 'old answer', createdAt: new Date(), updatedAt: new Date(),
          parts: [{ type: 'tool_call', toolName: 'search', resultPreview: 'old text' }, { type: 'text', content: 'old answer' }],
          sourcesRead: { recordIds: ['gone'], complete: true },
        } as never]);
        const regenerated = [{ type: 'tool_call', toolName: 'search', resultPreview: 'kept text' }, { type: 'text', content: 'new answer' }];
        const done = await whileLocked(
          ['SELECT id FROM conversation.chat_messages WHERE org_id = $1 AND id = $2 FOR UPDATE', [org, row!._id]],
          () => repo.redactRecordText(org, ['gone']),
          (c) => c.query(
            `UPDATE conversation.chat_messages SET parts = $3::jsonb,
               harness = jsonb_set(coalesce(harness, '{}'::jsonb), '{sourcesRead}', '{"recordIds": ["kept"], "complete": true}'::jsonb)
             WHERE org_id = $1 AND id = $2`,
            [org, row!._id, JSON.stringify(regenerated)],
          ),
        );
        expect(done).to.deep.equal({ citations: 0, messages: 0 });
        const parts = await stack.admin(async (c) => (await c.query('SELECT parts FROM conversation.chat_messages WHERE id = $1', [row!._id])).rows[0].parts);
        expect(parts).to.deep.equal(regenerated);
      });

      it('a citation another clean-up removed after it was read is not counted as redacted', async () => {
        const repo = conversations();
        const org = newId();
        const [cit] = await repo.createCitations([{
          content: 'Carol earns 185k', chunkIndex: 1, citationType: 'vectordb|document',
          metadata: { orgId: org, recordId: 'gone', mimeType: 'm', recordName: 'n', origin: 'UPLOAD' },
        }] as never);
        const done = await whileLocked(
          ['SELECT id FROM conversation.citations WHERE org_id = $1 AND id = $2 FOR UPDATE', [org, cit!._id]],
          () => repo.redactRecordText(org, ['gone']),
          (c) => c.query('DELETE FROM conversation.citations WHERE org_id = $1 AND id = $2', [org, cit!._id]),
        );
        expect(done).to.deep.equal({ citations: 0, messages: 0 });
      });
      it("a Compare branch committed while the redaction is in flight, after its row passes, is cleared by the branch's post-commit scan", async () => {
        const repo = scoped(new PgConversationRepository(), ledger, { redactRecordText: 0, appendMessages: 1, getCitations: 1, listRedactedRecordIds: 0 });
        const org = newId(), user = newId();
        const preview = [{ type: 'tool_call', toolName: 'search', resultPreview: 'Carol earns 185k' }, { type: 'text', content: 'answer' }];
        const [cit] = await repo.createCitations([{
          content: 'Carol earns 185k', chunkIndex: 1, citationType: 'vectordb|document',
          metadata: { orgId: org, recordId: 'gone', mimeType: 'm', recordName: 'n', origin: 'UPLOAD' },
        }] as never);
        const open = () => repo.openSession(
          { orgId: org, userId: user, initiator: user, title: 'chat', lastActivityAt: Date.now(), status: 'Complete', sessionType: 'chat' } as never,
          { messageType: 'user_query', content: 'q' } as never,
        );
        const answer = (citing: boolean) => ({
          messageType: 'bot_response', content: 'answer', createdAt: new Date(), updatedAt: new Date(), parts: preview,
          ...(citing ? { citations: [{ citationId: cit!._id }] } : { sourcesRead: { recordIds: ['gone'], complete: true } }),
        });
        const s = await open();
        await repo.appendMessages(s._id, org, [answer(true) as never]);
        const branch = await open();
        let scan: Promise<void> | undefined;
        let scanned = false;
        // The redaction waits to mark the citation, its row passes done; the branch's copy (what it read of the thread before
        // the redaction reached it) commits now, and its post-commit scan runs before the redaction commits.
        await whileLocked(
          ['SELECT id FROM conversation.citations WHERE org_id = $1 AND id = $2 FOR UPDATE', [org, cit!._id]],
          () => repo.redactRecordText(org, ['gone']),
          async () => {
            await repo.appendMessages(branch._id, org, [answer(true) as never, answer(false) as never]);
            scan = inOrg(org, () => redactMarkedCitationRows(branch._id, org, repo)).finally(() => {
              scanned = true;
            });
            // The scan's own redaction queues behind the first one, or the scan ended having found nothing.
            await waitUntil('the scan redacts or ends', async () => scanned || (await waitingRedactions()) >= 2);
          },
        );
        await scan;
        const parts = await stack.admin(async (c) =>
          (await c.query('SELECT parts FROM conversation.chat_messages WHERE org_id = $1 AND session_id = $2 AND parts <> \'[]\'::jsonb', [org, branch._id])).rows.map((r) => r.parts));
        expect(parts).to.have.length(2);
        expect(JSON.stringify(parts)).to.not.include('Carol earns 185k');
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
