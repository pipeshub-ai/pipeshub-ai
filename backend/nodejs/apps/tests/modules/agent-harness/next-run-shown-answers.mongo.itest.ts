/**
 * A person's next run is given only the answers their chat shows them, on a MongoDB replica set: the chat as its route
 * answers it, beside the runs the same person's next admission lists for its model. Run as
 * execution-store.mongo.itest.ts says.
 */
import 'reflect-metadata';
import { expect } from 'chai';
import { randomUUID } from 'crypto';
import jwt from 'jsonwebtoken';
import { Types } from 'mongoose';
import sinon from 'sinon';
import { registerUpstreams } from '../../../src/libs/http/upstream-call';
import { InMemoryRecordReadAccess } from '../../../src/modules/agent-harness/adapters/in-memory-record-access';
import { RunAdmissionService } from '../../../src/modules/agent-harness/application/run-admission-service';
import { SharedCitationService } from '../../../src/modules/agent-harness/application/shared-citations';
import type { HarnessRun, RunInputSnapshot } from '../../../src/modules/agent-harness/domain/execution';
import { countedAnswers } from '../../../src/modules/enterprise_search/adapters/shown-answers';
import { getConversationById } from '../../../src/modules/enterprise_search/controller/es_controller';
import { ChatSessionMessage } from '../../../src/modules/enterprise_search/schema/chat.session.message.schema';
import { resetVisibility } from '../../../src/modules/enterprise_search/services/conversation/privacy/visibility';
import { senderHistoryCheck } from '../../../src/modules/enterprise_search/utils/own-answers';
import { configureHeldSources } from '../../../src/modules/enterprise_search/utils/viewer-redaction';
import { ProjectService } from '../../../src/modules/projects/services/project.service';
import { registerAppUpstreams } from '../../../src/modules/tokens_manager/config/config';
import { asRequestUser } from '../../helpers/request-org-context';
import { FakeAIBackend } from '../enterprise_search/controller/chat-test-harness';
import { behindGuard, realGuards } from '../enterprise_search/helpers/guarded-chat';
import { agentDefinition, grantingAccess } from './support/agent-definition';
import { mongoCollaboratorBackend } from './support/collaborator-mongo';
import type { CollaboratorBackend } from './support/collaborator-turns-contract';
import { contractClock, createContractHarness } from './support/execution-store-contract';
import { connectHarnessMongo, disconnectHarnessMongo, resetHarnessMongo } from './support/harness-mongo';
import { workerEvent } from './support/journal-fixtures';
import { testModelAccess } from './support/model-access';
import { fixedRollout, HARNESS_ENABLED } from './support/rollout';

const V2 = { ...HARNESS_ENABLED, harnessMajor: 2 as const };
const SOURCE = 'source-1';
const appConfig = {
  aiBackend: 'http://ai.test',
  iamBackend: 'http://iam.test',
  jwtSecret: 'test-jwt-secret',
  scopedJwtSecret: 'test-scoped-secret',
} as never;

const WITH_A_FILE: Partial<RunInputSnapshot> = {
  attachments: [
    { recordId: SOURCE, recordName: 'plan.pdf', mimeType: 'application/pdf', extension: 'pdf', virtualRecordId: 'v-1' },
  ],
};
const WITH_A_PICK: Partial<RunInputSnapshot> = {
  filters: { apps: [], kb: [SOURCE] },
  appliedFilters: { apps: [], kb: [{ id: SOURCE, name: 'Plans', nodeType: 'recordGroup', connector: 'KB' }] },
};

describe("a person's next run is given only the answers their chat shows them", function () {
  this.timeout(60_000);
  before(connectHarnessMongo);
  after(disconnectHarnessMongo);

  let clock: ReturnType<typeof contractClock>;
  let backend: CollaboratorBackend;
  let records: InMemoryRecordReadAccess;
  let orgId: string;
  let alice: string;
  let bob: string;
  /** What Bob can open. */
  let open: string[];

  beforeEach(async () => {
    await resetHarnessMongo();
    resetVisibility();
    configureHeldSources(undefined, async () => false);
    clock = contractClock();
    backend = mongoCollaboratorBackend(clock);
    records = new InMemoryRecordReadAccess();
    orgId = new Types.ObjectId().toString();
    alice = new Types.ObjectId().toString();
    bob = new Types.ObjectId().toString();
    open = [];
    registerAppUpstreams(appConfig);
    const service = new FakeAIBackend();
    service.install();
    service.replyWith(/\/records\/access$/, ({ body, headers }) => {
      const token = jwt.decode(String(headers['authorization']).replace(/^Bearer /, '')) as { userId?: string } | null;
      const asked = body['recordIds'] as string[];
      return {
        status: 200,
        body: {
          accessible: asked.filter((id) => token?.userId === alice || open.includes(id)),
          deleted: [],
          published: [],
          accessibleUrls: [],
          unmatchedUrls: [],
        },
      };
    });
    sinon.stub(ProjectService, 'getAccessibleProjectIds').resolves([]);
    sinon.stub(ProjectService, 'orgHasTeamMembers').resolves(false);
  });

  afterEach(() => {
    sinon.restore();
    registerUpstreams({});
    configureHeldSources(undefined);
    resetVisibility();
  });

  const send = async (actorId: string, sessionId?: string, input: Partial<RunInputSnapshot> = {}) => {
    const outcome = await new RunAdmissionService({
      store: backend.admissionStore,
      rollout: fixedRollout(() => V2),
      clock,
      agentAccess: grantingAccess((agentKey) => agentDefinition({ agentKey })),
      modelAccess: testModelAccess(),
      roles: backend.roles,
      collaboratorTurns: { enabled: async () => true },
      turnLabels: new SharedCitationService(records),
      countedAnswers,
      senderHistory: () => (query) =>
        asRequestUser({ orgId, userId: query.actorId }, () => senderHistoryCheck(() => appConfig)(query)),
    }).submit({
      orgId,
      actorId,
      authorization: `Bearer ${actorId}`,
      ...(sessionId !== undefined ? { sessionId } : {}),
      idempotencyKey: randomUUID(),
      deadlineMs: 9_000,
      input: { query: 'q', recordIds: [], filters: {}, attachments: [], model: { chatMode: 'auto' }, ...input },
    });
    if (outcome.route !== 'durable') return expect.fail('expected a durable admission');
    return outcome.admission;
  };

  /** The run answers with nothing read: its label is whole and names no source. */
  const answer = async (run: HarnessRun, text: string): Promise<void> => {
    const h = createContractHarness(backend, clock);
    const workerId = `worker-${run.runId}`;
    const { fence } = await h.claim(run, workerId);
    await h.service.commit({
      commandId: `answer-${run.runId}`,
      orgId,
      runId: run.runId,
      workerId,
      attemptId: `attempt-${workerId}`,
      fence,
      events: [
        workerEvent(
          'x.pipeshub.answer.finalized',
          {
            outcome: 'answered',
            answer: text,
            partTexts: [text],
            citations: [],
            confidence: null,
            label: { complete: true, sources: [] },
          },
          { critical: false },
        ),
      ],
      legacyEvents: [],
      transition: { status: 'completed', outcome: 'answer' },
      outbox: [],
    });
  };

  /** The answers Bob's page of the chat shows him. */
  const shownToBob = async (sessionId: string): Promise<string[]> => {
    const res = { status: sinon.stub().returnsThis(), json: sinon.stub() };
    const next = sinon.stub();
    await behindGuard(realGuards(), 'read', getConversationById(appConfig) as never, 'chat')(
      {
        headers: { authorization: 'Bearer t' },
        body: {},
        params: { conversationId: sessionId },
        query: {},
        user: { userId: bob, orgId },
        context: { requestId: 'r' },
        on: sinon.stub(),
      } as never,
      res as never,
      next as never,
    );
    sinon.assert.notCalled(next);
    const rows = res.json.firstCall.args[0].conversation.messages as Array<{
      messageType: string;
      content: string;
      answerHidden?: unknown;
    }>;
    return rows.filter((row) => row.messageType === 'bot_response' && !row.answerHidden).map((row) => row.content);
  };

  /** Alice's two answers in a chat Bob takes part in, the second to a question with `input`. */
  const chat = async (input: Partial<RunInputSnapshot>) => {
    const first = await send(alice);
    await answer(first.run, 'first');
    await backend.share(orgId, first.sessionId, bob, 'write');
    const second = await send(alice, first.sessionId, input);
    await answer(second.run, 'second');
    return { sessionId: first.sessionId, first: first.run.runId, second: second.run.runId };
  };

  const givenToBob = async (sessionId: string): Promise<readonly string[] | undefined> => {
    const { run } = await send(bob, sessionId);
    return (await backend.executionStore.readClaimSubject(orgId, run.runId))?.audience?.visibleRuns;
  };

  for (const [what, input] of [
    ['an attached file', WITH_A_FILE],
    ['a picked source', WITH_A_PICK],
  ] as const) {
    it(`${what} they can open: the chat shows the answer, and their run is given it`, async () => {
      open = [SOURCE];
      const { sessionId, first, second } = await chat(input);
      expect(await shownToBob(sessionId)).to.have.members(['first', 'second']);
      expect(await givenToBob(sessionId)).to.have.members([first, second]);
    });

    it(`${what} they can't open: the chat doesn't show the answer, and their run is not given it`, async () => {
      const { sessionId, first } = await chat(input);
      expect(await shownToBob(sessionId)).to.deep.equal(['first']);
      expect(await givenToBob(sessionId)).to.deep.equal([first]);
    });
  }

  /** The run's model fails: it ends with an error answer, whose label is whole and names no source. */
  const fail = async (run: HarnessRun): Promise<void> => {
    const h = createContractHarness(backend, clock);
    const workerId = `worker-${run.runId}`;
    const { fence } = await h.claim(run, workerId);
    await h.service.commit({
      commandId: `fail-${run.runId}`,
      orgId,
      runId: run.runId,
      workerId,
      attemptId: `attempt-${workerId}`,
      fence,
      events: [
        workerEvent(
          'x.pipeshub.answer.finalized',
          {
            outcome: 'error',
            answer: 'The model failed.',
            partTexts: [],
            citations: [],
            confidence: 'Low',
            answerMatchType: 'Error',
            errorCode: 'model_failed',
            label: { complete: true, sources: [] },
          },
          { critical: false },
        ),
      ],
      legacyEvents: [],
      transition: { status: 'failed', errorType: 'model_failed', detail: { kind: 'fail' } },
      outbox: [],
    });
  };

  it("another person's run that failed: the chat says only that it did, and their run is not given it", async () => {
    const { sessionId, first, second } = await chat({});
    const third = (await send(alice, sessionId)).run;
    await fail(third);
    const [stored] = (await ChatSessionMessage.find({ runId: third.runId }).lean()) as unknown as Array<{ messageType: string }>;
    expect(stored?.messageType).to.equal('error');
    expect(await shownToBob(sessionId)).to.deep.equal(['first', 'second']);
    expect(await givenToBob(sessionId)).to.have.members([first, second]);
  });

  describe('a run with other rows beside its answer is given only where the chat shows each of its answers', () => {
    /** Stored right after what `runId` wrote, with its fields. */
    const beside = async (runId: string, rows: object[]): Promise<void> => {
      const last = (await ChatSessionMessage.findOne({ runId, messageType: 'bot_response' }).lean()) as unknown as { seq: number };
      await ChatSessionMessage.collection.insertMany(
        rows.map((row, i) => ({ ...last, _id: new Types.ObjectId(), seq: last.seq + (i + 1) / 10, ...row })) as never,
      );
    };
    const noAnswer = { label: null, sourcesRead: null, sourcesGiven: null };

    for (const canOpen of [true, false])
      it(`two answers, the second after a file they ${canOpen ? 'can' : "can't"} open: ${canOpen ? 'given' : 'not given'}`, async () => {
        const { sessionId, first, second } = await chat({});
        await beside(second, [
          { ...noAnswer, messageType: 'user_query', content: 'and this file?', attachments: WITH_A_FILE.attachments },
          { messageType: 'bot_response', content: 'after the file' },
        ]);
        if (canOpen) open = [SOURCE];
        expect(await shownToBob(sessionId)).to.deep.equal(['first', 'second', ...(canOpen ? ['after the file'] : [])]);
        expect(await givenToBob(sessionId)).to.have.members(canOpen ? [first, second] : [first]);
      });

    for (const canOpen of [true, false])
      it(`a card, and an answer from before one said what it was given, after one they ${canOpen ? 'can' : "can't"} read: ${canOpen ? 'given' : 'not given'}`, async () => {
        const { sessionId, first, second } = await chat(WITH_A_PICK);
        const third = (await send(alice, sessionId)).run;
        await answer(third, 'third');
        await ChatSessionMessage.collection.updateMany({ runId: third.runId }, { $unset: { sourcesGiven: 1 } } as never);
        await beside(third.runId, [
          { ...noAnswer, messageType: 'tool_call', content: '', tools: [{ toolName: 'ask_user_question', toolResult: 'Which?' }] },
        ]);
        if (canOpen) open = [SOURCE];
        expect(await shownToBob(sessionId)).to.deep.equal(canOpen ? ['first', 'second', 'third'] : ['first']);
        expect(await givenToBob(sessionId)).to.have.members(canOpen ? [first, second, third.runId] : [first]);
      });
  });
});
