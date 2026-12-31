/** The messages added to an answer that is generated again, as they are queued on its new run. */
import 'reflect-metadata';
import { expect } from 'chai';
import mongoose from 'mongoose';
import sinon from 'sinon';
import { AdmissionQuotaHold } from '../../../src/libs/repositories/agent-harness/admission-quota-ledger/hold';
import { HarnessConversationWriter } from '../../../src/libs/repositories/agent-harness/conversation-writer/mongo';
import { PgHarnessConversationWriter } from '../../../src/libs/repositories/agent-harness/conversation-writer/pg';
import { AgentAdmissionReceiptModel, AgentRunModel } from '../../../src/libs/repositories/agent-harness/execution/schema/execution.schema';
import { MongoRunAdmissionStore } from '../../../src/libs/repositories/agent-harness/run-admission-store/mongo';
import { PgRunAdmissionStore } from '../../../src/libs/repositories/agent-harness/run-admission-store/pg';
import { setConversationRepository, type ConversationRepository } from '../../../src/libs/repositories/conversation';
import { BadRequestError } from '../../../src/libs/errors/http.errors';
import { HarnessNotFoundError } from '../../../src/modules/agent-harness/domain/errors';
import { queuedAgain } from '../../../src/modules/agent-harness/domain/steering';
import { inlineContent } from '../../../src/modules/agent-harness/projection/timeline';

const run = { actorId: 'user-a', requires: { schemaVersion: 1, foldVersion: 5, features: ['run_gates'] } } as never;

describe('Messages added to an answer that is generated again', () => {
  it('wait on the new run in their order, numbered from one, as sent by the person it runs for', () => {
    const file = { recordId: 'rec-1', recordName: 'policy.pdf', other: 'left out' };
    const again = queuedAgain(run, [
      { query: 'And for contractors?', attachments: [] },
      { query: 'And in this file?', attachments: [file] },
    ]);
    expect([again.fields.inputSeq, again.fields.pendingInputs]).to.deep.equal([2, [1, 2]]);
    expect(
      again.events.map((e) => [e.type, e.data?.['messageSeq'], inlineContent(e.data?.['textRef']), e.data?.['attachments']]),
    ).to.deep.equal([
      ['input.queued', 1, 'And for contractors?', undefined],
      ['input.queued', 2, 'And in this file?', [{ recordId: 'rec-1', recordName: 'policy.pdf' }]],
    ]);
    expect(JSON.stringify(again.events.map((e) => e.data?.['by']))).to.contain('user-a');
  });

  it('only a worker that reads them may take the run; what it needed before stays', () => {
    const plain = queuedAgain(run, [{ query: 'q', attachments: [] }]);
    expect(plain.fields.requires).to.deep.include({ schemaVersion: 1, foldVersion: 5 });
    expect(plain.fields.requires?.features).to.have.members(['run_gates', 'steering', 'steering_by']);
    const withFile = queuedAgain(run, [
      { query: 'q', attachments: [] },
      { query: 'q', attachments: [{ recordId: 'rec-1' }] },
    ]);
    expect(withFile.features).to.have.members(['steering', 'steering_by', 'steering_references']);
    expect(withFile.fields.requires?.features).to.include('steering_references');
  });

  it('none: the run is as it was', () => {
    expect(queuedAgain(run, [])).to.deep.equal({ fields: {}, events: [], features: [] });
  });
});

const ORG = 'a'.repeat(24);
const SESSION = 'b'.repeat(24);
const OWNER = 'c'.repeat(24);
const WRITER = 'd'.repeat(24);
const ANSWER = 'e'.repeat(24);
/** What an admission reads next, once the answer may be generated again. */
const ALLOWED = new Error('went on to the active run');

/** The chat's rows: a question and its answer, by whom each names. */
const chat = (names: { question?: string; answer?: string }, added: boolean, addedBy?: string): void => {
  const by = (senderId?: string) => (senderId !== undefined ? { senderId } : {});
  const question = { _id: 'f'.repeat(24), seq: 1, messageType: 'user_query', content: 'q', ...by(names.question) };
  const answer = {
    _id: ANSWER,
    seq: 2,
    messageType: 'bot_response',
    content: 'a',
    parts: added ? [{ type: 'user_input', content: 'And for contractors?', messageSeq: 1, ...(addedBy !== undefined && { askedBy: addedBy }) }] : [],
    ...by(names.answer),
  };
  setConversationRepository({
    findLive: async () => null,
    findMessage: async (sessionId: string, orgId: string, id: string) =>
      sessionId === SESSION && orgId === ORG && id === ANSWER ? answer : null,
    listMessages: async (sessionId: string, q: { orgId: string; maxSeq?: number }) =>
      sessionId === SESSION && q.orgId === ORG && q.maxSeq === 1 ? [{ dto: question }] : [],
  } as unknown as ConversationRepository);
};

const command = (actorId: string, harnessMajor: 1 | 2) => ({
  orgId: ORG,
  actorId,
  sessionId: SESSION,
  idempotencyKey: 'k',
  payloadHash: 'p',
  harnessMajor,
  regenerate: { messageId: ANSWER },
  input: { query: 'q', model: { chatMode: 'auto' } },
  absoluteDeadlineAt: 10_000,
  ...(actorId !== OWNER ? { asCollaborator: true } : {}),
});
const sessions = { bindDurableSession: async () => ({ ownerId: OWNER, accounted: {} }) };

/** Each store's admission up to the active run, over a database that holds nothing else. */
const stores: Record<string, (asked: ReturnType<typeof command>) => Promise<unknown>> = {
  mongo: async (asked) => {
    const none = { session: () => ({ lean: async () => null }) };
    sinon.stub(mongoose, 'startSession').resolves({
      withTransaction: async (work: () => Promise<void>) => work(),
      endSession: async () => undefined,
    } as never);
    sinon.stub(AdmissionQuotaHold.prototype, 'reserve').resolves();
    (sinon.stub(MongoRunAdmissionStore.prototype, 'settleQuotas' as never) as sinon.SinonStub).resolves();
    sinon.stub(AgentAdmissionReceiptModel, 'findOne').returns(none as never);
    sinon.stub(AgentRunModel, 'findOne').throws(ALLOWED);
    const store = new MongoRunAdmissionStore({
      sessions,
      conversations: new HarnessConversationWriter(),
      time: { read: async () => 5_000 },
      transactionsAvailable: true,
    } as never);
    return store.admit(asked as never, 5_000);
  },
  postgres: async (asked) => {
    const store = new PgRunAdmissionStore({ sessions, conversations: new PgHarnessConversationWriter() } as never);
    const inside = store as unknown as Record<string, (...args: unknown[]) => Promise<unknown>>;
    inside['receipt'] = async () => null;
    inside['activeRun'] = async () => {
      throw ALLOWED;
    };
    const at = { scopeKey: 's', sessionId: SESSION, now: 5_000, absoluteDeadlineAt: 10_000 };
    return inside['attempt']!(asked, at, {}, {}, {});
  },
};

describe('Who may generate an answer again, asked before anything is removed', () => {
  afterEach(() => {
    sinon.restore();
    setConversationRepository();
  });

  for (const [name, admit] of Object.entries(stores)) {
    const outcome = async (actorId: string, harnessMajor: 1 | 2 = 2) =>
      admit(command(actorId, harnessMajor)).catch((error: unknown) => error);
    const refused = async (work: Promise<unknown>, why: string): Promise<void> => {
      const error = await work;
      expect(error).to.be.instanceOf(BadRequestError);
      expect((error as Error).message).to.match(new RegExp(`^${why}`));
    };

    it(`${name}: someone the chat is shared with, only an answer they asked for`, async () => {
      chat({}, false);
      expect(await outcome(WRITER)).to.be.instanceOf(HarnessNotFoundError);
      sinon.restore();
      chat({ question: WRITER, answer: WRITER }, true);
      expect(await outcome(WRITER)).to.equal(ALLOWED);
    });

    it(`${name}: an answer that names nobody is whose question it answers`, async () => {
      chat({ question: WRITER }, true);
      expect(await outcome(WRITER)).to.equal(ALLOWED);
      sinon.restore();
      await refused(outcome(OWNER), 'Someone else added messages');
    });

    it(`${name}: the owner, anyone's, but not with messages someone else added`, async () => {
      chat({ question: WRITER, answer: WRITER }, false);
      expect(await outcome(OWNER)).to.equal(ALLOWED);
      sinon.restore();
      chat({ question: WRITER, answer: WRITER }, true);
      await refused(outcome(OWNER), 'Someone else added messages');
      sinon.restore();
      chat({}, true);
      expect(await outcome(OWNER)).to.equal(ALLOWED);
    });

    it(`${name}: a copied answer whose messages name another person is not generated again, one that names nobody else is`, async () => {
      chat({}, true, WRITER);
      await refused(outcome(OWNER), 'Someone else added messages');
      sinon.restore();
      chat({}, true, OWNER);
      expect(await outcome(OWNER)).to.equal(ALLOWED);
    });

    it(`${name}: a run that cannot be given added messages is refused, one without any is not`, async () => {
      chat({}, true);
      await refused(outcome(OWNER, 1), 'You added messages');
      sinon.restore();
      chat({}, false);
      expect(await outcome(OWNER, 1)).to.equal(ALLOWED);
    });
  }
});
