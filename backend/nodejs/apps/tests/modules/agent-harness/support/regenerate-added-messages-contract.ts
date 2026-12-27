/**
 * An answer generated again keeps the messages that were added while it was written, on MongoDB and PostgreSQL alike:
 * they stand in the chat only in the answer that regenerate removes, so they wait on the new run, queued in the same
 * transaction. The in-memory store has no conversation to regenerate in, so this is not part of the store contract.
 */
import { randomUUID } from 'node:crypto';
import type { Server } from 'node:http';
import type { AddressInfo } from 'node:net';
import { expect } from 'chai';
import express from 'express';
import { Container } from 'inversify';
import { ErrorMiddleware } from '../../../../src/libs/middlewares/error.middleware';
import {
  AGENT_HARNESS_RUN_ADMISSION_SERVICE,
  AGENT_HARNESS_SESSION_RUN_SERVICE,
} from '../../../../src/modules/agent-harness/composition';
import { RunAdmissionService } from '../../../../src/modules/agent-harness/application/run-admission-service';
import {
  createAgentHarnessSessionRouter,
  createChatHarnessSessionRouter,
} from '../../../../src/modules/agent-harness/transport/session-routes';
import type { JournalEventInput } from '../../../../src/modules/agent-harness/domain/journal';
import type { HarnessRun, RunTransition } from '../../../../src/modules/agent-harness/domain/execution';
import { sourceKey } from '../../../../src/modules/agent-harness/projection/citation-source';
import { inlineContent } from '../../../../src/modules/agent-harness/projection/timeline';
import {
  conflictCode,
  contractClock,
  createContractHarness,
  freshContractBackend,
  type ContractBackendFactory,
  type ContractHarness,
  type ContractHooks,
} from './execution-store-contract';
import { agentDefinition, grantingAccess } from './agent-definition';
import { ORG, OTHER_USER, startChatTurnHarness, USER } from './chat-turn-harness';
import { askedAgainFor } from '../../../../src/modules/enterprise_search/utils/question-asked-again';
import { asRequestUser } from '../../../helpers/request-org-context';
import type { CollaboratorBackend } from './collaborator-turns-contract';
import { workerEvent } from './journal-fixtures';
import { testModelAccess } from './model-access';
import { fixedRollout, HARNESS_ENABLED } from './rollout';
import type { StoreClock } from '../../../../src/modules/agent-harness/domain/execution';

const AGENT = { agentKey: 'agent-1', authorization: 'Bearer user' };
const FILE = { recordId: 'rec-1', virtualRecordId: 'v-1', recordName: 'policy.pdf', mimeType: 'application/pdf', extension: 'pdf' };
const text = (query: string, attachments: Array<Record<string, unknown>> = []) => ({
  input: { query, recordIds: [], filters: {}, attachments, model: { chatMode: 'auto' } },
});
const COMPLETED: RunTransition = { status: 'completed', outcome: 'answer' };
const FAILED: RunTransition = { status: 'failed', errorType: 'model_failed', detail: { kind: 'fail' } };
const took = (messageSeq: number): JournalEventInput => workerEvent('input.consumed', { messageSeq });
const ANSWER = workerEvent(
  'x.pipeshub.answer.finalized',
  { outcome: 'answered', answer: 'Ten days.', partTexts: ['Ten days.'], citations: [], confidence: null },
  { critical: false },
);

export function describeRegenerateAddedMessages(
  name: string,
  createBackend: ContractBackendFactory,
  hooks: ContractHooks = {},
): void {
  describe(`Regenerate keeps the messages added to an answer: ${name}`, function () {
    this.timeout(60_000);
    let h: ContractHarness;

    if (hooks.before) before(hooks.before);
    if (hooks.after) after(hooks.after);
    beforeEach(async () => {
      const clock = contractClock();
      h = createContractHarness(await freshContractBackend(createBackend, clock), clock);
      h.setRollout({ ...HARNESS_ENABLED, harnessMajor: 2 });
      h.setRecordAccess({
        decide: async ({ sources }) => new Map(sources.map((source) => [sourceKey(source), 'readable' as const])),
      });
    });

    const end = async (run: HarnessRun, transition: RunTransition, events: JournalEventInput[] = []) => {
      const claimed = await h.claim(run);
      return commit(claimed, 'end', transition, events);
    };
    const commit = (run: HarnessRun, id: string, transition: RunTransition, events: JournalEventInput[]) =>
      h.service.commit({
        commandId: `${run.runId}:${id}`,
        orgId: run.orgId,
        runId: run.runId,
        workerId: 'worker-a',
        attemptId: 'attempt-worker-a',
        fence: run.fence,
        events,
        legacyEvents: [],
        transition,
        outbox: [],
      });
    const add = (sessionId: string, query: string, attachments?: Array<Record<string, unknown>>) =>
      h.admit({ ...AGENT, sessionId, ...text(query, attachments) });
    const lastAnswer = async (run: HarnessRun) => (await h.backend.transcripts!.written(run)).at(-1)!;
    const again = async (run: HarnessRun, idempotencyKey?: string) =>
      h.admit({
        ...AGENT,
        sessionId: run.sessionId,
        regenerate: { messageId: String((await lastAnswer(run))['_id']) },
        ...(idempotencyKey !== undefined ? { idempotencyKey } : {}),
        ...text('something the browser made up'),
      });
    const queued = async (run: HarnessRun) =>
      (await h.backend.journal.readStream(run.orgId, run.sessionId, 0, 500))
        .filter((e) => e.type === 'input.queued' && e.runId === run.runId)
        .map((e) => ({
          seq: e.data?.['messageSeq'],
          by: e.data?.['by'],
          text: inlineContent(e.data?.['textRef']),
          files: (e.data?.['attachments'] as Array<Record<string, unknown>> | undefined)?.map((f) => f['recordId']) ?? [],
        }));
    const addedTo = async (run: HarnessRun) =>
      ((await lastAnswer(run))['parts'] as Array<Record<string, unknown>>)
        .filter((p) => p['type'] === 'user_input')
        .map((p) => [p['content'], p['consumed'] !== false]);

    it('the messages the run took wait on the new run, in their order, with their files', async () => {
      const first = await h.admit({ ...AGENT, ...text('What is the leave policy?') });
      await add(first.sessionId, 'And for contractors?', [FILE]);
      await add(first.sessionId, 'And in 2025?');
      const by = (await queued(first.run)).map((m) => m.by);
      await end(first.run, COMPLETED, [took(1), took(2), ANSWER]);

      const next = await again(first.run);
      expect(next.run.input?.query, 'the question itself').to.equal('What is the leave policy?');
      expect(next.run.pendingInputs).to.deep.equal([1, 2]);
      expect(next.run.requires?.features).to.include.members(['steering', 'steering_by', 'steering_references']);
      expect(await queued(next.run)).to.deep.equal([
        { seq: 1, by: by[0], text: 'And for contractors?', files: ['rec-1'] },
        { seq: 2, by: by[1], text: 'And in 2025?', files: [] },
      ]);

      // The run cannot end as if they were not there, and a message sent now is numbered after them.
      const claimed = await h.claim(next.run);
      expect(await conflictCode(commit(claimed, 'early', COMPLETED, []))).to.equal('INPUT_PENDING');
      expect((await add(first.sessionId, 'One more')).queued).to.deep.equal({ messageSeq: 3 });
      await commit(claimed, 'end', COMPLETED, [took(1), took(2), took(3), ANSWER]);
      expect(await addedTo(next.run)).to.deep.equal([
        ['And for contractors?', true],
        ['And in 2025?', true],
        ['One more', true],
      ]);
    });

    it('a new run that fails before it took them keeps them, and trying again asks them again', async () => {
      const first = await h.admit({ ...AGENT, ...text('What is the leave policy?') });
      await add(first.sessionId, 'And for contractors?');
      await end(first.run, COMPLETED, [took(1), ANSWER]);

      const failed = await again(first.run);
      await end(failed.run, FAILED);
      expect((await lastAnswer(failed.run))['messageType']).to.equal('error');
      expect(await addedTo(failed.run)).to.deep.equal([['And for contractors?', false]]);

      const third = await again(failed.run);
      expect((await queued(third.run)).map((m) => m.text)).to.deep.equal(['And for contractors?']);
    });

    it('the same request sent twice queues each message once', async () => {
      const first = await h.admit({ ...AGENT, ...text('What is the leave policy?') });
      await add(first.sessionId, 'And for contractors?');
      await end(first.run, COMPLETED, [took(1), ANSWER]);
      const messageId = String((await lastAnswer(first.run))['_id']);
      const request = { ...AGENT, sessionId: first.sessionId, idempotencyKey: 'again-1', regenerate: { messageId }, ...text('q') };
      const once = await h.admit(request);
      const twice = await h.admit(request);
      expect([twice.created, twice.run.runId]).to.deep.equal([false, once.run.runId]);
      expect((await queued(once.run)).map((m) => m.text)).to.deep.equal(['And for contractors?']);
    });

    it('an answer with no added message queues nothing', async () => {
      const first = await h.admit({ ...AGENT, ...text('What is the leave policy?') });
      await end(first.run, COMPLETED, [ANSWER]);
      const next = await again(first.run);
      expect(await queued(next.run)).to.deep.equal([]);
      expect(next.run.pendingInputs).to.equal(undefined);
      expect(next.run.inputSeq).to.equal(undefined);
    });
  });
}

/** Who may generate an answer again in a shared chat: each person's messages are sent again only by that person. */
export function describeRegenerateInSharedChat(
  name: string,
  createBackend: (clock: StoreClock) => CollaboratorBackend,
  hooks: ContractHooks = {},
): void {
  describe(`Regenerate in a shared chat: ${name}`, function () {
    this.timeout(60_000);
    const OWNER = USER;
    const WRITER = OTHER_USER;
    let h: ContractHarness;
    let backend: CollaboratorBackend;
    let admissions: RunAdmissionService;
    let major: 1 | 2;
    let server: Server;
    let base: string;
    let logger: unknown;

    if (hooks.before) before(hooks.before);
    if (hooks.after) after(hooks.after);
    beforeEach(async () => {
      const clock = contractClock();
      clock.set(Date.now());
      backend = createBackend(clock);
      await backend.reset?.();
      h = createContractHarness(backend, clock);
      major = 2;
      admissions = new RunAdmissionService({
        store: backend.admissionStore,
        rollout: fixedRollout(() => ({ ...HARNESS_ENABLED, harnessMajor: major })),
        clock,
        agentAccess: grantingAccess((agentKey) => agentDefinition({ agentKey })),
        modelAccess: testModelAccess(),
        roles: backend.roles,
        collaboratorTurns: { enabled: async () => true },
        // As the app wires it: another person's question is asked again only as it is made ready for whoever asks now.
        askedAgain: (asker, answer, filters) =>
          asRequestUser({ orgId: asker.orgId, userId: asker.userId }, () => askedAgainFor(asker, answer, filters)),
      });
      const container = new Container();
      container.bind('AuthMiddleware').toConstantValue({
        authenticate: (req: express.Request & { user?: unknown }, _res: unknown, next: () => void) => {
          req.user = { orgId: ORG, userId: req.header('x-test-user') };
          next();
        },
      });
      container.bind(AGENT_HARNESS_SESSION_RUN_SERVICE).toConstantValue({});
      container.bind(AGENT_HARNESS_RUN_ADMISSION_SERVICE).toConstantValue(admissions);
      container.bind('KeyValueStoreService').toConstantValue({});
      const app = express();
      app.use(express.json());
      app.use('/conversations', createChatHarnessSessionRouter(container));
      app.use('/agents', createAgentHarnessSessionRouter(container));
      app.use(ErrorMiddleware.handleError());
      const errors = ErrorMiddleware as unknown as { logger: unknown };
      logger = errors.logger;
      const quiet = () => undefined;
      errors.logger = { error: quiet, warn: quiet, info: quiet, debug: quiet };
      server = await new Promise<Server>((resolve) => {
        const listening = app.listen(0, '127.0.0.1', () => resolve(listening));
      });
      base = `http://127.0.0.1:${String((server.address() as AddressInfo).port)}`;
    });
    afterEach(async () => {
      (ErrorMiddleware as unknown as { logger: unknown }).logger = logger;
      await new Promise<void>((resolve) => server.close(() => resolve()));
    });

    const send = async (actorId: string, query: string, at: { sessionId?: string; agentKey?: string } = {}) => {
      const outcome = await admissions.submit({
        orgId: ORG,
        actorId,
        authorization: `Bearer ${actorId}`,
        idempotencyKey: randomUUID(),
        deadlineMs: 60_000,
        ...at,
        ...text(query),
      });
      if (outcome.route !== 'durable') return expect.fail('expected a durable admission');
      return outcome.admission;
    };
    const end = async (run: HarnessRun, transition: RunTransition, events: JournalEventInput[]) => {
      const claimed = await h.claim(run);
      await h.service.commit({
        commandId: `${run.runId}:end`,
        orgId: ORG,
        runId: run.runId,
        workerId: 'worker-a',
        attemptId: 'attempt-worker-a',
        fence: claimed.fence,
        events,
        legacyEvents: [],
        transition,
        outbox: [],
      });
    };
    /** The owner's chat, shared to write, whose last answer `asker` asked for and, if `added`, sent a message to. */
    const answered = async (asker: string, added: boolean, agentKey?: string, ending = COMPLETED): Promise<HarnessRun> => {
      const on = agentKey !== undefined ? { agentKey } : {};
      const first = await send(OWNER, 'What is the leave policy?', on);
      await end(first.run, COMPLETED, [ANSWER]);
      await backend.share(ORG, first.sessionId, WRITER, 'write');
      const at = { ...on, sessionId: first.sessionId };
      const { run } = await send(asker, 'And abroad?', at);
      if (added) await send(asker, 'And for contractors?', at);
      const took = ending === COMPLETED && added ? [workerEvent('input.consumed', { messageSeq: 1 })] : [];
      await end(run, ending, ending === COMPLETED ? [...took, ANSWER] : []);
      return run;
    };
    const rows = async (run: HarnessRun) =>
      (await backend.transcripts!.written(run)).map((row) => [String(row['_id']), row['messageType'], row['content']]);
    const lastAnswer = async (run: HarnessRun) => String((await rows(run)).at(-1)![0]);
    /** Regenerate through the run API, as the person `actorId`. */
    const again = async (actorId: string, run: HarnessRun, agentKey?: string) =>
      fetch(
        agentKey !== undefined
          ? `${base}/agents/${agentKey}/conversations/${run.sessionId}/runs`
          : `${base}/conversations/${run.sessionId}/runs`,
        {
          method: 'POST',
          headers: { 'content-type': 'application/json', authorization: `Bearer ${actorId}`, 'x-test-user': actorId },
          body: JSON.stringify({
            idempotencyKey: randomUUID(),
            query: 'q',
            chatMode: 'auto',
            regenerate: { messageId: await lastAnswer(run) },
          }),
        },
      );
    const queuedOn = async (runId: string) =>
      (await backend.journal.readStream(ORG, (await h.service.get(ORG, runId))!.sessionId, 0, 500))
        .filter((e) => e.type === 'input.queued' && e.runId === runId)
        .map((e) => inlineContent(e.data?.['textRef']));
    const admitted = async (reply: Response): Promise<HarnessRun> => {
      const body = (await reply.json()) as { admission: { run: { runId: string } } };
      expect(reply.status, JSON.stringify(body)).to.equal(202);
      return (await h.service.get(ORG, body.admission.run.runId))!;
    };

    for (const [where, agentKey] of [['a chat', undefined], ['an agent chat', 'agent-1']] as const) {
      for (const ending of [COMPLETED, FAILED]) {
        it(`${where}: the owner's ${ending.status} answer is not found by someone else, and stays`, async () => {
          const run = await answered(OWNER, true, agentKey, ending);
          const before = await rows(run);
          expect((await again(WRITER, run, agentKey)).status).to.equal(404);
          expect(await rows(run)).to.deep.equal(before);
        });

        it(`${where}: who asked for the ${ending.status} answer generates it again, with their messages`, async () => {
          const run = await answered(WRITER, true, agentKey, ending);
          const next = await admitted(await again(WRITER, run, agentKey));
          expect([next.actorId, next.input?.query]).to.deep.equal([WRITER, 'And abroad?']);
          expect(await queuedOn(next.runId)).to.deep.equal(['And for contractors?']);
        });

        it(`${where}: the owner does not send again what someone else added to a ${ending.status} answer`, async () => {
          const run = await answered(WRITER, true, agentKey, ending);
          const before = await rows(run);
          const reply = await again(OWNER, run, agentKey);
          expect(reply.status).to.equal(400);
          expect(await reply.text()).to.contain('Someone else added messages');
          expect(await rows(run)).to.deep.equal(before);
        });
      }

      it(`${where}: the owner generates someone else's answer again when nothing was added to it`, async () => {
        const next = await admitted(await again(OWNER, await answered(WRITER, false, agentKey), agentKey));
        expect([next.actorId, next.input?.query]).to.deep.equal([OWNER, 'And abroad?']);
        expect(await queuedOn(next.runId)).to.deep.equal([]);
      });

      it(`${where}: the chat's own route tells the owner the same, before anything is removed`, async () => {
        const run = await answered(WRITER, true, agentKey);
        const before = await rows(run);
        const http = await startChatTurnHarness({
          publicSurface: 'web',
          roles: backend.roles,
          stores: { admission: backend.admissionStore, runs: backend.executionStore, journal: backend.journal, inputs: backend.inputs },
        });
        try {
          const chat = agentKey !== undefined ? `/agents/${agentKey}/conversations` : '/conversations';
          const reply = await http.post(
            `${chat}/${run.sessionId}/message/${await lastAnswer(run)}/regenerate`,
            'session',
            { chatMode: agentKey !== undefined ? 'quick' : 'internal_search', modelKey: 'model-1', runId: randomUUID() },
          );
          expect(await reply.text()).to.contain('Someone else added messages');
          expect(reply.status).to.equal(400);
          expect(http.legacy.called).to.equal(false);
          expect(await rows(run)).to.deep.equal(before);
        } finally {
          await http.close();
        }
      });
    }

    it('a run that cannot be given added messages is refused, and the answer stays', async () => {
      const run = await answered(OWNER, true);
      const before = await rows(run);
      major = 1;
      const reply = await again(OWNER, run);
      expect(reply.status).to.equal(400);
      expect(await reply.text()).to.contain('You added messages');
      expect(await rows(run)).to.deep.equal(before);
    });
  });
}
