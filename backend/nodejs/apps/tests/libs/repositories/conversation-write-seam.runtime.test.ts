import { expect } from 'chai';
import sinon from 'sinon';
import type { Model } from 'mongoose';
import { ChatSession } from '../../../src/modules/enterprise_search/schema/chat.session.schema';
import { ChatSessionMessage } from '../../../src/modules/enterprise_search/schema/chat.session.message.schema';
import Citation from '../../../src/modules/enterprise_search/schema/citation.schema';
import { HarnessConversationWriter } from '../../../src/libs/repositories/agent-harness/conversation-writer/mongo';
import { HarnessHistorySource } from '../../../src/libs/repositories/agent-harness/history-source/mongo';
import {
  ConversationRepository,
  DurableRows,
  DurableRowsWrite,
  setConversationRepository,
} from '../../../src/libs/repositories/conversation';
import type { HarnessRun } from '../../../src/modules/agent-harness/domain/execution';

/**
 * At run time, the durable path's MongoDB writer and history source reach conversations only through
 * `ConversationRepository`: with every conversation model refusing to be called and the repository faked, each port
 * method completes, and its writes are the repository's. The static half is `conversation-write-seam.test.ts`.
 */

const ORG = '507f1f77bcf86cd799439011';
const SESSION = '507f1f77bcf86cd799439012';
const ACTOR = '507f191e810c19729de860ea';
const run = { runId: 'run-1', orgId: ORG, actorId: ACTOR, sessionId: SESSION } as HarnessRun;
const ref = { orgId: ORG, sessionId: SESSION };

const MODEL_CALLS = [
  'find',
  'findOne',
  'findById',
  'exists',
  'countDocuments',
  'aggregate',
  'create',
  'insertMany',
  'updateOne',
  'updateMany',
  'replaceOne',
  'findOneAndUpdate',
  'findOneAndDelete',
  'deleteOne',
  'deleteMany',
  'bulkWrite',
] as const;

/** Every conversation model call throws: a module that reaches one is past the repository. */
const refuseModels = (): void => {
  for (const model of [ChatSession, ChatSessionMessage, Citation] as unknown as Array<Model<unknown>>) {
    for (const call of MODEL_CALLS) {
      (sinon.stub(model, call as never) as sinon.SinonStub).throws(new Error(`${model.modelName}.${call} called past the repository`));
    }
    sinon.stub(model.prototype, 'save').throws(new Error(`${model.modelName}#save called past the repository`));
  }
};

const rows = [
  { _id: '507f1f77bcf86cd799439021', seq: 1, messageType: 'user_query', content: 'hi' },
  { _id: '507f1f77bcf86cd799439022', seq: 2, messageType: 'bot_response', content: 'hello' },
];

/** The repository the writer and source are given: it records what they asked it to write. */
const fakeRepository = () => {
  const writes: string[] = [];
  const repo = {
    appendDurableRows: async (_ref: unknown, given: DurableRows, write: DurableRowsWrite) => {
      writes.push('appendDurableRows');
      const messages = 'build' in given ? given.build(given.citations.map((c, i) => ({ ...c, _id: `c${String(i)}` }))) : given;
      write.ledgerAfter({ seq: 2, digest: 'd' }, 2, messages.map((m, i) => ({ ...m, seq: 3 + i })) as never);
      return messages.map((m, i) => ({ ...m, _id: `m${String(i)}`, seq: 3 + i }));
    },
    findMessage: async () => rows[1],
    findLive: async () => null,
    listMessages: async () => [...rows].reverse().map((dto) => ({ dto })),
    deleteMessages: async (ids: string[]) => {
      writes.push('deleteMessages');
      return ids.length;
    },
    findHarnessSession: async () => ({
      session: { _id: SESSION, userId: ACTOR, isDeleted: false, rev: 4 },
      sessionType: 'chat',
      nextSeq: 2,
      harnessVersion: 'durable-v1',
      harnessLedger: { seq: 2, digest: 'd' },
    }),
    setHarnessFields: async () => {
      writes.push('setHarnessFields');
      return true;
    },
  };
  setConversationRepository(repo as unknown as ConversationRepository);
  return writes;
};

describe('conversation write seam at run time: the durable MongoDB writer and history source', () => {
  afterEach(() => {
    sinon.restore();
    setConversationRepository();
  });

  it('complete every port method with the models refusing, their writes all the repository’s', async () => {
    refuseModels();
    const writes = fakeRepository();
    const writer = new HarnessConversationWriter();
    const tx = null as never;

    await writer.appendUserTurn(ref, { query: 'q', chatMode: 'quick', attachments: [] }, tx);
    expect(await writer.findAnswer(ref, rows[1]!._id, tx)).to.not.equal(null);
    expect(await writer.runSessionExists(run)).to.equal(true);
    expect(
      await writer.saveRunTranscript(
        run,
        { kind: 'answer', completion: { answer: 'a', citations: [{ content: 'x', chunkIndex: 0, citationType: 't', metadata: {} }] }, questions: [] } as never,
        tx,
      ),
    ).to.equal(true);
    expect(
      await writer.saveRunTranscript(run, { kind: 'failure', message: 'm', code: 'c' } as never, tx),
    ).to.equal(true);
    expect(await writer.saveCompletedConversation(run, { answer: 'b' }, tx)).to.equal(true);
    await writer.setConversationStatus(run, 'Complete', 1, tx);
    expect(await writer.retractLastAnswer(ref, rows[1]!._id, tx)).to.deep.include({ query: 'hi' });
    const history = await new HarnessHistorySource().read(ref, tx);
    expect(history.messages).to.have.length(2);

    expect(writes).to.deep.equal([
      'appendDurableRows',
      'appendDurableRows',
      'appendDurableRows',
      'appendDurableRows',
      'setHarnessFields',
      'deleteMessages',
    ]);
  });
});
