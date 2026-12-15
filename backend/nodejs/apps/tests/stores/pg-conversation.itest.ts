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
import { describeConversationChangeContract } from './contract/conversation-changes.contract';
import { describeMemoryPartsContract } from './contract/memory-parts.contract';
import { PgPartRegistry } from '../../src/libs/repositories/agent-harness/memory-parts/pg';
import sinon from 'sinon';
import { Client } from 'pg';
import { PgOutboxRepository } from '../../src/libs/repositories/outbox/pg';
import type { ConversationChange } from '../../src/libs/repositories/conversation';
import { describeSemanticSearchContract } from './contract/semantic-search.contract';
import { CONVERSATION_ORG_ARGS, OrgLedger, PG_BINS, PgStack, haveStack, inOrg, newId, scoped, scopedUow, startPgStack } from './pg-store-harness';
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
        repo: scoped(new PgConversationRepository(), ledger, CONVERSATION_ORG_ARGS),
        unbound: new PgConversationRepository(),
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

    describe('ConversationRepository change rows', () => {
      describeConversationChangeContract({
        repo: scoped(new PgConversationRepository(), ledger, CONVERSATION_ORG_ARGS),
        uow: scopedUow(),
        transactional: true,
        newId,
        changeRowsOf: (orgId, sessionId) =>
          stack.admin(async (c) => {
            const { rows } = await c.query<{ value: string }>(
              'SELECT value FROM platform.outbox WHERE ordering_key = $1 ORDER BY created_at, id',
              [`conversation:${orgId}:${sessionId}`],
            );
            return rows.map((row) => (JSON.parse(row.value) as { payload: ConversationChange }).payload);
          }),
        // As an edition binds the two share seams (conversation_0017) to share rows of its own: the defaults, plus the
        // people (the view) and teams (the function) of a table this test keeps in place of the edition's.
        shareAsEdition: (orgId, sessionId, share) =>
          stack.admin(async (c) => {
            await c.query(`CREATE TABLE IF NOT EXISTS conversation.test_edition_principals (
              org_id text NOT NULL, session_id text NOT NULL, user_id text, team_id text)`);
            await c.query('GRANT SELECT ON conversation.test_edition_principals TO pipeshub_node, pipeshub_jobs');
            await c.query(`CREATE OR REPLACE FUNCTION conversation.share_rows(p_org text, p_session text) RETURNS jsonb
              LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
                SELECT COALESCE(jsonb_agg(r ORDER BY n), '[]'::jsonb) FROM (
                  SELECT jsonb_build_object('userId', m.user_id, 'accessLevel', m.access_level, '_id', m.entry_id) AS r, m.pos AS n
                    FROM conversation.chat_session_members m WHERE m.org_id = p_org AND m.session_id = p_session
                  UNION ALL
                  SELECT jsonb_build_object('teamId', t.team_id, 'accessLevel', 'read'), 1000000
                    FROM conversation.test_edition_principals t
                    WHERE t.org_id = p_org AND t.session_id = p_session AND t.team_id IS NOT NULL) rows
              $$`);
            await c.query(`CREATE OR REPLACE VIEW conversation.session_members WITH (security_invoker = true) AS
              SELECT m.org_id, m.session_id, m.user_id, m.access_level FROM conversation.chat_session_members m
              UNION ALL
              SELECT t.org_id, t.session_id::conversation.oid24, t.user_id::conversation.oid24, 'read'
                FROM conversation.test_edition_principals t WHERE t.user_id IS NOT NULL`);
            await c.query(
              'INSERT INTO conversation.test_edition_principals (org_id, session_id, user_id, team_id) VALUES ($1, $2, $3, NULL), ($1, $2, NULL, $4)',
              [orgId, sessionId, share.userId, share.teamId],
            );
            // The edition's person only behind the view and its team only behind the function: each seam is shown read.
            await c.query('UPDATE conversation.chat_sessions SET is_shared = true WHERE org_id = $1 AND id = $2', [orgId, sessionId]);
          }),
        rawMemoryOn: (sessionId) =>
          stack.admin(
            async (c) =>
              (await c.query<{ memory_on: boolean | null }>('SELECT memory_on FROM conversation.chat_sessions WHERE id = $1', [sessionId]))
                .rows[0]?.memory_on ?? null,
          ),
        // One statement: nothing can land between its reads.
        betweenReads: async (read, write) => {
          await write();
          return read();
        },
        breakChangeRows: () => {
          const stub = sinon.stub(PgOutboxRepository.prototype, 'appendMany').rejects(new Error('the outbox is down'));
          return () => stub.restore();
        },
        countStatements: async (fn) => {
          const spy = sinon.spy(Client.prototype, 'query');
          try {
            const out = await fn();
            return { out, statements: spy.callCount };
          } finally {
            spy.restore();
          }
        },
      });
    });

    describe('the parts registry over PostgreSQL conversations', () => {
      describeMemoryPartsContract({
        repo: new PgConversationRepository(),
        registry: new PgPartRegistry(),
    docStore: 'postgres',
        newId,
        rewritePartsLikeOldCode: (orgId, messageId, parts) =>
        stack.admin(async (c) => {
          const { rowCount } = await c.query('UPDATE conversation.chat_messages SET parts = $3::jsonb WHERE org_id = $1 AND id = $2', [
            orgId,
            messageId,
            JSON.stringify(parts),
          ]);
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
