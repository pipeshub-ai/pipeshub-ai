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
import { describeCitationVerificationContract } from './contract/citation-verification.contract';
import { PgCitationVerificationStore } from '../../src/libs/repositories/citation-verification/pg';
import { describeConversationChangeContract } from './contract/conversation-changes.contract';
import { describeMemoryServeGateContract } from './contract/memory-serve-gate.contract';
import { describeChatRecordsContract } from './contract/chat-records.contract';
import { describePartRegistryContract } from '../modules/agent-harness/support/part-registry-contract';
import { describeMemoryPartsContract, type MemoryPartsFixture } from './contract/memory-parts.contract';
import { describeAnswerOwnWordsContract } from './contract/memory-answers-own-words.contract';
import { PgPartRegistry } from '../../src/libs/repositories/agent-harness/memory-parts/pg';
import { PgMemoryIndexFeed } from '../../src/libs/repositories/agent-harness/memory-index-feed/pg';
import { BrokerTopic } from '../../src/libs/types/messaging.types';
import sinon from 'sinon';
import { Client } from 'pg';
import { PgOutboxRepository } from '../../src/libs/repositories/outbox/pg';
import type { ConversationChange } from '../../src/libs/repositories/conversation';
import { describeSemanticSearchContract } from './contract/semantic-search.contract';
import { CONVERSATION_ORG_ARGS, OrgLedger, PG_BINS, PgStack, haveStack, inOrg, newId, scoped, scopedUow, startPgStack } from './pg-store-harness';
import { waitUntil } from './admin-delete-race';
import { redactMarkedCitationRows } from '../../src/modules/enterprise_search/utils/fork-conversation';
import { oncePerRunId, useRunClaims } from '../../src/modules/enterprise_search/utils/run-claim';
import { PostgresCacheService } from '../../src/libs/services/cache/postgresCache.service';

const suite = haveStack ? describe : describe.skip;

for (const bin of PG_BINS.length ? PG_BINS : ['none']) {
  suite(`PostgreSQL conversation stores (${bin}) behind PgBouncer`, function () {
    this.timeout(120_000);
    let stack: PgStack;
    const ledger = new OrgLedger();

    // The function's body, and the tables the view reads (its deparsed text changes once it is a branch of a UNION).
    const seams = (): Promise<{ fn: string; view: string; tables: string[] }> =>
      stack.admin(async (c) =>
        (await c.query<{ fn: string; view: string; tables: string[] }>(
          `SELECT p.prosrc AS fn, pg_get_viewdef('conversation.session_members'::regclass) AS view,
              ARRAY(SELECT u.table_schema || '.' || u.table_name FROM information_schema.view_table_usage u
                WHERE u.view_schema = 'conversation' AND u.view_name = 'session_members' ORDER BY 1) AS tables
            FROM pg_proc p WHERE p.oid = 'conversation.share_rows(text, text)'::regprocedure`,
        )).rows[0]!,
      );
    let installed = { fn: '', view: '', tables: [] as string[] };
    before(async () => {
      stack = await startPgStack(bin, undefined, { jobs: true }); // the jobs login reads the harness sweeps across orgs
      installed = await seams(); // the share seams as this build installed them
    });
    after(async () => {
      await stack?.stop();
    });

    describe('citation verification contract (CIT-03)', () => {
      describeCitationVerificationContract({
        store: scoped(new PgCitationVerificationStore(), ledger, { getVerifications: 0, recordVerification: 0, listVerifications: 0, deleteVerifications: 0 }),
        newOrg: newId,
        countRows: (orgId) =>
          stack.admin(async (c) => {
            const { rows } = await c.query<{ n: string }>('SELECT count(*) AS n FROM conversation.citation_verifications WHERE org_id = $1', [orgId]);
            return Number(rows[0]?.n);
          }),
      });
    });

    it('gives one runId sent several times at once to one request', async () => {
      const body = { runId: 'fb9da315-f0bc-44d9-8343-8dfc8090424e' };
      const req = { user: { orgId: newId(), userId: newId() }, body } as never;
      let runs = 0;
      const refused: unknown[] = [];
      const turn = oncePerRunId(() => Promise.resolve(void (runs += 1)));
      useRunClaims(new PostgresCacheService());
      try {
        await Promise.all(Array.from({ length: 6 }, () => turn(req, { once: () => undefined } as never, (e) => refused.push(e))));
        expect(runs).to.equal(1);
        expect(refused.map((e) => (e as { statusCode?: number }).statusCode)).to.deep.equal([409, 409, 409, 409, 409]);
      } finally {
        useRunClaims(undefined);
      }
    });

    // As an edition binds the two share seams (conversation_0017) to share rows of its own: the seams this build
    // installed, plus the people (the view) and teams (the function) of a table this test keeps in place of the
    // edition's. Wrapped, not replaced, so the build's own share writes still read in the cases after this one.
const shareAsEdition = (orgId: string, sessionId: string, share: { userId: string; teamId: string }): Promise<void> =>
      stack.admin(async (c) => {
        await c.query(`CREATE TABLE IF NOT EXISTS conversation.test_edition_principals (
          org_id text NOT NULL, session_id text NOT NULL, user_id text, team_id text)`);
        await c.query('GRANT SELECT ON conversation.test_edition_principals TO pipeshub_node, pipeshub_jobs');
        const { rows: [seams] } = await c.query<{ fn: string; view: string }>(
          `SELECT p.prosrc AS fn, pg_get_viewdef('conversation.session_members'::regclass) AS view
            FROM pg_proc p WHERE p.oid = 'conversation.share_rows(text, text)'::regprocedure`,
        );
        if (!seams!.view.includes('test_edition_principals')) {
          const bare = (sql: string) => sql.trim().replace(/;$/, '');
          await c.query(`CREATE OR REPLACE FUNCTION conversation.share_rows(p_org text, p_session text) RETURNS jsonb
            LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $seam$
              SELECT (${bare(seams!.fn)}) || COALESCE((SELECT jsonb_agg(jsonb_build_object('teamId', t.team_id, 'accessLevel', 'read'))
                FROM conversation.test_edition_principals t
                WHERE t.org_id = p_org AND t.session_id = p_session AND t.team_id IS NOT NULL), '[]'::jsonb)
            $seam$`);
          await c.query(`CREATE OR REPLACE VIEW conversation.session_members WITH (security_invoker = true) AS
            ${bare(seams!.view)}
            UNION ALL
            SELECT t.org_id, t.session_id::conversation.oid24, t.user_id::conversation.oid24, 'read'
              FROM conversation.test_edition_principals t WHERE t.user_id IS NOT NULL`);
        }
        await c.query(
          'INSERT INTO conversation.test_edition_principals (org_id, session_id, user_id, team_id) VALUES ($1, $2, $3, NULL), ($1, $2, NULL, $4)',
          [orgId, sessionId, share.userId, share.teamId],
        );
        // The edition's person only behind the view and its team only behind the function: each seam is shown read.
        await c.query('UPDATE conversation.chat_sessions SET is_shared = true WHERE org_id = $1 AND id = $2', [orgId, sessionId]);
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
        verifications: scoped(new PgCitationVerificationStore(), ledger, { getVerifications: 0, recordVerification: 0, listVerifications: 0, deleteVerifications: 0 }),
        storeRawAppliedFilters: (sessionId, appliedFilters) =>
          stack.admin(async (c) => {
            const { rowCount } = await c.query(
              'UPDATE conversation.chat_messages SET applied_filters = $2::jsonb WHERE session_id = $1',
              [sessionId, JSON.stringify(appliedFilters)],
            );
            expect(rowCount).to.be.greaterThan(0);
          }),
        storeRawRedactionVersion: (orgId, recordId, version) =>
          stack.admin(async (c) => {
            const { rowCount } = await c.query(
              'UPDATE conversation.redacted_records SET version = $3, done_at = now(), request = NULL WHERE org_id = $1 AND id = $1 || \'/\' || $2',
              [orgId, recordId, version],
            );
            expect(rowCount).to.equal(1);
          }),
        redactionWaits: () =>
          waitUntil('the redaction waits for a row the unit holds', () =>
            stack.admin(async (c) =>
              Number((await c.query(
                `SELECT count(*) AS n FROM pg_stat_activity WHERE wait_event_type = 'Lock' AND query LIKE '%pipeshub:conversation.redact_%'`,
              )).rows[0].n) > 0,
            ),
          ),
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

    describe('memory serve gate', () => {
      describeMemoryServeGateContract({
        repo: scoped(new PgConversationRepository(), ledger, CONVERSATION_ORG_ARGS),
        newId,
      });
    });

    describe('chat records', () => {
      describeChatRecordsContract({ repo: scoped(new PgConversationRepository(), ledger, CONVERSATION_ORG_ARGS), newId });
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
        shareAsEdition,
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

    // The edition fixture (`shareAsEdition`) must leave the seams the build installed reading as they did, so an edition
    // that binds them to its own share rows keeps that binding for later cases.
    describe('the share seams after the edition fixture', () => {
      it("still read through the build's own seams, wrapped, never replaced", async () => {
        const flat = (sql: string): string => sql.replace(/\s+/g, ' ').trim().replace(/;$/, '');
        // Installed here too (it installs once), so the case holds when it runs alone.
        await shareAsEdition(newId(), newId(), { userId: newId(), teamId: `team-${newId()}` });
        const now = await seams();
        expect(now.view, 'the fixture ran').to.include('test_edition_principals');
        expect(flat(now.fn)).to.include(flat(installed.fn));
        expect(now.tables).to.include.members(installed.tables);
      });

      it("still return the build's own shares, a write share included, through both seams", async () => {
        await shareAsEdition(newId(), newId(), { userId: newId(), teamId: `team-${newId()}` });
        const repo = scoped(new PgConversationRepository(), ledger, CONVERSATION_ORG_ARGS);
        const org = newId(), owner = newId(), writer = newId(), reader = newId();
        const s = await repo.createSession({ orgId: org, userId: owner, initiator: owner, title: 't', lastActivityAt: 1, status: 'Complete', sessionType: 'chat' });
        await repo.setSharing({ kind: 'chat' }, s._id, { isShared: true, orgId: org, sharedWith: [{ userId: writer, accessLevel: 'write' }, { userId: reader, accessLevel: 'read' }] });
        const read = await stack.admin(async (c) => ({
          fn: (await c.query<{ rows: Array<{ userId?: string; accessLevel?: string }> }>('SELECT conversation.share_rows($1, $2) AS rows', [org, s._id])).rows[0]!.rows,
          view: (await c.query<{ user_id: string; access_level: string }>('SELECT user_id, access_level FROM conversation.session_members WHERE org_id = $1 AND session_id = $2 ORDER BY user_id', [org, s._id])).rows,
        }));
        const shares = [{ userId: writer, accessLevel: 'write' }, { userId: reader, accessLevel: 'read' }].sort((a, b) => a.userId.localeCompare(b.userId));
        expect(read.fn.map((r) => ({ userId: r.userId, accessLevel: r.accessLevel })).sort((a, b) => String(a.userId).localeCompare(String(b.userId))), 'share_rows').to.deep.equal(shares);
        expect(read.view.map((r) => ({ userId: r.user_id, accessLevel: r.access_level })), 'session_members').to.deep.equal(shares);
      });
    });

    // A row carries its whole lists of sources, so one that names many of the deleted records must not come once for each.
    it('the rows that read deleted records come once each, however many of the records they name', async () => {
      const repo = scoped(new PgConversationRepository(), ledger, CONVERSATION_ORG_ARGS);
      const org = newId(), owner = newId();
      const s = await repo.createSession({ orgId: org, userId: owner, initiator: owner, title: 't', lastActivityAt: 1, status: 'Complete', sessionType: 'chat' });
      const recordIds = Array.from({ length: 50 }, (_, i) => `rec-${i}`);
      const answer = (counted: string[]) =>
        ({ messageType: 'bot_response', content: 'x', contentFormat: 'MARKDOWN', sourcesRead: { recordIds, complete: true, counted }, sourcesGiven: { recordIds: [], complete: true } }) as never;
      const [read] = await repo.appendMessages(s._id, org, [answer([]), answer(recordIds)]);
      const spy = sinon.spy(Client.prototype, 'query');
      try {
        expect((await repo.rowsNamingRecords(org, recordIds)).rowIds).to.deep.equal([read!._id]);
        const sent = spy.getCalls().filter((call) => JSON.stringify(call.args[0]).includes('rows_naming_records_reading'));
        expect(sent).to.have.length(1);
        const { rows } = await (sent[0]!.returnValue as unknown as Promise<{ rows: unknown[] }>);
        expect(rows).to.have.length(2);
      } finally {
        spy.restore();
      }
    });

    // The deleted-chat sweeps list chats as the jobs role, which needs no read of who a chat is shared with: those people
    // are read in the chat's own organisation, through the share seam.
    describe('the deleted-chat sweeps', () => {
      it("read a deleted chat's people in its own organisation, through the share seam, none as the jobs role", async () => {
        const repo = scoped(new PgConversationRepository(), ledger, CONVERSATION_ORG_ARGS);
        const org = newId(), owner = newId(), sharee = newId(), seamSharee = newId();
        const s = await repo.createSession({ orgId: org, userId: owner, initiator: owner, title: 't', lastActivityAt: 1, status: 'Complete', sessionType: 'chat' });
        await repo.setSharing({ kind: 'chat' }, s._id, { isShared: true, orgId: org, sharedWith: [{ userId: sharee, accessLevel: 'read' }] });
        await shareAsEdition(org, s._id, { userId: seamSharee, teamId: `team-${newId()}` });
        await shareAsEdition(org, s._id, { userId: owner, teamId: `team-${newId()}` }); // the owner is never one of its people
        await repo.softDelete(s._id, { orgId: org, userId: owner });
        // Every table a chat's people are kept in, as this build installed the seam, that the jobs role may read.
        const tables = [...new Set(['conversation.chat_session_members', 'conversation.session_members', 'conversation.test_edition_principals', ...installed.tables])];
        const people = (await stack.admin((c) => c.query<{ t: string }>(`SELECT t FROM unnest($1::text[]) t WHERE has_table_privilege('pipeshub_jobs', t, 'SELECT')`, [tables])))
          .rows.map((r) => r.t).join(', ');
        await stack.admin((c) => c.query(`REVOKE SELECT ON ${people} FROM pipeshub_jobs`));
        try {
          const sweep = new PgConversationRepository(); // as the janitor calls it: no organisation bound
          for (const rows of [await sweep.listPurgeable(Number.MAX_SAFE_INTEGER, null, 10_000), await sweep.listRevocationOwed(null, 10_000)]) {
            const mine = rows.filter((r) => r.orgId === org);
            expect(mine.map((r) => r.id)).to.deep.equal([s._id]);
            expect(mine[0]!.sharedWithUserIds).to.have.members([sharee, seamSharee]);
          }
        } finally {
          await stack.admin((c) => c.query(`GRANT SELECT ON ${people} TO pipeshub_jobs`));
        }
      });
    });

    describe('the parts registry over PostgreSQL conversations', () => {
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
      describeAnswerOwnWordsContract(partsFixture);
      describePartRegistryContract(partsFixture);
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
        const repo = scoped(new PgConversationRepository(), ledger, { redactRecordText: 0, appendMessages: 1, getCitations: 1, listRedactedRecordIds: 0, reopenRedactions: 0 });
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
        verifications: scoped(new PgCitationVerificationStore(), ledger, { getVerifications: 0, recordVerification: 0, listVerifications: 0, deleteVerifications: 0 }),
        transactional: true,
      });
    });
  });
}
