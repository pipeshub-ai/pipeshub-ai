/**
 * A run whose host pinned its earlier turns, as admission on a MongoDB replica set stores it: Ada's first turn
 * searched and her answer cited a public result beside a private one; Ben writes in the chat. When a host pins Ben's
 * earlier turns, his run carries exactly those, in place of the history the session would give, requires a worker
 * that reads them (`pinned_history`) and not the answers-only cut, and its spec says so. Its answer is marked as given
 * earlier results only when the pinned turns give them, and his personal memories stay out. The session's journal
 * still imports what it holds. The fields the host stores on the turn's rows go on its question at admission, and are
 * kept with the run (`turnRows`) for its answer, which carries them.
 *
 * Needs a MongoDB replica set (transactions) and a Redis, as `npm run test:itest` requires for every itest:
 * `MONGO_IT_URI` (a replica-set URI, e.g. `mongodb://127.0.0.1:27017/itest?replicaSet=rs0&directConnection=true`) and
 * `REDIS_IT_URL` (e.g. `redis://127.0.0.1:6379`). Run from `backend/nodejs/apps`:
 *   MONGO_IT_URI=... REDIS_IT_URL=... npx cross-env TS_NODE_PROJECT=tsconfig.test.json REPLICA_SET_AVAILABLE=true \
 *     AGENT_HARNESS_WORKER_ENABLED=true mocha --no-config --require reflect-metadata --require ts-node/register \
 *     --require ./tests/helpers/require-itest-stores.ts --require ./tests/helpers/harness-switch-env-global.ts \
 *     --extension ts --exit --timeout 120000 tests/modules/agent-harness/pinned-history.mongo.itest.ts
 */
import 'reflect-metadata';
import { expect } from 'chai';
import { randomUUID } from 'crypto';
import { Types } from 'mongoose';
import { ChatSessionMessage } from '../../../src/modules/enterprise_search/schema/chat.session.message.schema';
import { RunAdmissionService } from '../../../src/modules/agent-harness/application/run-admission-service';
import { HarnessRun, TurnRowFields } from '../../../src/modules/agent-harness/domain/execution';
import { AgentRunModel } from '../../../src/libs/repositories/agent-harness/execution/schema/execution.schema';
import {
  ANSWERS_ONLY_HISTORY_FEATURE,
  PINNED_HISTORY_FEATURE,
} from '../../../src/modules/agent-harness/domain/run-spec';
import type { SenderHistoryCheck } from '../../../src/modules/agent-harness/application/sender-history';
import { HarnessConflictError, HistoryUncheckedError } from '../../../src/modules/agent-harness/domain/errors';
import { CollaboratorBackend } from './support/collaborator-turns-contract';
import { admittedHistory, contractClock, createContractHarness } from './support/execution-store-contract';
import { connectHarnessMongo, disconnectHarnessMongo, resetHarnessMongo } from './support/harness-mongo';
import { fixedRollout, HARNESS_ENABLED } from './support/rollout';
import { agentDefinition, grantingAccess } from './support/agent-definition';
import { testModelAccess } from './support/model-access';
import { workerEvent } from './support/journal-fixtures';
import { mongoCollaboratorBackend, shareConversation } from './support/collaborator-mongo';

const PRIVATE = 'Alpha budget 4.2M, the board has not seen it';
const PUBLIC = 'The public Charlie plan lists three themes.';
const FIRST = 'what do our plans say?';
const PINNED = [
  { role: 'user_query', content: FIRST },
  { role: 'bot_response', content: PUBLIC, _ref: 'row-2', _ver: 'v1' },
];

describe('a run whose host pinned its earlier turns, as admission on a MongoDB replica set stores it', function () {
  this.timeout(60_000);
  before(connectHarnessMongo);
  after(disconnectHarnessMongo);

  const V2 = { ...HARNESS_ENABLED, harnessMajor: 2 as const };
  let clock: ReturnType<typeof contractClock>;
  let backend: CollaboratorBackend;
  let orgId: string;
  let ada: string;
  let ben: string;

  let senderHistory: SenderHistoryCheck | undefined;

  const admission = (): RunAdmissionService =>
    new RunAdmissionService({
      senderHistory: () => senderHistory,
      store: backend.admissionStore,
      rollout: fixedRollout(() => V2),
      clock,
      agentAccess: grantingAccess((agentKey) => agentDefinition({ agentKey })),
      modelAccess: testModelAccess(),
      roles: backend.roles,
      collaboratorTurns: { enabled: async () => true },
    });

  const send = async (
    actorId: string,
    sessionId: string | undefined,
    query: string,
    pinnedHistory?: Array<Record<string, unknown>>,
    turnRows?: TurnRowFields,
  ) => {
    const outcome = await admission().submit({
      orgId,
      actorId,
      ...(sessionId !== undefined ? { sessionId } : {}),
      idempotencyKey: randomUUID(),
      deadlineMs: 9_000,
      input: { query, recordIds: [], filters: {}, attachments: [], model: { chatMode: 'auto' } },
      ...(pinnedHistory !== undefined ? { pinnedHistory } : {}),
      ...(turnRows !== undefined ? { turnRows } : {}),
    });
    if (outcome.route !== 'durable') expect.fail('expected durable');
    return outcome.admission;
  };

  const claim = async (run: HarnessRun) => {
    const claimed = await createContractHarness(backend, clock).claim(run, `worker-${run.runId}`);
    const subject = await backend.executionStore.readClaimSubject(orgId, run.runId);
    const ext = subject?.pinned?.spec?.extensions?.['x.pipeshub'] as Record<string, unknown> | undefined;
    if (ext === undefined) expect.fail('the claim pinned no spec');
    return { claimed, ext, features: claimed.requires?.features ?? [] };
  };

  const answer = async (run: HarnessRun, text: string): Promise<void> => {
    const { claimed } = await claim(run);
    await createContractHarness(backend, clock).service.commit({
      commandId: `complete-${run.runId}`,
      orgId: run.orgId,
      runId: run.runId,
      workerId: `worker-${run.runId}`,
      attemptId: `attempt-worker-${run.runId}`,
      fence: claimed.fence,
      events: [
        workerEvent(
          'x.pipeshub.answer.finalized',
          { outcome: 'answered', answer: text, partTexts: [text], citations: [], confidence: null },
          { critical: false },
        ),
      ],
      legacyEvents: [],
      transition: { status: 'completed', outcome: 'answer' },
      outbox: [],
    });
  };

  /** Ada's first turn, answered, with the search under her answer as the chat keeps a turn's steps. */
  const adaSearched = async (): Promise<string> => {
    const first = await send(ada, undefined, FIRST);
    await answer(first.run, PUBLIC);
    await ChatSessionMessage.updateOne(
      { sessionId: first.sessionId, messageType: 'bot_response' },
      {
        $set: {
          // It says what it read: the results of one that can't are never given again.
          sourcesRead: { recordIds: ['alpha'], complete: true },
          parts: [
            {
              type: 'tool_call',
              toolCallId: 'c1',
              toolName: 'search',
              status: 'completed',
              resultPreview: `Alpha: ${PRIVATE}.`,
              resultSummary: `1 result: Alpha (${PRIVATE})`,
            },
            { type: 'text', content: PUBLIC },
          ],
        },
      },
    );
    return first.sessionId;
  };

  beforeEach(async () => {
    senderHistory = undefined;
    await resetHarnessMongo();
    clock = contractClock();
    backend = mongoCollaboratorBackend(clock);
    orgId = new Types.ObjectId().toString();
    ada = new Types.ObjectId().toString();
    ben = new Types.ObjectId().toString();
  });

  it("Ben's run carries exactly the pinned turns, requires pinned_history and not answers-only, and its spec pins it", async () => {
    const sessionId = await adaSearched();
    await shareConversation(sessionId, ben, 'write');
    const second = await send(ben, sessionId, 'and the budget?', PINNED);
    expect(await admittedHistory(backend, second.run)).to.deep.equal(PINNED);
    const { ext, features } = await claim(second.run);
    expect(features).to.include(PINNED_HISTORY_FEATURE);
    expect(features).to.not.include(ANSWERS_ONLY_HISTORY_FEATURE);
    expect(ext['history']).to.deep.equal({ earlierTurns: 'pinned' });
    expect(second.run).to.not.have.property('earlierResults');
  });

  it('a chat nobody else reads: the owner\'s pinned run is never marked as given earlier results', async () => {
    const sessionId = await adaSearched();
    const unpinned = await send(ada, sessionId, 'one');
    expect(unpinned.run.earlierResults, 'the session would give the search').to.equal(true);
    await answer(unpinned.run, 'two');
    const pinned = await send(ada, sessionId, 'three', PINNED);
    expect(pinned.run).to.not.have.property('earlierResults');
    expect(JSON.stringify(await admittedHistory(backend, pinned.run))).to.not.include(PRIVATE);
    // Personal memories stay out of a pinned run, as in a chat others read.
    const { ext } = await claim(pinned.run);
    const memory = ext['memory'] as { recalled?: unknown[]; writeScopes?: string[] } | undefined;
    expect(memory?.writeScopes ?? []).to.not.include('user');
  });

  it('an answer written after the check of the history is checked before the run is given it', async () => {
    const given = { recordIds: ['alpha'], complete: true };
    const sessionId = await adaSearched();
    // The first check read the chat before the answer was there.
    let asked = 0;
    senderHistory = async () => {
      asked += 1;
      return asked === 1 ? { given: { recordIds: [], complete: true }, through: 0 } : { withheld: { turns: PINNED, key: 'k' }, given, through: 2 };
    };
    const { run } = await send(ada, sessionId, 'and now?');
    expect(asked).to.equal(2);
    expect(await admittedHistory(backend, run)).to.deep.equal(PINNED);
    expect((await AgentRunModel.findOne({ orgId, runId: run.runId }).lean())?.sourcesGiven).to.deep.equal(given);
    expect(await AgentRunModel.countDocuments({ orgId })).to.equal(2);

    // Never checked: nothing is written.
    const other = await adaSearched();
    senderHistory = async () => ({ given, through: 0 });
    let refused: unknown;
    await send(ada, other, 'and now?').catch((error: unknown) => {
      refused = error;
    });
    expect(refused).to.be.instanceOf(HistoryUncheckedError);
    expect(await AgentRunModel.countDocuments({ orgId })).to.equal(3);
  });

  it('a pinned turn is refused while a run is active, never steered into it or queued behind it', async () => {
    const sessionId = await adaSearched();
    await shareConversation(sessionId, ben, 'write');
    await send(ada, sessionId, 'a long question');
    let refused: unknown;
    try {
      await send(ben, sessionId, 'and mine?', PINNED);
    } catch (error) {
      refused = error;
    }
    expect(refused).to.be.instanceOf(HarnessConflictError);
    expect(refused).to.have.property('code', 'RUN_ACTIVE');
  });

  describe("the host's fields on the turn's rows", () => {
    let host: string;
    let rows: TurnRowFields;
    beforeEach(() => {
      host = new Types.ObjectId().toString();
      rows = {
        question: { authorUserId: host },
        answer: { requestedBy: host },
        basis: { readers: [ada, ben] },
      };
    });

    const storedRun = async (runId: string) =>
      (await AgentRunModel.findOne({ orgId, runId }).lean()) as unknown as (HarnessRun & Record<string, unknown>) | null;

    it("a pinned turn's question carries the host's fields, and its run keeps them for its answer", async () => {
      const sessionId = await adaSearched();
      await shareConversation(sessionId, ben, 'write');
      const second = await send(ben, sessionId, 'and the budget?', PINNED, rows);
      expect(second.run.turnRows).to.deep.equal({ answer: rows.answer, basis: rows.basis });
      expect((await storedRun(second.run.runId))?.turnRows).to.deep.equal({ answer: rows.answer, basis: rows.basis });
      const question = await ChatSessionMessage.findById(second.run.userMessageKey).lean();
      expect(question?.messageType).to.equal('user_query');
      expect(question?.content).to.equal('and the budget?');
      expect(String(question?.authorUserId)).to.equal(host);
      expect(String(question?.senderId)).to.equal(ben);
      // The run that answers it, as the classic loop names it on a question.
      expect(question?.runId).to.equal(second.run.runId);
    });

    it("its answer carries the host's fields, the question it answers and its run", async () => {
      const sessionId = await adaSearched();
      const pinned = await send(ada, sessionId, 'three', PINNED, rows);
      await answer(pinned.run, 'four');
      const stored = await ChatSessionMessage.findOne({ sessionId, messageType: 'bot_response', runId: pinned.run.runId }).lean();
      expect(stored?.content).to.equal('four');
      expect(String(stored?.requestedBy)).to.equal(host);
      expect(String(stored?.inReplyTo)).to.equal(pinned.run.userMessageKey);
    });

    it("an unpinned turn's fields are never stored: not on its question, its run or its answer", async () => {
      const sessionId = await adaSearched();
      const unpinned = await send(ada, sessionId, 'one', undefined, rows);
      expect(unpinned.run).to.not.have.property('turnRows');
      expect(await storedRun(unpinned.run.runId)).to.not.have.property('turnRows');
      const question = await ChatSessionMessage.findById(unpinned.run.userMessageKey).lean();
      expect(question).to.not.have.property('authorUserId');
      expect(question).to.not.have.property('runId');
      await answer(unpinned.run, 'two');
      const stored = await ChatSessionMessage.findOne({ sessionId, runId: unpinned.run.runId }).lean();
      expect(stored).to.not.have.property('requestedBy');
      expect(stored).to.not.have.property('inReplyTo');
    });

    it("a new conversation's first pinned turn carries exactly the pinned turns, and its question names its run without host fields", async () => {
      const first = await send(ben, undefined, 'and the budget?', PINNED, { answer: rows.answer });
      expect(first.run.requires?.features).to.include(PINNED_HISTORY_FEATURE);
      expect(await admittedHistory(backend, first.run)).to.deep.equal(PINNED);
      const question = await ChatSessionMessage.findById(first.run.userMessageKey).lean();
      expect(question?.runId).to.equal(first.run.runId);
    });

    it('a pinned turn with fields for its question only: its run keeps none', async () => {
      const sessionId = await adaSearched();
      const pinned = await send(ada, sessionId, 'three', PINNED, { question: { authorUserId: host } });
      expect(pinned.run).to.not.have.property('turnRows');
      expect(await storedRun(pinned.run.runId)).to.not.have.property('turnRows');
      expect(String((await ChatSessionMessage.findById(pinned.run.userMessageKey).lean())?.authorUserId)).to.equal(host);
    });
  });

  it('a pinned run whose pinned turns give earlier tool results is marked so; one whose turns give none is not', async () => {
    const sessionId = await adaSearched();
    const [question, reply] = PINNED as unknown as [Record<string, unknown>, Record<string, unknown>];
    const withResults = [question, { ...reply, tool_results: [{ tool_name: 'search', result: 'Charlie: three themes' }] }];
    const given = await send(ada, sessionId, 'three', withResults);
    expect(given.run.earlierResults).to.equal(true);
    await answer(given.run, 'four');
    const asked = [question, { ...reply, tool_results: [{ tool_name: 'ask_user_question', result: 'Q3' }] }];
    const answeredOnly = await send(ada, sessionId, 'five', asked);
    expect(answeredOnly.run).to.not.have.property('earlierResults');
  });
});
