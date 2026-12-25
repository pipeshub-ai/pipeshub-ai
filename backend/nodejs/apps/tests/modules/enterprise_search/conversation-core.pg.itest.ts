/**
 * The conversation core's turn writes and reads on PostgreSQL, with every Mongoose entry point trapped: a first turn,
 * a follow-up's session write, the history a turn is answered from, a regeneration's replace and removals, feedback,
 * a question's edit and the run reservation all go through the conversation repository, never a model.
 *
 *   PG_TEST_BINS=… PG_TEST_PGBOUNCER=… PG_TEST_MIGRATE_PYTHON=… npm run test:pg-harness
 */
import 'reflect-metadata';
import { expect } from 'chai';
import mongoose from 'mongoose';
import sinon from 'sinon';
import { PgConversationRepository } from '../../../src/libs/repositories/conversation/pg';
import { setConversationRepository } from '../../../src/libs/repositories/conversation';
import { CONVERSATION_STATUS } from '../../../src/modules/enterprise_search/constants/constants';
import { RepositoryConversationHistory } from '../../../src/modules/enterprise_search/services/conversation/persistence/message-history';
import { inShortTransaction } from '../../../src/modules/enterprise_search/services/conversation/turn/turn-run';
import { openConversation } from '../../../src/modules/enterprise_search/utils/non-streaming-chat';
import {
  archiveConversation,
  deleteConversationById,
  getAllConversations,
  getConversationById,
  listAllArchivesConversation,
  searchArchivedConversations,
  unarchiveConversation,
  updateTitle,
} from '../../../src/modules/enterprise_search/controller/es_controller';
import { setConversationContext } from '../../../src/modules/enterprise_search/services/conversation/http/conversation-context';
import { ConversationTitleService } from '../../../src/modules/artifacts/services/conversation-title.service';
import * as conversationArtifacts from '../../../src/modules/artifacts/services/conversation-artifacts.service';
import type { ListAccess } from '../../../src/libs/repositories/conversation';
import {
  appendMessageFeedback,
  appendMessages,
  buildUserQueryMessage,
  deleteAgentConversation,
  findSessionIdsMatchingContent,
  getMessages,
  handleRegenerationSuccess,
  patchTurnSession,
  releaseRun,
  replaceMessageWithError,
  reserveRun,
  retireMessagesById,
  updateMessageById,
  updateUserQueryContent,
} from '../../../src/modules/enterprise_search/utils/utils';
import type { IMessage } from '../../../src/modules/enterprise_search/types/conversation.interfaces';
import { PgStack, haveStack, inOrg, newId, startPgStack, PG_BINS } from '../../stores/pg-store-harness';

const suite = haveStack ? describe : describe.skip;

const MODEL_STATICS = [
  'find', 'findOne', 'findById', 'findOneAndUpdate', 'findOneAndReplace', 'updateOne', 'updateMany', 'insertMany',
  'create', 'aggregate', 'countDocuments', 'deleteOne', 'deleteMany', 'bulkWrite', 'exists', 'distinct', 'hydrate',
] as const;

/** Every way the code could reach MongoDB, made to throw. */
function trapMongoose(sandbox: sinon.SinonSandbox): void {
  const refuse = (what: string) => () => {
    throw new Error(`Mongoose called on PostgreSQL: ${what}`);
  };
  for (const name of MODEL_STATICS) {
    sandbox.stub(mongoose.Model, name).callsFake(refuse(`Model.${name}`) as never);
  }
  sandbox.stub(mongoose.Model.prototype, 'save').callsFake(refuse('Model#save') as never);
  sandbox.stub(mongoose, 'startSession').callsFake(refuse('startSession') as never);
}

const answer = (content: string, extra: Partial<IMessage> = {}): IMessage =>
  ({ messageType: 'bot_response', content, contentFormat: 'MARKDOWN', createdAt: new Date(), updatedAt: new Date(), ...extra }) as IMessage;

for (const bin of PG_BINS.length ? PG_BINS : ['none']) {
  suite(`conversation core on PostgreSQL, no Mongoose (${bin})`, function () {
    this.timeout(120_000);
    let stack: PgStack;
    const sandbox = sinon.createSandbox();
    const before0 = process.env.DOC_STORE;

    before(async () => {
      stack = await startPgStack(bin, 'conversation_core');
      process.env.DOC_STORE = 'postgres';
      setConversationRepository(new PgConversationRepository());
      trapMongoose(sandbox);
    });
    after(async () => {
      sandbox.restore();
      setConversationRepository();
      if (before0 === undefined) delete process.env.DOC_STORE;
      else process.env.DOC_STORE = before0;
      await stack?.stop();
    });

    const firstTurn = async (org: string, user: string) =>
      openConversation(
        {
          orgId: org,
          userId: user,
          initiator: user,
          title: 'first',
          lastActivityAt: Date.now(),
          status: CONVERSATION_STATUS.INPROGRESS,
          sessionType: 'chat',
        },
        buildUserQueryMessage('what is new?', undefined, 'quick', undefined, undefined, { authorUserId: user }),
      );

    it('a first turn opens the chat with its question, stamped and authored', async () => {
      const org = newId(), user = newId();
      await inOrg(org, async () => {
        const { conversation, userRow } = await firstTurn(org, user);
        expect(String(conversation.orgId)).to.equal(org);
        expect(userRow).to.include({ seq: 1, authorUserId: user, content: 'what is new?' });
        expect(userRow.changeRev).to.be.a('number');
      });
    });

    it('a follow-up appends and closes its session write in one unit; the history reads what came before', async () => {
      const org = newId(), user = newId();
      await inOrg(org, async () => {
        const { conversation, userRow } = await firstTurn(org, user);
        const [a] = await appendMessages(conversation._id, org, [answer('an answer', { requestedBy: user, inReplyTo: userRow._id })]);
        const q2 = await inShortTransaction(async (tx) => {
          const [row] = await appendMessages(conversation._id, org, [buildUserQueryMessage('and then?', undefined, 'quick', undefined, undefined, { authorUserId: user })], tx);
          expect(await patchTurnSession(conversation, { status: CONVERSATION_STATUS.INPROGRESS, clearFailReason: true, lastActivityAt: Date.now() }, {}, tx)).to.equal(true);
          return row!;
        });
        const history = await new RepositoryConversationHistory().historyBefore(conversation._id, q2.seq, { orgId: org });
        expect(history.map((m) => m.content)).to.deep.equal(['what is new?', 'an answer']);
        expect(String(history[1]!.inReplyTo)).to.equal(userRow._id);
        expect((await getMessages(conversation._id, { orgId: org, sort: -1, limit: 1 }))[0].content).to.equal('and then?');
        expect(a!.requestedBy).to.equal(user);
      });
    });

    it('a regeneration replaces its answer, removes stale rows, and a failure lands on the session', async () => {
      const org = newId(), user = newId();
      await inOrg(org, async () => {
        const { conversation, userRow } = await firstTurn(org, user);
        const [a, card] = await appendMessages(conversation._id, org, [answer('v1'), { messageType: 'tool_call', content: '', createdAt: new Date(), updatedAt: new Date() } as IMessage]);
        const replaced = await updateMessageById(a!._id, org, answer('v2'));
        expect(replaced).to.include({ _id: a!._id, seq: a!.seq, content: 'v2' });
        expect(await retireMessagesById([card!._id], { sessionId: conversation._id, orgId: org }, null, user)).to.equal(1);
        expect((await getMessages(conversation._id, { orgId: org })).map((m) => m.content)).to.deep.equal(['what is new?', 'v2']);
        const edited = await updateUserQueryContent(userRow._id, 'what is newer?', conversation._id, org);
        expect(edited!.content).to.equal('what is newer?');
        const fb = await appendMessageFeedback(a!._id, org, { isHelpful: true, feedbackProvider: user, timestamp: 1 });
        expect(fb!.feedback).to.have.length(1);
        expect(
          await patchTurnSession(conversation, {
            status: CONVERSATION_STATUS.FAILED,
            failReason: 'broke',
            failedRunBy: user,
            lastActivityAt: Date.now(),
            error: { message: 'broke', errorType: 'x', requestedBy: user } as never,
          }),
        ).to.equal(true);
        const repo = new PgConversationRepository();
        const row = (await repo.findById(String(conversation._id)))!;
        expect(row).to.include({ status: CONVERSATION_STATUS.FAILED, failReason: 'broke' });
        expect(row.conversationErrors!.map((e) => e.message)).to.deep.equal(['broke']);
      });
    });

    it('a failed regeneration keeps its answer as stored, and writes its error only over an earlier failure', async () => {
      const org = newId(), user = newId();
      await inOrg(org, async () => {
        const { conversation } = await firstTurn(org, user);
        const [a] = await appendMessages(conversation._id, org, [answer('v1')]);
        const rows = () => getMessages(conversation._id, { orgId: org });
        const before = await rows();
        expect(await replaceMessageWithError(conversation, a!._id, 'broke', null, 'x', undefined, undefined, { requestedBy: user })).to.equal(true);
        expect(await rows()).to.deep.equal(before);
        const stored = await new PgConversationRepository().findById(String(conversation._id));
        expect(stored).to.include({ status: CONVERSATION_STATUS.FAILED, failReason: 'broke' });

        await updateMessageById(a!._id, org, { ...answer('failed'), messageType: 'error' } as IMessage);
        expect(await replaceMessageWithError(conversation, a!._id, 'again', null, 'x', undefined, undefined, { requestedBy: user })).to.equal(false);
        expect((await rows()).at(-1)).to.include({ messageType: 'error', content: 'again' });
      });
    });

    it('a regenerated answer\'s frame carries the chat\'s counter at the answer\'s change stamp', async () => {
      const org = newId(), user = newId();
      await inOrg(org, async () => {
        const { conversation } = await firstTurn(org, user);
        const [a] = await appendMessages(conversation._id, org, [answer('v1')]);
        const { conversation: frame } = await handleRegenerationSuccess(
          { answer: 'v2', citations: [], followUpQuestions: [] } as never,
          conversation,
          a!._id,
          org,
          null,
          undefined,
          undefined,
          undefined,
          undefined,
          'turn',
        );
        const stored = (await getMessages(conversation._id, { orgId: org })).find((m) => String(m._id) === a!._id)!;
        expect(stored.content).to.equal('v2');
        expect((stored as { changeRev?: number }).changeRev).to.be.a('number');
        expect((frame as { rev: number }).rev, 'the frame\'s rev is the answer\'s change stamp').to.equal((stored as { changeRev?: number }).changeRev);
      });
    });

    it('the run reservation claims the owner’s thread once and gives it back', async () => {
      const org = newId(), user = newId();
      await inOrg(org, async () => {
        const { conversation } = await firstTurn(org, user);
        await patchTurnSession(conversation, { status: CONVERSATION_STATUS.COMPLETE, lastActivityAt: Date.now() });
        const actor = { orgId: org, userId: user };
        const r = await reserveRun({ kind: 'chat' }, String(conversation._id), actor);
        expect(r).to.not.equal(null);
        expect(await reserveRun({ kind: 'chat' }, String(conversation._id), { orgId: org, userId: newId() })).to.equal(null);
        await releaseRun(r);
      });
    });

    // Two deletes of one agent chat at once: one conditional write wins, so the erasure is enqueued once.
    it('two concurrent deletes of an agent chat write once and enqueue its erasure once', async () => {
      const org = newId(), user = newId();
      await inOrg(org, async () => {
        const repo = new PgConversationRepository();
        const s = await repo.openSession(
          { orgId: org, userId: user, initiator: user, title: 'a', lastActivityAt: Date.now(), status: 'Complete', sessionType: 'agent', agentKey: 'ag', conversationSource: 'agent_chat' },
          { messageType: 'user_query', content: 'q', createdAt: new Date(), updatedAt: new Date() },
        );
        let enqueued = 0;
        const onDeleted = async () => {
          enqueued += 1;
        };
        const results = await Promise.all(
          [user, newId(), newId()].map((by) => deleteAgentConversation(s._id, 'ag', by, org, onDeleted)),
        );
        expect(results.filter((r) => r !== null), 'one delete wrote').to.have.length(1);
        expect(enqueued, 'the erasure is enqueued once').to.equal(1);
        const deletedBy = results.find((r) => r !== null)!.deletedBy;
        expect((await repo.findById(s._id))!.deletedBy, 'the winning delete is the one recorded').to.equal(deletedBy);
        expect(await deleteAgentConversation(s._id, 'ag', user, org, onDeleted), 'a later delete').to.equal(null);
        expect(enqueued).to.equal(1);
      });
    });

    describe('the list and per-conversation handlers', () => {
      const appConfig = { connectorBackend: 'http://127.0.0.1:1', aiBackend: 'http://127.0.0.1:1' } as never;
      const own: ListAccess = { kind: 'chat', owned: true, shareRows: true, projectIds: [] };

      /** A request as the default guards leave it: the caller, the list rule and, per chat, the grant. */
      const request = (org: string, user: string, extra: { params?: object; query?: object; body?: object; grantId?: string } = {}) => {
        const req = { user: { userId: user, orgId: org }, params: extra.params ?? {}, query: extra.query ?? {}, body: extra.body ?? {}, headers: {}, context: {} } as never;
        const caller = { userId: user, orgId: org, teamIds: [] };
        setConversationContext(req, {
          caller,
          listAccess: own,
          accessibleProjectIds: [],
          ...(extra.grantId && { grant: { session: { _id: extra.grantId, orgId: org, userId: user } as never, role: 'owner', via: ['owner'] as never, caller } }),
        });
        return req;
      };
      const call = async (handler: (req: never, res: never, next: (e?: unknown) => void) => unknown, req: never) => {
        let body: any, status = 200, failed: unknown;
        const res = { status: (c: number) => ((status = c), res), json: (b: unknown) => ((body = b), res), send: (b: unknown) => ((body = b), res), setHeader: () => res } as never;
        await handler(req, res, (e?: unknown) => {
          failed = e;
        });
        if (failed) throw failed instanceof Error ? failed : new Error('the handler failed');
        return { status, body };
      };

      it('lists, renames, reads, archives, searches the archive and deletes a chat without Mongoose', async () => {
        const org = newId(), user = newId();
        await inOrg(org, async () => {
          const { conversation } = await firstTurn(org, user);
          const id = String(conversation._id);
          await firstTurn(org, newId());

          const listed = await call(getAllConversations as never, request(org, user));
          expect(listed.body.conversations.map((c: { _id: unknown }) => String(c._id))).to.deep.equal([id]);

          await call(updateTitle as never, request(org, user, { params: { conversationId: id }, body: { title: 'renamed' }, grantId: id }));
          const titles = await ConversationTitleService.batchTitles([id], { orgId: org, listScope: { access: own }, userId: user, accessibleProjectIds: [] });
          expect(titles.get(id)).to.include({ title: 'renamed' });

          const detail = await call(getConversationById(appConfig) as never, request(org, user, { params: { conversationId: id }, grantId: id }));
          expect(detail.body.conversation).to.include({ title: 'renamed' });

          await call(archiveConversation as never, request(org, user, { params: { conversationId: id }, grantId: id }));
          expect((await call(getAllConversations as never, request(org, user))).body.conversations).to.deep.equal([]);
          const archives = await call(listAllArchivesConversation(appConfig) as never, request(org, user));
          expect(archives.body.conversations.map((c: { _id: unknown }) => String(c._id))).to.deep.equal([id]);
          expect(await findSessionIdsMatchingContent(org, 'what is new', { ownerId: user, parts: [{ scope: { access: own }, archived: 'only' }] })).to.deep.equal([id]);
          const searched = await call(searchArchivedConversations(appConfig) as never, request(org, user, { query: { search: 'renamed' } }));
          expect(JSON.stringify(searched.body)).to.include(id);
          await call(unarchiveConversation as never, request(org, user, { params: { conversationId: id }, grantId: id }));

          // The artifact cleanup is the connectors service's, not a store's.
          const cleanup = sinon.stub(conversationArtifacts, 'deleteConversationArtifacts').resolves();
          try {
            await call(deleteConversationById(appConfig) as never, request(org, user, { params: { conversationId: id }, grantId: id }));
          } finally {
            cleanup.restore();
          }
          expect((await call(getAllConversations as never, request(org, user))).body.conversations).to.deep.equal([]);
        });
      });
    });
  });
}
