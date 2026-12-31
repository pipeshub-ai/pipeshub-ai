/**
 * PERF-B (QA22-F2) on a MongoDB replica set (run as execution-store.mongo.itest.ts
 * says): a run's history is kept beside its document, read back by the claim,
 * erased with the session and never collected while a run names it.
 */
import 'reflect-metadata';
import { expect } from 'chai';
import { sessionMessages } from './support/session-messages';
import mongoose, { Model } from 'mongoose';
// bson is the driver's own dependency (nested under mongodb), so EJSON comes through the driver, a direct dependency.
import { BSON } from 'mongodb';

const { EJSON } = BSON;
import { ChatSessionMessage } from '../../../src/modules/enterprise_search/schema/chat.session.message.schema';
import Citation from '../../../src/modules/enterprise_search/schema/citation.schema';
import { Conversation } from '../../../src/modules/enterprise_search/schema/conversation.schema';
import { AgentConversation } from '../../../src/modules/enterprise_search/schema/agent.conversation.schema';
import { formatPreviousConversations } from '../../../src/modules/enterprise_search/utils/utils';
import { harnessLedgerAfter } from '../../../src/libs/repositories/agent-harness/history-source/mongo';
import { getConversationRepository } from '../../../src/libs/repositories/conversation';
import { MongoTx } from '../../../src/libs/repositories/mongo';
import { IMessage } from '../../../src/modules/enterprise_search/types/conversation.interfaces';
import { HarnessRun } from '../../../src/modules/agent-harness/domain/execution';
import { RunAdmissionResult } from '../../../src/modules/agent-harness/domain/admission';
import { parseContentRef } from '../../../src/modules/agent-harness/domain/run-content';
import { RunHistoryRef } from '../../../src/modules/agent-harness/domain/run-history';
import { JournalPayloadMissingError } from '../../../src/modules/agent-harness/domain/errors';
import {
  AgentAdmissionQuotaModel,
  AgentAdmissionReceiptModel,
  AgentCommandReceiptModel,
  AgentRunModel,
} from '../../../src/libs/repositories/agent-harness/execution/schema/execution.schema';
import { AgentJournalPayloadModel } from '../../../src/libs/repositories/agent-harness/journal/schema/journal.schema';
import { AgentSessionErasureModel } from '../../../src/libs/repositories/agent-harness/session-erasure/schema/session-erasure.schema';
import {
  AgentWorkspaceKeyModel,
  AgentWorkspaceManifestModel,
  AgentWorkspaceWriterModel,
} from '../../../src/libs/repositories/agent-harness/workspace/schema/workspace.schema';
import { MongoRetentionStore } from '../../../src/libs/repositories/agent-harness/retention-store/mongo';
import { MongoPayloadStore } from '../../../src/libs/repositories/agent-harness/payload-store/mongo';
import { RunHistoryContent } from '../../../src/modules/agent-harness/application/run-history-content';
import {
  contractClock,
  ContractHarness,
  createContractHarness,
} from './support/execution-store-contract';
import {
  connectHarnessMongo,
  disconnectHarnessMongo,
  mongoBackend,
  MongoBackendOptions,
  registerHarnessModels,
  resetHarnessMongo,
} from './support/harness-mongo';
import { HARNESS_ENABLED } from './support/rollout';
import { workerEvent } from './support/journal-fixtures';
import { testCipher } from './support/data-protection';
import { WorkerFeatureAvailability } from '../../../src/modules/agent-harness/application/worker-feature-availability';
import type { WorkerFeature } from '../../../src/modules/agent-harness/contracts/generated/ext/pipeshub/enums';
import { LIVENESS_FEATURE } from '../../../src/modules/agent-harness/domain/worker-compat';
import { InMemoryWorkerFeatureSightings } from '../../../src/modules/agent-harness/adapters/in-memory-worker-feature-sightings';
import { enqueue, eraseFully, seed, world } from './support/session-erasure-world';
import { CHOICE_MADE, RECORD_CHOICE_QUESTION } from '../../../src/libs/utils/card-options-access';

registerHarnessModels([
  AgentSessionErasureModel,
  AgentWorkspaceManifestModel,
  AgentWorkspaceKeyModel,
  AgentWorkspaceWriterModel,
  Citation,
  Conversation,
  AgentConversation,
] as unknown as Array<Model<never>>);

const V2 = { ...HARNESS_ENABLED, harnessMajor: 2 as const };
const DAY = 86_400_000;
const CANARY = 'forty-two days of paid leave';

const ask = (query: string) => ({
  input: { query, recordIds: [], filters: {}, attachments: [], model: { chatMode: 'auto' } },
});

const bsonSize = (document: unknown): number =>
  mongoose.mongo.BSON.calculateObjectSize(document as Record<string, unknown>);

describe('PERF-B: a run history by reference on a MongoDB replica set', function () {
  this.timeout(180_000);
  before(connectHarnessMongo);
  after(disconnectHarnessMongo);
  beforeEach(resetHarnessMongo);

  const harness = (options: Omit<MongoBackendOptions, 'clock'> = {}): ContractHarness => {
    const clock = contractClock();
    const h = createContractHarness(mongoBackend({ ...options, clock }), clock);
    h.setRollout(V2);
    return h;
  };

  /** What the legacy stream would send Python as history for this conversation now. */
  const conversationHistory = async (sessionId: string) =>
    JSON.parse(JSON.stringify(formatPreviousConversations(await sessionMessages(sessionId)))) as Array<
      Record<string, unknown>
    >;

  /** The run claimed and completed with `reply`; returns its commit's receipt as stored. */
  const answer = async (h: ContractHarness, run: HarnessRun, reply: string) => {
    const claimed = await h.claim(run);
    return h.service.commit({
      commandId: `${run.runId}:answer`,
      orgId: run.orgId,
      runId: run.runId,
      workerId: 'worker-a',
      attemptId: 'attempt-worker-a',
      fence: claimed.fence,
      events: [
        workerEvent(
          'x.pipeshub.answer.finalized',
          { outcome: 'answered', answer: reply, partTexts: [reply], citations: [], confidence: null },
          { critical: false },
        ),
      ],
      legacyEvents: [],
      transition: { status: 'completed', outcome: 'answer' },
      outbox: [],
    });
  };

  /** A session with one answered turn, and its second turn admitted. */
  const followUp = async (h: ContractHarness, reply = CANARY) => {
    const first = await h.admit(ask('How much leave do I get?'));
    await answer(h, first.run, reply);
    const expected = await conversationHistory(first.sessionId);
    const second = await h.admit({ sessionId: first.sessionId, ...ask('And sick days?') });
    return { first, second, expected };
  };

  const stored = async (run: Pick<HarnessRun, 'orgId' | 'runId'>) =>
    (await AgentRunModel.findOne({ orgId: run.orgId, runId: run.runId }).lean()) as unknown as Record<string, unknown> & {
      input: (Record<string, unknown> & { historyRef?: RunHistoryRef }) | null;
    };
  /** Where the stored run names its history. */
  const named = async (run: Pick<HarnessRun, 'orgId' | 'runId'>): Promise<RunHistoryRef> =>
    (await stored(run)).input!.historyRef!;

  const partIds = (ref: RunHistoryRef): string[] =>
    ref.parts.map((part) => parseContentRef(part)!.storeRef.replace(/^mongo:/, ''));

  it('PERFB-1: the run, its admission receipt and the admission answer name the history and hold none of it', async () => {
    const h = harness({ historyPartBytes: 64 });
    const { second, expected } = await followUp(h);
    expect(JSON.stringify(expected)).to.include(CANARY);

    const document = await stored(second.run);
    const history = await named(second.run);
    expect(document.input).to.not.have.property('previousConversations');
    expect(document, 'named inside the input, where an older Node cannot overlook it').to.not.have.property('history');
    expect(history.turns).to.equal(expected.length);
    expect(history.parts.length).to.be.greaterThan(1);
    expect(EJSON.stringify(document)).to.not.include(CANARY);

    expect(second.run.input).to.not.have.property('previousConversations');
    expect(second.run.input, 'the reference never leaves the store').to.not.have.property('historyRef');
    const receipts = await AgentAdmissionReceiptModel.find({ 'result.run.runId': second.run.runId }).lean();
    expect(receipts).to.have.length(1);
    expect(EJSON.stringify(receipts)).to.not.include(CANARY);
    expect(JSON.stringify(await h.service.get(second.run.orgId, second.run.runId))).to.not.include(CANARY);

    const parts = await AgentJournalPayloadModel.find({ _id: { $in: partIds(history) } }).lean();
    expect(parts).to.have.length(history.parts.length);
    for (const part of parts) {
      expect(part.owner).to.deep.equal({ sessionId: second.sessionId, runId: second.run.runId });
      expect(part.referenced, 'marked in the admission transaction').to.equal(true);
      expect(EJSON.stringify(part), 'sealed').to.not.include(CANARY);
    }
  });

  it('PERFB-1: a first turn has no history to keep: nothing is stored for it', async () => {
    const h = harness();
    const first = await h.admit(ask('How much leave do I get?'));
    const document = await stored(first.run);
    expect(document.input).to.not.have.property('historyRef');
    expect(document.input!['previousConversations']).to.deep.equal([]);
    expect(await AgentJournalPayloadModel.countDocuments({ 'owner.runId': first.run.runId })).to.equal(0);
  });

  it('PERFB-2: the claim gives the worker the history admission read; renew and commit answers carry none', async () => {
    const h = harness({ historyPartBytes: 64 });
    const { second, expected } = await followUp(h);

    const claimed = await h.claim(second.run);
    expect(claimed.input?.previousConversations).to.deep.equal(expected);
    expect(Object.keys(claimed.input!.previousConversations![1]!)).to.deep.equal(Object.keys(expected[1]!));
    expect(claimed.input).to.not.have.property('historyRef');

    const renewed = await h.service.renew({
      orgId: claimed.orgId,
      runId: claimed.runId,
      workerId: 'worker-a',
      attemptId: 'attempt-worker-a',
      fence: claimed.fence,
      leaseDurationMs: 1_000,
    });
    expect(renewed.input).to.not.have.property('previousConversations');
    expect(renewed.input).to.not.have.property('historyRef');
    const receipt = await h.service.commit({
      commandId: `${claimed.runId}:step`,
      orgId: claimed.orgId,
      runId: claimed.runId,
      workerId: 'worker-a',
      attemptId: 'attempt-worker-a',
      fence: claimed.fence,
      events: [workerEvent('turn.started', { turn: 1 })],
      legacyEvents: [],
      outbox: [],
    });
    expect(JSON.stringify(receipt)).to.not.include(CANARY);
    expect(receipt.run.input).to.not.have.property('historyRef');
    expect((await h.service.get(claimed.orgId, claimed.runId))?.input).to.not.have.property('historyRef');
    expect(EJSON.stringify(await AgentCommandReceiptModel.find({ runId: claimed.runId }).lean())).to.not.include(CANARY);
  });

  it('PERFB-2: what a later turn changed in the conversation does not reach an earlier run: the history is the admission snapshot', async () => {
    const h = harness();
    const { second, expected } = await followUp(h);
    await ChatSessionMessage.updateMany({ sessionId: second.sessionId, messageType: 'bot_response' }, { $set: { content: 'edited later' } });

    const claimed = await h.claim(second.run);
    expect(claimed.input?.previousConversations).to.deep.equal(expected);
  });

  it('PERFB-3: a run document written before this change is claimed with the history its input holds', async () => {
    const h = harness();
    const { second, expected } = await followUp(h);
    const before = await named(second.run);
    // The document as the previous build wrote it: the history inline, no reference.
    await AgentRunModel.updateOne(
      { runId: second.run.runId },
      { $set: { 'input.previousConversations': expected }, $unset: { 'input.historyRef': '' } },
    );
    await AgentJournalPayloadModel.deleteMany({ _id: { $in: partIds(before) } });

    const claimed = await h.claim(second.run);
    expect(claimed.input?.previousConversations).to.deep.equal(expected);
  });

  it('PERFB-21: with writing switched off a turn is stored as releases before PERF-B stored it, and both forms are claimed in one session', async () => {
    const off = harness({ historyByReference: false });
    const { first, second, expected } = await followUp(off);
    const document = await stored(second.run);
    expect(document.input).to.not.have.property('historyRef');
    // GAPS2-1: in the run document, as before PERF-B, but sealed with the org's key.
    expect(document.input).to.not.have.property('previousConversations');
    expect(document.input).to.have.property('historySealed');
    expect(JSON.stringify(document)).to.not.include(CANARY);
    expect(JSON.stringify(await AgentAdmissionReceiptModel.find({}).lean()), 'nor its admission receipt').to.not.include(CANARY);
    expect(await AgentJournalPayloadModel.countDocuments({ 'owner.runId': second.run.runId })).to.equal(0);
    const claimed = await off.claim(second.run);
    expect(claimed.input?.previousConversations).to.deep.equal(expected);
    await off.service.commit({
      commandId: `${second.run.runId}:end`,
      orgId: second.run.orgId,
      runId: second.run.runId,
      workerId: 'worker-a',
      attemptId: 'attempt-worker-a',
      fence: claimed.fence,
      events: [],
      legacyEvents: [],
      transition: { status: 'failed', errorType: 'tool_failed' },
      outbox: [],
    });

    // Switched back on (as another Node of the deployment would be): the next turn is by reference, read by either.
    const clock = contractClock();
    const on = createContractHarness(mongoBackend({ clock }), clock);
    on.setRollout(V2);
    const third = await on.admit({ ...off.tenant, sessionId: first.sessionId, ...ask('And parental leave?') });
    expect((await stored(third.run)).input).to.have.property('historyRef');
    expect((await off.claim(third.run)).input?.previousConversations?.slice(0, expected.length)).to.deep.equal(expected);
  });

  it('PERFB-24: a turn with a history counts once against its user and its org, as a first turn does', async () => {
    const h = harness({ historyPartBytes: 64 });
    const windows = async () =>
      Object.fromEntries(
        (await AgentAdmissionQuotaModel.find({}).lean()).map((window) => [
          window._id.includes('"user"') ? 'user' : 'org',
          (window as unknown as { count: number }).count,
        ]),
      );
    const first = await h.admit(ask('How much leave do I get?'));
    await answer(h, first.run, CANARY);
    expect(await windows()).to.deep.equal({ org: 1, user: 1 });

    const second = await h.admit({ sessionId: first.sessionId, ...ask('And sick days?') });

    expect((await named(second.run)).parts.length, 'several parts stored and marked').to.be.greaterThan(1);
    expect(await windows(), 'one admission, however many operations its transaction made').to.deep.equal({ org: 2, user: 2 });
  });

  it('PERFB-4: a session whose history is past MongoDB 16 MB document limit admits a turn and its claim reads all of it', async () => {
    const h = harness();
    const first = await h.admit(ask('Start'));
    await answer(h, first.run, 'A short answer.');
    // Turns a long tool-heavy session leaves, written as the harness writes them (the ledger covers them).
    const megabyte = 'r'.repeat(1024 * 1024);
    const bulk = Array.from({ length: 18 }, (_unused, index) => [
      { messageType: 'user_query', content: `question ${String(index)}` },
      { messageType: 'bot_response', content: `answer ${String(index)} ${megabyte}`, citations: [] },
    ]).flat() as unknown as IMessage[];
    await getConversationRepository().appendDurableRows(
      { sessionId: first.sessionId, orgId: first.run.orgId },
      bulk as never,
      { ledgerAfter: harnessLedgerAfter },
      new MongoTx(),
    );
    const expected = await conversationHistory(first.sessionId);
    const size = Buffer.byteLength(JSON.stringify(expected));
    expect(size).to.be.greaterThan(16 * 1024 * 1024);

    const next = await h.admit({ sessionId: first.sessionId, ...ask('Go on') });

    expect(next.imported, 'nothing to import: the journal accounts for every turn').to.equal(undefined);
    const history = await named(next.run);
    expect(history).to.include({ size, turns: expected.length });
    expect(history.parts.length).to.be.greaterThan(4);
    expect(bsonSize(await stored(next.run))).to.be.lessThan(16 * 1024);
    const claimed = await h.claim(next.run);
    expect(claimed.input?.previousConversations).to.have.length(expected.length);
    expect(claimed.input?.previousConversations).to.deep.equal(expected);
  });

  it('PERFB-5: run documents and receipts do not grow with the session history', async () => {
    const sizes = async (reply: string) => {
      const h = harness();
      const { second } = await followUp(h, reply);
      const receipt = await answer(h, second.run, 'ok');
      expect(receipt.run.status).to.equal('completed');
      return {
        run: bsonSize(await stored(second.run)),
        admission: bsonSize(await AgentAdmissionReceiptModel.findOne({ 'result.run.runId': second.run.runId }).lean()),
        commit: bsonSize(await AgentCommandReceiptModel.findOne({ runId: second.run.runId }).lean()),
      };
    };
    const short = await sizes('A short answer.');
    await resetHarnessMongo();
    const long = await sizes('A long answer. '.repeat(40_000));

    // The reference's own digits (a size, a count) are all that may differ.
    for (const kind of ['run', 'admission', 'commit'] as const) {
      expect(Math.abs(long[kind] - short[kind]), `${kind} document`).to.be.lessThan(64);
    }
  });

  it('PERFB-6: erasing the session deletes the history and what named it', async () => {
    const w = world();
    const s = await seed(w, { running: true });
    const history = await named({ orgId: s.orgId, runId: s.liveRunId! });
    const ids = partIds(history);
    expect(ids.length).to.be.greaterThan(0);
    const reader = new RunHistoryContent(testCipher(), new MongoPayloadStore());
    const run = { orgId: s.orgId, sessionId: s.sessionId, runId: s.liveRunId! };
    expect(JSON.stringify(await reader.read(run, history))).to.include(s.canary);

    await enqueue(w, s);
    await eraseFully(w, s);

    expect(await AgentJournalPayloadModel.countDocuments({ _id: { $in: ids } })).to.equal(0);
    const erased = await stored({ orgId: s.orgId, runId: s.liveRunId! });
    expect(erased.input, 'the reference went with the input').to.equal(null);
    const subject = await w.harness.backend.executionStore.readClaimSubject(s.orgId, s.liveRunId!);
    expect(subject?.history).to.equal(null);
    const gone = await reader.read(run, history).then(
      () => null,
      (error: unknown) => error,
    );
    expect(gone).to.be.instanceOf(JournalPayloadMissingError);
  });

  it('PERFB-7: retention never collects a history a run names, while the run lives or after it ended', async () => {
    const h = harness();
    const { second, expected } = await followUp(h);
    const ids = partIds(await named(second.run));
    const retention = new MongoRetentionStore();
    const old = new Date(Date.now() - 2 * DAY);
    await AgentJournalPayloadModel.updateMany({ _id: { $in: ids } }, { $set: { createdAt: old } });

    await retention.collectPayloads(Date.now() - DAY, 1_000);
    expect(await AgentJournalPayloadModel.countDocuments({ _id: { $in: ids } }), 'the run is queued').to.equal(ids.length);

    await answer(h, second.run, 'ok');
    await retention.collectPayloads(Date.now() + DAY, 1_000);
    expect(await AgentJournalPayloadModel.countDocuments({ _id: { $in: ids } }), 'the run ended').to.equal(ids.length);

    // A third turn reads its own snapshot; the second run's is still whole.
    const third = await h.admit({ sessionId: second.sessionId, ...ask('And parental leave?') });
    const claimed = await h.claim(third.run);
    expect(claimed.input?.previousConversations?.slice(0, expected.length)).to.deep.equal(expected);
  });

  it('PERFB-7: an admission that aborts leaves no history behind', async () => {
    const h = harness();
    const { second } = await followUp(h);
    await answer(h, second.run, 'ok');
    const before = await AgentJournalPayloadModel.countDocuments({});
    // A run id already taken: the transaction stores the history, then fails on the run.
    const refused: RunAdmissionResult | Error = await h
      .admit({ sessionId: second.sessionId, ...ask('Again?') }, second.run.runId)
      .catch((error: Error) => error);

    expect(refused).to.be.instanceOf(Error);
    expect(await AgentJournalPayloadModel.countDocuments({})).to.equal(before);
  });

  describe('a durable reply to a question card', () => {
    const CARD = {
      name: 'ask_user_question',
      userIntent: 'pick the policy the question is about',
      questions: [{
        uuid: 'q-policy',
        question: 'Which policy do you mean?',
        options: [
          { id: 'opt_travel_policy', label: 'Travel policy', isUserInput: false },
          { id: 'opt_expense_policy', label: 'Expense policy', isUserInput: false },
        ],
        multiSelect: false,
      }],
      expiresAt: '2030-01-01T00:00:00.000Z',
    };
    // The text names one option and the ids another: the ids are what the run and the saved message get.
    const REPLY = 'User selections:\n1. "Which policy do you mean?" → Travel policy';

    const harness = (): ContractHarness => {
      const clock = contractClock();
      const h = createContractHarness(mongoBackend({ clock }), clock);
      h.setRollout(V2);
      const now = { now: () => Date.now() };
      const availability = new WorkerFeatureAvailability({ sightings: new InMemoryWorkerFeatureSightings(now), clock: now });
      h.setWorkerFeatures(availability);
      return Object.assign(h, { availability });
    };

    /** A durable turn that ends on the card, saved by the durable writer, then the reply admitted with `answers`. */
    const replied = async (
      answers: Array<{ questionUuid: string; optionIds: string[] }> | undefined,
      card: unknown = CARD,
      query = REPLY,
      /** What the live workers read: by default, a card reply's ids; `[LIVENESS_FEATURE]` alone is an older worker. */
      features: readonly WorkerFeature[] = ['card_answers'],
    ) => {
      const h = harness();
      await (h as ContractHarness & { availability: WorkerFeatureAvailability }).availability.observe(features);
      const first = await h.admit(ask('Which policy applies to travel?'));
      const claimed = await h.claim(first.run);
      await h.service.commit({
        commandId: `${first.run.runId}:answer`,
        orgId: first.run.orgId,
        runId: first.run.runId,
        workerId: 'worker-a',
        attemptId: 'attempt-worker-a',
        fence: claimed.fence,
        events: [
          workerEvent('x.pipeshub.question.asked', { callId: 'call-ask', status: 'success', toolData: card }),
          workerEvent('x.pipeshub.answer.finalized', { outcome: 'answered', answer: 'Which policy do you mean?', partTexts: ['Which policy do you mean?'], citations: [], confidence: null }, { critical: false }),
        ],
        legacyEvents: [],
        transition: { status: 'completed', outcome: 'answer' },
        outbox: [],
      });
      const second = await h.admit({
        sessionId: first.sessionId,
        input: { ...ask(query).input, ...(answers !== undefined ? { cardAnswers: answers } : {}) },
      });
      const messages = await sessionMessages(first.sessionId);
      const claimedReply = await h.claim(second.run);
      const answerReply = () =>
        h.service.commit({
          commandId: `${second.run.runId}:answer`,
          orgId: second.run.orgId,
          runId: second.run.runId,
          workerId: 'worker-a',
          attemptId: 'attempt-worker-a',
          fence: claimedReply.fence,
          events: [workerEvent('x.pipeshub.answer.finalized', { outcome: 'answered', answer: 'Here it is.', partTexts: ['Here it is.'], citations: [], confidence: null }, { critical: false })],
          legacyEvents: [],
          transition: { status: 'completed', outcome: 'answer' },
          outbox: [],
        });
      /** The reply's run answers, and the person sends `next`: the claim of that later run. */
      const admitNext = async (next: string) => {
        await answerReply();
        const third = await h.admit({ sessionId: first.sessionId, ...ask(next) });
        return await h.claim(third.run);
      };
      /** The reply's run answers, and the person regenerates that answer, the browser sending `sent` beside it. */
      const regenerate = async (sent?: Array<{ questionUuid: string; optionIds: string[] }>) => {
        await answerReply();
        const last = (await sessionMessages(first.sessionId)).filter((m) => m.messageType === 'bot_response').at(-1);
        const again = await h.admit({
          sessionId: first.sessionId,
          regenerate: { messageId: String(last?._id) },
          input: { ...ask('something the browser made up').input, ...(sent !== undefined ? { cardAnswers: sent } : {}) },
        });
        return await h.claim(again.run);
      };
      return {
        messages,
        reply: messages.filter((m) => m.messageType === 'user_query').at(-1),
        input: claimedReply.input,
        session: { admitNext, regenerate },
      };
    };

    it('the run gets the checked ids and the reply\'s saved message keeps them, text disagreeing', async () => {
      const ids = [{ questionUuid: 'q-policy', optionIds: ['opt_expense_policy'] }];
      const { messages, reply, input } = await replied(ids);
      // The card turn's answer carries the card, which is what the reply is checked against.
      const answer = messages.find((m) => m.messageType === 'bot_response');
      expect(answer?.tools?.map((t: { toolResult: unknown }) => t.toolResult)).to.deep.equal([CARD]);
      expect(reply?.content).to.equal(REPLY);
      expect(reply?.answers).to.deep.equal(ids);
      expect(input?.cardAnswers).to.deep.equal(ids);
    });

    describe('typed rather than tapped', () => {
      it('while the card is open, the text answers it, and the saved message keeps that', async () => {
        const { reply } = await replied(undefined, CARD, 'the travel one');
        expect(reply?.openCardReply).to.equal(true);
      });

      it('once the card has expired, the text is a request of its own, and every later run reads it so', async () => {
        // Before the harness clock's start (`START`), so expired when the reply is admitted.
        const expired = { ...CARD, expiresAt: '1970-01-01T00:00:00.000Z' };
        const { reply, session } = await replied(undefined, expired, 'Summarise the expense policy');
        expect(reply?.openCardReply).to.equal(false);
        const later = await session.admitNext('And the travel one?');
        const typed = (later.input?.previousConversations ?? []).find(
          (turn: Record<string, unknown>) => turn['content'] === 'Summarise the expense policy',
        );
        expect(typed).to.include({ role: 'user_query', openCardReply: false });
      });

      it('a tapped reply is not decided: its ids say what it answers', async () => {
        const { reply } = await replied([{ questionUuid: 'q-policy', optionIds: ['opt_expense_policy'] }]);
        expect(reply).to.not.have.property('openCardReply');
      });
    });

    describe('on a card of records', () => {
      const RECORD_CARD = {
        name: 'ask_user_question',
        questions: [{
          uuid: 'q-pick',
          question: RECORD_CHOICE_QUESTION,
          multiSelect: false,
          options: [
            { id: 'rec-a1', label: 'Option 1', recordId: 'rec-a1' },
            { id: 'rec-a2', label: 'Option 2', recordId: 'rec-a2' },
          ],
        }],
        expiresAt: '2030-01-01T00:00:00.000Z',
      };
      const PICKED = `User selections:\n1. "${RECORD_CHOICE_QUESTION}" → Option 2`;

      it('the pick reaches the run and the saved reply as its id, and is stored by its number', async () => {
        const ids = [{ questionUuid: 'q-pick', optionIds: ['rec-a2'] }];
        const { reply, input } = await replied(ids, RECORD_CARD);
        expect(reply?.answers).to.deep.equal(ids);
        expect(reply?.content).to.equal(PICKED);
        expect(input?.cardAnswers).to.deep.equal(ids);
        expect(input?.query).to.equal(PICKED);
        // The run's own history still names no option of a record.
        expect(JSON.stringify(input?.previousConversations ?? [])).to.not.include('rec-a2');
      });

      it('with no worker that reads ids, the run gets none, and the reply still says the pick and keeps its id', async () => {
        const ids = [{ questionUuid: 'q-pick', optionIds: ['rec-a2'] }];
        const { reply, input } = await replied(ids, RECORD_CARD, REPLY, [LIVENESS_FEATURE]);
        expect(input).to.not.have.property('cardAnswers');
        expect(input?.query).to.equal(PICKED);
        expect(reply?.content).to.equal(PICKED);
        expect(reply?.answers).to.deep.equal(ids);
      });

      it('with no worker that reads ids, an id the card did not offer is kept nowhere', async () => {
        const { reply, input } = await replied([{ questionUuid: 'q-pick', optionIds: ['rec-other'] }], RECORD_CARD, REPLY, [LIVENESS_FEATURE]);
        expect(input).to.not.have.property('cardAnswers');
        expect(reply?.answers).to.equal(undefined);
        expect(reply?.content).to.equal(`User selections:\n1. "${RECORD_CHOICE_QUESTION}" → ${CHOICE_MADE}`);
      });

      it('a regenerate of the pick\'s answer asks again with the stored ids, never the browser\'s', async () => {
        const ids = [{ questionUuid: 'q-pick', optionIds: ['rec-a2'] }];
        const { session } = await replied(ids, RECORD_CARD);
        const again = await session.regenerate([{ questionUuid: 'q-pick', optionIds: ['rec-a1'] }]);
        expect(again.input?.cardAnswers).to.deep.equal(ids);
        expect(again.input?.query).to.equal(PICKED);
      });

      it('an id the card did not offer is refused: no ids anywhere, and the reply says only that a choice was made', async () => {
        const { reply, input } = await replied([{ questionUuid: 'q-pick', optionIds: ['rec-other'] }], RECORD_CARD);
        expect(reply?.answers).to.equal(undefined);
        expect(input).to.not.have.property('cardAnswers');
        expect(reply?.content).to.equal(`User selections:\n1. "${RECORD_CHOICE_QUESTION}" → ${CHOICE_MADE}`);
      });
    });

    it('ids the card did not ask reach neither the run nor the saved message', async () => {
      for (const forged of [
        [{ questionUuid: 'q-policy', optionIds: ['opt_made_up'] }],
        [{ questionUuid: 'q-other', optionIds: ['opt_expense_policy'] }],
      ]) {
        const { reply, input } = await replied(forged);
        expect(reply?.answers, JSON.stringify(forged)).to.equal(undefined);
        expect(input, JSON.stringify(forged)).to.not.have.property('cardAnswers');
      }
    });
  });
});
