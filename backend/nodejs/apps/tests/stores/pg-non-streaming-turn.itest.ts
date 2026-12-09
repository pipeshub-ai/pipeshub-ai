/**
 * The save of a non-streaming first turn on PostgreSQL. A first turn holds no lease: its answer, its citations and the
 * chat's status commit in one unit, so a status write that fails leaves no answer and no citation behind. The response
 * is built after that unit commits, so a reload of the chat's rows that fails (a statement timeout) no longer undoes the
 * answer. Runs `completeTurn` for real over the PostgreSQL conversation store; only the AI backend call is stubbed.
 *
 *   PG_TEST_BINS=… PG_TEST_PGBOUNCER=… PG_TEST_MIGRATE_PYTHON=… mocha … tests/stores/pg-non-streaming-turn.itest.ts
 */
import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { AIServiceCommand } from '../../src/libs/commands/ai_service/ai.service.command';
import { PgConversationRepository } from '../../src/libs/repositories/conversation/pg';
import { setConversationRepository } from '../../src/libs/repositories/conversation';
import { kernelTx } from '../../src/libs/repositories/pg';
import type { Tx } from '../../src/libs/repositories/uow';
import {
  completeTurn,
  openConversation,
} from '../../src/modules/enterprise_search/utils/non-streaming-chat';
import { PG_BINS, PgStack, haveStack, inOrg, newId, startPgStack } from './pg-store-harness';

const suite = haveStack ? describe : describe.skip;
const ANSWER = 'CANARY-ANSWER: the board figure is 4.2M.';

type Row = Record<string, unknown>;

for (const bin of PG_BINS.length ? PG_BINS : ['none']) {
  suite(`PostgreSQL non-streaming first turn (${bin})`, function () {
    this.timeout(240_000);
    let stack: PgStack;
    const conversations = new PgConversationRepository();
    const savedDocStore = process.env.DOC_STORE;
    // Unique to each test, so a citation another test left behind is never counted.
    let CITED = '';

    before(async () => {
      stack = await startPgStack(bin, 'non_streaming_turn', { pool: 4, clientPool: 16 });
    });
    after(async () => {
      await stack?.stop();
    });
    beforeEach(() => {
      CITED = `CANARY-CITED text from the board deck ${newId()}`;
      process.env.DOC_STORE = 'postgres';
      setConversationRepository(conversations);
      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: {
          answer: ANSWER,
          citations: [{ content: CITED, chunkIndex: 0, citationType: 'vectordb|document', metadata: { recordId: 'rec-1' } }],
        },
        msg: '',
      } as never);
    });
    afterEach(() => {
      if (savedDocStore === undefined) delete process.env.DOC_STORE;
      else process.env.DOC_STORE = savedDocStore;
      sinon.restore();
      setConversationRepository();
    });

    /** A first turn: a new chat with its question, as the route opens it. */
    const firstTurn = async () => {
      const org = newId(),
        owner = newId();
      const { conversation } = await inOrg(
        org,
        () =>
          openConversation(
            { orgId: org, userId: owner, initiator: owner, title: 'Board', lastActivityAt: Date.now(), status: 'Inprogress', sessionType: 'chat' } as never,
            { messageType: 'user_query', content: 'What does the board deck say?' } as never,
          ),
        owner,
      );
      const options = {
        target: { kind: 'assistant' as const },
        conversation,
        aiBackend: 'http://ai',
        request: { path: '/api/v1/chat', payload: {} } as never,
        headers: {},
        modelInfo: {} as never,
      };
      return { org, owner, conversation, options };
    };

    const rowsOf = (org: string, owner: string, id: string): Promise<Row[]> =>
      inOrg(org, async () => (await conversations.listMessages(id, { orgId: org })).map((r) => r.dto as unknown as Row), owner);

    const citationsWith = (text: string): Promise<number> =>
      stack.admin(async (c) => Number((await c.query('SELECT count(*) AS n FROM conversation.citations WHERE content = $1', [text])).rows[0].n));

    it('a status write that fails after the answer is written leaves no answer and no citation behind', async () => {
      const { org, owner, conversation, options } = await firstTurn();
      // Only the turn's own status write fails; the failure's record after it writes as usual.
      const patch = sinon.stub(conversations, 'patchTurnSession');
      patch.onFirstCall().rejects(new Error('status write failed'));
      patch.callThrough();

      let thrown: unknown;
      await inOrg(org, () => completeTurn(options), owner).catch((error: unknown) => (thrown = error));

      expect(thrown).to.be.instanceOf(Error);
      expect(patch.callCount).to.be.at.least(1);
      const rows = await rowsOf(org, owner, String(conversation._id));
      expect(JSON.stringify(rows)).to.not.include('CANARY-ANSWER');
      expect(rows.filter((r) => r.messageType === 'bot_response' && r.content === ANSWER)).to.have.length(0);
      expect(await citationsWith(CITED)).to.equal(0);
    });

    it('a reload of the chat that fails after the answer is saved keeps the answer, its citation and its status', async () => {
      const { org, owner, conversation, options } = await firstTurn();
      // The full-history reload hits a statement error: inside a unit it would abort that unit.
      const list = conversations.listMessages.bind(conversations);
      type Query = Parameters<PgConversationRepository['listMessages']>[1];
      const reload = sinon.stub(conversations, 'listMessages').callsFake(async (id: string, q: Query, tx?: Tx) => {
        if (q.withCitations === true) {
          if (tx) await kernelTx(tx).query('/* pipeshub:test.reload_fails */ SELECT 1 / 0', []);
          throw new Error('canceling statement due to statement timeout');
        }
        return list(id, q, tx);
      });

      const done = await inOrg(org, () => completeTurn(options), owner);
      reload.restore();

      expect(reload.called).to.equal(true);
      expect(JSON.stringify(done.conversation)).to.include('CANARY-ANSWER');
      const rows = await rowsOf(org, owner, String(conversation._id));
      expect(rows.filter((r) => r.messageType === 'bot_response' && r.content === ANSWER)).to.have.length(1);
      expect(await citationsWith(CITED)).to.equal(1);
      const status = await stack.admin(async (c) =>
        (await c.query('SELECT status FROM conversation.chat_sessions WHERE id = $1', [String(conversation._id)])).rows[0]?.status,
      );
      expect(status).to.equal('Complete');
    });
  });
}
