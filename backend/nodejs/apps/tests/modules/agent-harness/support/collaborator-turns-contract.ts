/**
 * SS2 behaviour every admission store must share, with two (or three) users
 * in one conversation: collaborator admission as the sender, the pinned
 * audience and `sessionRole`, and `next_run`. Runs against the in-memory store
 * (`collaborator-turns.test.ts`), MongoDB
 * (`collaborator-turns.mongo.itest.ts`, real replica set) and PostgreSQL
 * (`execution-store.pg.itest.ts`, behind PgBouncer).
 */
import type { CountedAnswers } from '../../../../src/modules/agent-harness/ports/collaborator-turns';
import { expect } from 'chai';
import sinon from 'sinon';
import { randomUUID } from 'crypto';
import { Types } from 'mongoose';
import {
  HarnessConflictError,
  HarnessNotFoundError,
  HarnessSessionRoleRefusedError,
} from '../../../../src/modules/agent-harness/domain/errors';
import type { JournalStore } from '../../../../src/modules/agent-harness/ports/journal-store';
import type { ChatSessionRepository } from '../../../../src/modules/agent-harness/ports/chat-session-repository';
import {
  RunAdmissionResult,
  RunAdmissionStore,
} from '../../../../src/modules/agent-harness/domain/admission';
import { HarnessRun, StoreClock } from '../../../../src/modules/agent-harness/domain/execution';
import {
  drainCommand,
  NextRunEraser,
  NextRunQueue,
} from '../../../../src/modules/agent-harness/domain/next-runs';
import {
  RunAdmissionService,
  SubmitDurableRun,
} from '../../../../src/modules/agent-harness/application/run-admission-service';
import { NextRunService } from '../../../../src/modules/agent-harness/application/next-run-service';
import { SessionRoleLookup } from '../../../../src/modules/agent-harness/ports/session-roles';
import { principalRefFor } from '../../../../src/modules/agent-harness/domain/run-spec';
import type { SourcesGiven } from '../../../../src/modules/agent-harness/domain/sources-given';
import { SESSION_ROLES_FEATURE } from '../../../../src/modules/agent-harness/domain/session-audience';
import {
  joinLabels,
  TURN_LABELS_FEATURE,
  TurnLabel,
} from '../../../../src/modules/agent-harness/domain/turn-labels';
import { MemoryHolderFixture } from './memory-holders';
import { InMemoryRecordReadAccess } from '../../../../src/modules/agent-harness/adapters/in-memory-record-access';
import { SharedCitationService } from '../../../../src/modules/agent-harness/application/shared-citations';
import { canonicalJsonBytes } from '../../../../src/modules/agent-harness/contracts/canonical-json';
import { inlineContentRef } from '../../../../src/modules/agent-harness/domain/run-content';
import type { AskedAgainFor } from '../../../../src/modules/agent-harness/ports/asked-again';
import {
  askedAgainFor,
  questionAskedAgain,
} from '../../../../src/modules/enterprise_search/utils/question-asked-again';
import {
  configureVisibility,
  resetVisibility,
} from '../../../../src/modules/enterprise_search/services/conversation/privacy/visibility';
import { countedAnswers } from '../../../../src/modules/enterprise_search/adapters/shown-answers';
import { getConversationRepository, type NewMessage } from '../../../../src/libs/repositories/conversation';
import type { Tx } from '../../../../src/libs/repositories/uow';
import { createCompareBranch, replaceTurnWithBranch } from '../../../../src/modules/enterprise_search/utils/fork-conversation';
import { asRequestUser } from '../../../helpers/request-org-context';
import { workerEvent } from './journal-fixtures';
import {
  admittedHistory,
  contractClock,
  ContractBackend,
  ContractHarness,
  createContractHarness,
} from './execution-store-contract';
import { fixedRollout, HARNESS_ENABLED, KILL_SWITCH } from './rollout';
import { grantingAccess, agentDefinition } from './agent-definition';
import { testModelAccess } from './model-access';
import { readmissionBy } from './next-runs';
import { sourcesAsStored } from './source-views';

export interface CollaboratorBackend extends ContractBackend {
  admissionStore: RunAdmissionStore & NextRunQueue & NextRunEraser;
  roles: SessionRoleLookup;
  /** Who else reads a conversation now. */
  chats: Pick<ChatSessionRepository, 'readByOthers'>;
  /** Plays the share route: `write` makes a collaborator, `read` a viewer. */
  share(
    orgId: string,
    sessionId: string,
    userId: string,
    accessLevel: 'read' | 'write',
  ): Promise<void>;
  unshare(orgId: string, sessionId: string, userId: string): Promise<void>;
  /** Opens the conversation to a project of its own, shared with nobody; absent where no conversation is kept. */
  openToProject?(orgId: string, sessionId: string): Promise<void>;
  /** Runs `work` in a transaction of the store as `orgId`; absent where a journal is appended to without one. */
  transact?<T>(work: (tx: Tx) => Promise<T>, orgId: string): Promise<T>;
  /** The conversation's messages with their sender; absent where no conversation is kept. */
  messages?(sessionId: string): Promise<Array<{ messageType: string; senderId?: string }>>;
}

const V2 = { ...HARNESS_ENABLED, harnessMajor: 2 as const };
const DEADLINE_MS = 9_000;
const userId = (): string => new Types.ObjectId().toString();

export function describeCollaboratorTurnsContract(
  name: string,
  createBackend: (clock: StoreClock) => CollaboratorBackend,
): void {
  describe(`collaborator turns (SS2): ${name}`, function () {
    this.timeout(30_000);
    let backend: CollaboratorBackend;
    let h: ContractHarness;
    let clock: ReturnType<typeof contractClock>;
    let enabled: boolean;
    let alice: string;
    let bob: string;
    let carol: string;
    let orgId: string;

    let records: InMemoryRecordReadAccess;
    let labelCheck: Pick<SharedCitationService, 'passingAnswers'>;
    let holders: MemoryHolderFixture;
    /** The runs whose stored answer's own steps allow it; undefined: no chat module is bound. */
    let counted: CountedAnswers | undefined;
    /** Of the turns of others, how many a run may be given, how many are judged for that and for how long; undefined: the product's. */
    let othersTurns: { visible: number; judged: number; timeoutMs: number } | undefined;
    /** What the earlier answers of the chat used, by who asks; undefined: no check of them is bound. */
    let givenTo: ((actorId: string) => SourcesGiven) | undefined;

    const admission = (askedAgain?: AskedAgainFor): RunAdmissionService =>
      new RunAdmissionService({
        store: backend.admissionStore,
        rollout: fixedRollout(() => V2),
        clock,
        agentAccess: grantingAccess((agentKey) => agentDefinition({ agentKey })),
        modelAccess: testModelAccess(),
        roles: backend.roles,
        collaboratorTurns: { enabled: async () => enabled },
        turnLabels: labelCheck,
        ...(counted !== undefined && { countedAnswers: counted }),
        ...(othersTurns !== undefined && { othersTurns }),
        ...(askedAgain !== undefined ? { askedAgain } : {}),
        senderHistory: () => {
          const given = givenTo;
          return given === undefined ? undefined : async ({ actorId }) => ({ given: given(actorId) });
        },
      });

    const send = async (
      actorId: string,
      overrides: Partial<SubmitDurableRun> = {},
      askedAgain?: AskedAgainFor,
    ): Promise<RunAdmissionResult> => {
      const outcome = await admission(askedAgain).submit({
        orgId,
        actorId,
        // Each user's own credential: the record authority answers per bearer.
        authorization: `Bearer ${actorId}`,
        idempotencyKey: randomUUID(),
        deadlineMs: DEADLINE_MS,
        input: {
          query: `from ${actorId}`,
          recordIds: [],
          filters: {},
          attachments: [],
          model: { chatMode: 'auto' },
        },
        ...overrides,
      });
      if (outcome.route !== 'durable') expect.fail('expected a durable admission');
      return outcome.admission;
    };

    const refusalOf = async (work: Promise<unknown>): Promise<unknown> => {
      try {
        await work;
      } catch (error) {
        return error;
      }
      return expect.fail('expected a refusal');
    };

    const end = async (run: HarnessRun): Promise<void> => {
      const current = (await h.service.get(run.orgId, run.runId)) as HarnessRun;
      await h.service.control({
        commandId: `end-${run.runId}`,
        dispatchCommandId: `end-${run.runId}:dispatch`,
        orgId: run.orgId,
        runId: run.runId,
        expectedRevision: current.revision,
        action: 'cancel',
      });
    };

    const admittedEvent = async (run: HarnessRun) =>
      (await backend.journal.readStream(run.orgId, run.sessionId, 0, 200)).find(
        (event) => event.type === 'run.admitted' && event.runId === run.runId,
      );

    /** Alice's session, shared with Bob to write (and Carol to write when asked). */
    const sharedSession = async (
      withCarol = false,
    ): Promise<RunAdmissionResult> => {
      const first = await send(alice);
      await backend.share(orgId, first.sessionId, bob, 'write');
      if (withCarol) await backend.share(orgId, first.sessionId, carol, 'write');
      return first;
    };

    beforeEach(async () => {
      clock = contractClock();
      backend = createBackend(clock);
      await backend.reset?.();
      h = createContractHarness(backend, clock);
      h.setRollout(V2);
      enabled = true;
      orgId = userId();
      alice = userId();
      bob = userId();
      carol = userId();
      records = new InMemoryRecordReadAccess();
      holders = new MemoryHolderFixture();
      labelCheck = new SharedCitationService(records, undefined, holders.access);
      givenTo = undefined;
      counted = undefined;
      othersTurns = undefined;
    });

    describe("the last question of a chat's earlier owner, asked again by its next owner", () => {
      const WORDS = 'And for contractors?';
      const QUOTED = `Quoted excerpt:\n"""\nThe figure is HERON-7.\n"""\n\n${WORDS}`;
      const pick = (id: string) => ({ id, name: `Name of ${id}`, nodeType: 'recordGroup', connector: 'KB' });
      const repo = () => getConversationRepository();
      const as = <T>(actorId: string, work: () => Promise<T>): Promise<T> =>
        asRequestUser({ orgId, userId: actorId }, work);
      const rowsOf = (sessionId: string) =>
        as(bob, async () => (await repo().listMessages(sessionId, { orgId })).map((row) => row.dto));
      const askedAgain: AskedAgainFor = (asker, answer, filters) =>
        as(asker.userId, () => askedAgainFor(asker, answer, filters));
      const expectNothingClosed = (value: unknown, where: string): void => {
        for (const kept of ['HERON-7', 'kb-closed']) expect(JSON.stringify(value), where).to.not.contain(kept);
      };

      /** The run searches with what it was given, says so in its step, and answers. */
      const answerFrom = async (run: HarnessRun): Promise<void> => {
        const claimed = await h.claim(run, 'worker-a');
        const { query, filters, appliedFilters } = run.input!;
        const args = { query, filters };
        await h.service.commit({
          commandId: `answer-${run.runId}`,
          orgId,
          runId: run.runId,
          workerId: 'worker-a',
          attemptId: 'attempt-worker-a',
          fence: claimed.fence,
          events: [
            workerEvent('turn.started', { turn: 1 }),
            workerEvent('model.response', {
              messageRef: inlineContentRef(canonicalJsonBytes({ text: '', toolCalls: [{ id: 'c1', name: 'search', args }] })),
              toolCalls: [{ callId: 'c1', modelName: 'search', argsDigest: `sha256:${'c'.repeat(64)}` }],
              usage: { inputTokens: 0, outputTokens: 0 },
              provider: 'p',
              transport: 't',
            }),
            workerEvent('x.pipeshub.tool.call_presented', {
              callId: 'c1',
              toolName: 'search',
              argsJson: JSON.stringify(args),
              argsSummary: `Search “${query}” in ${JSON.stringify(appliedFilters)}`,
              displayName: 'Search',
            }),
            workerEvent(
              'x.pipeshub.answer.finalized',
              { outcome: 'answered', answer: `On “${query}”.`, partTexts: ['', `On “${query}”.`], citations: [], confidence: null },
              { critical: false },
            ),
          ],
          legacyEvents: [],
          transition: { status: 'completed', outcome: 'answer' },
          outbox: [],
        });
      };

      /** Alice's answered question about `kb`, in a chat that is Bob's now; no row of it names her. */
      const takenOver = async (kb: string[]): Promise<{ sessionId: string; answerId: string }> => {
        const { run, sessionId } = await send(alice, {
          input: {
            query: QUOTED,
            recordIds: [],
            filters: { apps: [], kb },
            appliedFilters: { apps: [], kb: kb.map(pick) },
            attachments: [],
            model: { chatMode: 'auto' },
          },
        });
        await answerFrom(run);
        expect(await as(alice, () => repo().transferOwners(orgId, [sessionId], alice, bob))).to.deep.equal([sessionId]);
        const answer = (await rowsOf(sessionId)).find((row) => row.messageType === 'bot_response');
        return { sessionId, answerId: String(answer?._id) };
      };

      const again = (sessionId: string, messageId: string, ready?: AskedAgainFor) =>
        send(
          bob,
          {
            sessionId,
            regenerate: { messageId },
            input: {
              query: '',
              recordIds: [],
              filters: { apps: [], kb: ['kb-other'] },
              appliedFilters: { apps: [], kb: [pick('kb-other')] },
              attachments: [],
              model: { chatMode: 'auto' },
            },
          },
          ready,
        );

      let restoreViews: (() => void) | undefined;
      beforeEach(function () {
        if (backend.messages === undefined) this.skip();
        restoreViews = sourcesAsStored();
        configureVisibility({
          labelRule: async () => true,
          readable: async (_who, ids) => ({
            readable: new Set(ids.filter((id) => id !== 'kb-closed')),
            asked: new Set(ids),
            deleted: new Set<string>(),
            failed: false,
            validUntil: Date.now() + 30_000,
          }),
        });
      });
      afterEach(() => {
        restoreViews?.();
        restoreViews = undefined;
        resetVisibility();
      });

      it('her turn is given to no run of its next owner, who asks something else', async () => {
        const { sessionId } = await takenOver(['kb-open']);
        const { run } = await send(bob, { sessionId });
        const history = (await admittedHistory(backend, run)) as unknown[];
        expect(history.length, 'her turn keeps its place').to.be.greaterThan(0);
        expect(JSON.stringify(history)).to.not.contain(WORDS).and.not.contain('HERON-7');
      });

      it('its own words and open sources are what the run, its stream and the new rows hold', async () => {
        const { sessionId, answerId } = await takenOver(['kb-closed', 'kb-open']);
        const { run } = await again(sessionId, answerId, askedAgain);
        expect(run.input?.query).to.equal(WORDS);
        expect((run.input?.filters as { kb?: unknown }).kb).to.deep.equal(['kb-open']);
        await answerFrom(run);

        const [question, answer, ...more] = (await rowsOf(sessionId)) as unknown as Array<Record<string, unknown>>;
        expect(more).to.deep.equal([]);
        expect(question?.['content']).to.equal(WORDS);
        const { kb } = question?.['appliedFilters'] as { kb: Array<Record<string, unknown>> };
        // A closed pick is left out, not kept without its id: the answer would count it as a source Bob can't open.
        expect(kb.map((source) => source['id'] ?? null)).to.deep.equal(['kb-open']);
        const step = (answer?.['parts'] as Array<Record<string, unknown>>).find((part) => part['type'] === 'tool_call');
        expect(JSON.stringify(step?.['args'])).to.contain(WORDS).and.contain('kb-open');
        expect(step?.['argsSummary']).to.contain(WORDS).and.contain('kb-open');
        expectNothingClosed([question, answer], 'the rows');
        expectNothingClosed(run, 'the run');
        const stream = (await backend.journal.readStream(orgId, sessionId, 0, 500)).filter((event) => event.runId === run.runId);
        expect(stream.map((event) => event.type)).to.include.members(['run.admitted', 'x.pipeshub.tool.call_presented']);
        expectNothingClosed(stream, 'the stream');
      });

      it('with none of its sources open it is refused, whatever the request picks, and the turn stays', async () => {
        const { sessionId, answerId } = await takenOver(['kb-closed']);
        const before = await rowsOf(sessionId);
        const refused = (await refusalOf(again(sessionId, answerId, askedAgain))) as Error;
        expect(refused.message).to.contain('Nothing in your selection is available to search.');
        expect(await rowsOf(sessionId)).to.deep.equal(before);
        expect(await h.service.getActive(orgId, sessionId)).to.equal(null);
      });

      it('not made ready for its next owner it is refused, and the turn stays', async () => {
        const { sessionId, answerId } = await takenOver(['kb-closed', 'kb-open']);
        const before = await rowsOf(sessionId);
        for (const ready of [undefined, async () => undefined]) {
          const refused = await refusalOf(again(sessionId, answerId, ready));
          expect((refused as HarnessConflictError).code).to.equal('REGENERATE_NOT_LAST');
        }
        expect(await rowsOf(sessionId)).to.deep.equal(before);
      });

      it('a read of its row without senders makes the same question ready', async () => {
        const { sessionId, answerId } = await takenOver(['kb-closed', 'kb-open']);
        const asker = { userId: bob, orgId };
        const sent = { apps: [], kb: ['kb-other'] };
        const [question] = await rowsOf(sessionId);
        const session = await as(bob, () => repo().findLive({ kind: 'chat' }, sessionId, orgId));
        const ready = await as(bob, () => questionAskedAgain(asker, session!, question!, sent));
        expect(ready?.query).to.equal(WORDS);
        expect(ready?.filters['kb']).to.deep.equal(['kb-open']);
        expectNothingClosed(ready, 'the question');
        expect(ready).to.deep.equal(await askedAgain(asker, { sessionId, answerId }, sent));
      });
    });

    describe('admission as the sender (CA)', () => {
      it('CA-2: a collaborator\'s turn runs as the collaborator, with sessionRole collaborator', async () => {
        const first = await sharedSession();
        await end(first.run);
        const mine = await send(bob, { sessionId: first.sessionId });
        expect(mine.created).to.equal(true);
        expect(mine.sessionId).to.equal(first.sessionId);
        expect(mine.run.actorId).to.equal(bob);
        expect(mine.run.sessionRole).to.equal('collaborator');
        expect((await admittedEvent(mine.run))?.data).to.deep.include({
          principalRef: principalRefFor(bob),
          sessionRole: 'collaborator',
        });
        const subject = await backend.executionStore.readClaimSubject(orgId, mine.run.runId);
        expect(subject?.audience).to.deep.equal({
          sessionRole: 'collaborator',
          ownerRef: principalRefFor(alice),
          ownRuns: [],
        });
        const claimed = await h.claim(mine.run);
        expect(claimed.requires?.features).to.include(SESSION_ROLES_FEATURE);
        const pinned = await backend.executionStore.readClaimSubject(orgId, mine.run.runId);
        const spec = pinned?.pinned?.spec;
        expect(spec?.principalRef).to.equal(principalRefFor(bob));
        expect(
          (spec?.extensions?.['x.pipeshub'] as Record<string, unknown>)['audience'],
        ).to.deep.equal({
          sessionRole: 'collaborator',
          ownerRef: principalRefFor(alice),
          ownRuns: [],
        });
        if (backend.messages !== undefined) {
          const senders = (await backend.messages(first.sessionId))
            .filter((message) => message.messageType === 'user_query')
            .map((message) => message.senderId ?? null);
          expect(senders).to.deep.equal([null, bob]);
        }
      });

      it("every later turn names the records its own person could open of the earlier answers", async function () {
        // The in-memory store journals nothing of a chat's earlier turns.
        if (backend.messages === undefined) this.skip();
        const first = await sharedSession();
        await end(first.run);
        givenTo = (actorId) => ({ recordIds: [`rec-of-${actorId}`], read: ['rec-lacks'], mayLack: ['rec-lacks'], complete: true });
        const named = async (run: HarnessRun) =>
          (await backend.journal.readStream(run.orgId, run.sessionId, 0, 200))
            .filter((event) => event.type === 'x.pipeshub.history.labelled' && event.runId === run.runId)
            .map((event) => event.data?.['label']);
        const label = (actorId: string) => ({ complete: false, sources: [{ kind: 'indexed', recordId: `rec-of-${actorId}` }] });

        const again = await send(alice, { sessionId: first.sessionId });
        expect(await named(again.run)).to.deep.equal([label(alice)]);
        await end(again.run);
        const bobs = await send(bob, { sessionId: first.sessionId });
        expect(await named(bobs.run)).to.deep.equal([label(bob)]);
        await end(bobs.run);
        // A `/run` keeps no list on its answer, and the files it writes close with these all the same.
        const command = await send(alice, {
          sessionId: first.sessionId,
          input: {
            query: '/run ls',
            recordIds: [],
            filters: {},
            attachments: [],
            model: { chatMode: 'auto' },
            sandboxCommand: { timeoutS: 60 },
          } as SubmitDurableRun['input'],
        });
        expect(command.run.sourcesGiven).to.equal(undefined);
        expect(await named(command.run)).to.deep.equal([label(alice)]);
      });

      it('CA-3: with the org switch off, a collaborator is refused and nothing is written', async () => {
        const first = await sharedSession();
        await end(first.run);
        enabled = false;
        const before = await backend.journal.readStream(orgId, first.sessionId, 0, 200);
        const refused = await refusalOf(send(bob, { sessionId: first.sessionId }));
        expect(refused).to.be.instanceOf(HarnessSessionRoleRefusedError);
        expect((refused as HarnessSessionRoleRefusedError).code).to.equal(
          'COLLABORATOR_TURNS_DISABLED',
        );
        expect(await backend.journal.readStream(orgId, first.sessionId, 0, 200)).to.have.length(
          before.length,
        );
        expect(await h.service.getActive(orgId, first.sessionId)).to.equal(null);
      });

      it('CA-4: a viewer is refused read-only; a stranger and an unshared collaborator are not found', async () => {
        const first = await sharedSession();
        await end(first.run);
        await backend.share(orgId, first.sessionId, carol, 'read');
        const viewer = await refusalOf(send(carol, { sessionId: first.sessionId }));
        expect((viewer as HarnessSessionRoleRefusedError).code).to.equal('VIEWER_READ_ONLY');
        expect(await refusalOf(send(userId(), { sessionId: first.sessionId }))).to.be.instanceOf(
          HarnessNotFoundError,
        );
        await backend.unshare(orgId, first.sessionId, bob);
        expect(await refusalOf(send(bob, { sessionId: first.sessionId }))).to.be.instanceOf(
          HarnessNotFoundError,
        );
      });

      it('CA-5: the store checks the share in its own transaction (a revoked share admits nothing)', async () => {
        const first = await sharedSession();
        await end(first.run);
        await backend.unshare(orgId, first.sessionId, bob);
        const refused = await refusalOf(
          backend.admissionStore.admit(
            {
              orgId,
              actorId: bob,
              sessionId: first.sessionId,
              idempotencyKey: 'revoked',
              payloadHash: 'sha256:revoked',
              runId: randomUUID(),
              dispatchCommandId: 'dispatch:revoked',
              absoluteDeadlineAt: clock.now() + DEADLINE_MS,
              input: {
                query: 'q',
                recordIds: [],
                filters: {},
                attachments: [],
                model: { chatMode: 'auto' },
              },
              harnessMajor: 2,
              via: 'session',
              asCollaborator: true,
            },
            clock.now(),
          ),
        );
        expect(refused).to.be.instanceOf(HarnessNotFoundError);
        expect(await h.service.getActive(orgId, first.sessionId)).to.equal(null);
      });

      it('CA-7: the owner in a shared session gets sessionRole owner and an audience; a personal session neither', async () => {
        const personal = await send(alice);
        expect(personal.run.sessionRole).to.equal(undefined);
        expect(personal.run.requires?.features ?? []).to.not.include(SESSION_ROLES_FEATURE);
        expect((await admittedEvent(personal.run))?.data).to.not.have.property('sessionRole');
        expect(
          (await backend.executionStore.readClaimSubject(orgId, personal.run.runId))?.audience ?? null,
        ).to.equal(null);

        await backend.share(orgId, personal.sessionId, bob, 'write');
        await end(personal.run);
        const owned = await send(alice, { sessionId: personal.sessionId });
        expect(owned.run.sessionRole).to.equal('owner');
        expect((await admittedEvent(owned.run))?.data).to.deep.include({ sessionRole: 'owner' });
        expect(
          (await backend.executionStore.readClaimSubject(orgId, owned.run.runId))?.audience,
        ).to.deep.equal({
          sessionRole: 'owner',
          ownerRef: principalRefFor(alice),
          ownRuns: [personal.run.runId],
        });
      });

      it('CA-8: once a run in a shared context was admitted, every later run of the session requires session_roles', async () => {
        const first = await sharedSession();
        await end(first.run);
        const bobs = await send(bob, { sessionId: first.sessionId });
        await end(bobs.run);
        await backend.unshare(orgId, first.sessionId, bob);
        const later = await send(alice, { sessionId: first.sessionId });
        // Bob ran here: Alice's run still sees his turns as someone else's.
        expect(later.run.sessionRole).to.equal('owner');
        expect(later.run.requires?.features).to.include(SESSION_ROLES_FEATURE);
      });
    });

    describe('next_run (NR)', () => {
      const queuedInputs = async (run: HarnessRun) =>
        (await backend.journal.readStream(run.orgId, run.sessionId, 0, 200)).filter((event) =>
          event.type.startsWith('input.'),
        );

      it('NR-1: a message to someone else\'s running task waits; the running run is untouched', async () => {
        const first = await sharedSession();
        const waiting = await send(bob, { sessionId: first.sessionId });
        expect(waiting.nextRun?.position).to.equal(1);
        expect(waiting.run.runId).to.equal(first.run.runId);
        expect(waiting.run.input).to.equal(undefined);
        const active = (await h.service.getActive(orgId, first.sessionId)) as HarnessRun;
        expect(active.runId).to.equal(first.run.runId);
        expect(active.inputSeq).to.equal(undefined);
        expect(active.pendingInputs ?? []).to.deep.equal([]);
        expect(active.requires).to.deep.equal(first.run.requires);
        expect(await queuedInputs(first.run)).to.deep.equal([]);
        expect(await h.service.get(orgId, waiting.nextRun?.runId as string)).to.equal(null);
      });

      it('NR-2: the run\'s own actor still steers it', async () => {
        const first = await sharedSession();
        const steered = await send(alice, { sessionId: first.sessionId });
        expect(steered.queued).to.deep.equal({ messageSeq: 1 });
        expect(steered.nextRun).to.equal(undefined);
        const [queued] = await queuedInputs(first.run);
        expect(queued?.data!['by']).to.equal(principalRefFor(alice));
      });

      it('NR-3: the owner\'s message to a collaborator\'s running task waits too', async () => {
        const first = await sharedSession();
        await end(first.run);
        const bobs = await send(bob, { sessionId: first.sessionId });
        const waiting = await send(alice, { sessionId: first.sessionId });
        expect(waiting.nextRun?.position).to.equal(1);
        expect(await queuedInputs(bobs.run)).to.deep.equal([]);
      });

      it('NR-4 (F11 acceptance 2): when the run ends, the waiting message runs as its sender, in order', async () => {
        const first = await sharedSession(true);
        const fromBob = await send(bob, { sessionId: first.sessionId });
        const fromCarol = await send(carol, { sessionId: first.sessionId });
        expect([fromBob.nextRun?.position, fromCarol.nextRun?.position]).to.deep.equal([1, 2]);
        const drains = new NextRunService({
          store: backend.admissionStore,
          readmission: readmissionBy(admission),
          collaboratorTurns: { enabled: async () => enabled },
          clock,
        });
        expect(await drains.drain(orgId, first.sessionId)).to.equal('busy');

        await end(first.run);
        expect(await drains.drain(orgId, first.sessionId)).to.equal('admitted');
        const bobs = (await h.service.getActive(orgId, first.sessionId)) as HarnessRun;
        expect(bobs.runId).to.equal(fromBob.nextRun?.runId);
        expect(bobs.actorId).to.equal(bob);
        expect(bobs.sessionRole).to.equal('collaborator');
        expect((await admittedEvent(bobs))?.data).to.deep.include({
          principalRef: principalRefFor(bob),
          sessionRole: 'collaborator',
        });
        // Carol waits behind Bob now.
        expect(await drains.drain(orgId, first.sessionId)).to.equal('busy');
        await end(bobs);
        expect(await drains.drain(orgId, first.sessionId)).to.equal('admitted');
        const carols = (await h.service.getActive(orgId, first.sessionId)) as HarnessRun;
        expect([carols.runId, carols.actorId]).to.deep.equal([fromCarol.nextRun?.runId, carol]);
        await end(carols);
        expect(await drains.drain(orgId, first.sessionId)).to.equal('empty');
      });

      it('NR-4: the run\'s end drains on its own (the execution service\'s hook)', async () => {
        const first = await sharedSession();
        const waiting = await send(bob, { sessionId: first.sessionId });
        const drains = new NextRunService({
          store: backend.admissionStore,
          readmission: readmissionBy(admission),
          collaboratorTurns: { enabled: async () => true },
          clock,
        });
        h.service.onRunEnded((run) => drains.runEnded(run));
        await end(first.run);
        let admitted: HarnessRun | null = null;
        for (let tries = 0; tries < 100 && admitted === null; tries += 1) {
          await new Promise((resolve) => setTimeout(resolve, 20));
          admitted = await h.service.get(orgId, waiting.nextRun?.runId as string);
        }
        expect(admitted?.actorId).to.equal(bob);
      });

      it('NR-5: a retried message replays its place; a second drain admits nothing more', async () => {
        const first = await sharedSession();
        const request = { sessionId: first.sessionId, idempotencyKey: 'bob-1' };
        const waiting = await send(bob, request);
        const replay = await send(bob, request);
        expect(replay.nextRun).to.deep.equal(waiting.nextRun);
        expect(replay.created).to.equal(false);
        await end(first.run);
        const record = await backend.admissionStore.nextPending(orgId, first.sessionId);
        expect(record?.id).to.equal(waiting.nextRun?.id);
        const once = await backend.admissionStore.admit(drainCommand(record!), clock.now());
        const twice = await backend.admissionStore.admit(drainCommand(record!), clock.now());
        expect(once.created).to.equal(true);
        expect([twice.created, twice.run.runId]).to.deep.equal([false, once.run.runId]);
      });

      it('NR-6: a sender who lost the role is refused at the drain; the next in line proceeds', async () => {
        const first = await sharedSession(true);
        await send(bob, { sessionId: first.sessionId });
        const fromCarol = await send(carol, { sessionId: first.sessionId });
        await backend.unshare(orgId, first.sessionId, bob);
        await end(first.run);
        const drains = new NextRunService({
          store: backend.admissionStore,
          readmission: readmissionBy(admission),
          collaboratorTurns: { enabled: async () => true },
          clock,
        });
        expect(await drains.drain(orgId, first.sessionId)).to.equal('admitted');
        const active = (await h.service.getActive(orgId, first.sessionId)) as HarnessRun;
        expect([active.actorId, active.runId]).to.deep.equal([carol, fromCarol.nextRun?.runId]);
      });

      it('NR-6: with the switch turned off, a waiting collaborator message is refused at the drain', async () => {
        const first = await sharedSession();
        const waiting = await send(bob, { sessionId: first.sessionId });
        await end(first.run);
        const drains = new NextRunService({
          store: backend.admissionStore,
          readmission: readmissionBy(admission),
          collaboratorTurns: { enabled: async () => false },
          clock,
        });
        expect(await drains.drain(orgId, first.sessionId)).to.equal('empty');
        expect(await h.service.get(orgId, waiting.nextRun?.runId as string)).to.equal(null);
      });

      it('DUR3-F7: with the kill switch on, a waiting message is refused, never turned into a new durable run', async () => {
        const first = await sharedSession();
        const waiting = await send(bob, { sessionId: first.sessionId });
        await end(first.run);
        const drains = new NextRunService({
          store: backend.admissionStore,
          readmission: readmissionBy(admission),
          collaboratorTurns: { enabled: async () => true },
          clock,
          rollout: fixedRollout(() => KILL_SWITCH),
        });
        expect(await drains.drain(orgId, first.sessionId)).to.equal('empty');
        expect(await h.service.get(orgId, waiting.nextRun?.runId as string)).to.equal(null);
        expect(await h.service.getActive(orgId, first.sessionId)).to.equal(null);
        expect(await backend.admissionStore.nextPending(orgId, first.sessionId)).to.equal(null);
      });

      it('NR-7: steer-only from someone else waits as a next run; with no running task it is RUN_NOT_ACTIVE', async () => {
        const first = await sharedSession();
        const waiting = await send(bob, { sessionId: first.sessionId, steerOnly: true });
        expect(waiting.nextRun?.position).to.equal(1);
        await end(first.run);
        await backend.admissionStore.dropNextRuns(orgId, first.sessionId);
        const refused = await refusalOf(send(bob, { sessionId: first.sessionId, steerOnly: true }));
        expect(refused).to.be.instanceOf(HarnessConflictError);
        expect((refused as HarnessConflictError).code).to.equal('RUN_NOT_ACTIVE');
      });

      it('NR-8: a session whose drain was missed is found by the sweeper\'s look', async () => {
        const first = await sharedSession();
        await send(bob, { sessionId: first.sessionId });
        expect(await backend.admissionStore.drainable(10)).to.deep.equal([]);
        await end(first.run);
        expect(await backend.admissionStore.drainable(10)).to.deep.equal([
          { orgId, sessionId: first.sessionId },
        ]);
        const drains = new NextRunService({
          store: backend.admissionStore,
          readmission: readmissionBy(admission),
          collaboratorTurns: { enabled: async () => true },
          clock,
        });
        expect(await drains.drainDue(10)).to.equal(1);
        expect(await backend.admissionStore.drainable(10)).to.deep.equal([]);
      });

      it('NR-9: erasure drops a session\'s waiting messages', async () => {
        const first = await sharedSession();
        await send(bob, { sessionId: first.sessionId });
        expect(await backend.admissionStore.dropNextRuns(orgId, first.sessionId)).to.equal(1);
        expect(await backend.admissionStore.nextPending(orgId, first.sessionId)).to.equal(null);
      });
    });

    describe('confidentiality labels (P2.5a)', () => {
      const indexed = (recordId: string) => ({ kind: 'indexed' as const, recordId });
      const labelOf = (...ids: string[]): TurnLabel => ({ complete: true, sources: ids.map(indexed) });

      /** The run answers, its worker pinning `label` as its own work (none: an older worker). */
      const answer = async (
        admitted: RunAdmissionResult,
        label: TurnLabel | null,
        recalled: string[] = [],
        tool?: string,
      ): Promise<void> => {
        const run = await h.claim(admitted.run, 'worker-a');
        await h.service.commit({
          commandId: `answer-${run.runId}`,
          orgId: run.orgId,
          runId: run.runId,
          workerId: 'worker-a',
          attemptId: 'attempt-worker-a',
          fence: run.fence,
          events: [
            ...(tool !== undefined
              ? [
                  workerEvent('turn.started', { turn: 1 }),
                  workerEvent('model.response', {
                    messageRef: inlineContentRef(canonicalJsonBytes({ text: '', toolCalls: [{ id: 'c1', name: tool, args: {} }] })),
                    toolCalls: [{ callId: 'c1', modelName: tool, argsDigest: `sha256:${'c'.repeat(64)}` }],
                    usage: { inputTokens: 0, outputTokens: 0 },
                    provider: 'p',
                    transport: 't',
                  }),
                  workerEvent('x.pipeshub.tool.call_presented', {
                    callId: 'c1',
                    toolName: tool,
                    argsJson: '{}',
                    argsSummary: 'Used a tool',
                    displayName: 'Tool',
                  }),
                ]
              : []),
            ...(recalled.length > 0
              ? [
                  workerEvent(
                    'x.pipeshub.memory.recalled',
                    {
                      entries: recalled.map((memoryId) => ({
                        memoryId,
                        scope: 'session',
                        kind: 'fact',
                        label: { complete: true, sources: [], unnamedReads: false },
                      })),
                      chars: 10,
                      truncated: false,
                    },
                    { critical: false },
                  ),
                ]
              : []),
            workerEvent(
              'x.pipeshub.answer.finalized',
              {
                outcome: 'answered',
                answer: 'An answer.',
                partTexts: ['An answer.'],
                citations: [],
                confidence: null,
                ...(label !== null ? { label } : {}),
              },
              { critical: false },
            ),
          ],
          legacyEvents: [],
          transition: { status: 'completed', outcome: 'answer' },
          outbox: [],
        });
      };

      const visibleOf = async (admitted: RunAdmissionResult) =>
        (await backend.executionStore.readClaimSubject(orgId, admitted.run.runId))?.audience?.visibleRuns;

      const storedLabels = (sessionId: string, viewer: string) =>
        backend.admissionStore.labelledTurns!(orgId, sessionId, viewer);

      it('ST-1: a turn stores its own work joined with the run it saw before it', async () => {
        const first = await send(alice);
        await answer(first, labelOf('r1'));
        const second = await send(alice, { sessionId: first.sessionId });
        await answer(second, labelOf('r2'));
        expect(await storedLabels(first.sessionId, bob)).to.deep.equal([
          { id: second.run.runId, label: labelOf('r1', 'r2') },
          { id: first.run.runId, label: labelOf('r1') },
        ]);
      });

      it('ST-2: a turn whose worker pinned no label is unlabelled: it is never offered', async () => {
        const first = await send(alice);
        await answer(first, null);
        expect(await storedLabels(first.sessionId, bob)).to.deep.equal([]);
        expect(await backend.executionStore.historyLabels(first.run)).to.deep.equal([]);
      });

      it('ST-3: an unlabelled earlier turn makes every later one unknown', async () => {
        const first = await send(alice);
        await answer(first, null);
        const second = await send(alice, { sessionId: first.sessionId });
        expect(await backend.executionStore.historyLabels(second.run)).to.deep.equal([{ complete: false, sources: [] }]);
        await answer(second, labelOf('r2'));
        expect(await storedLabels(first.sessionId, bob)).to.deep.equal([]);
      });

      it('ST-7: a run after a pinned one never takes its stored label for everything that run saw', async () => {
        // The pinned run's own label leaves out the turns its host pinned, which a later run's model can still read
        // through its answer: the later run joins it as unknown.
        const first = await send(alice, { pinnedHistory: [{ role: 'user', content: 'a private earlier turn' }] } as never);
        expect(first.run.requires?.features).to.include('pinned_history');
        await answer(first, labelOf('r1'));
        const second = await send(alice, { sessionId: first.sessionId });
        expect(second.run.requires?.features ?? []).to.not.include('pinned_history');
        const joined = joinLabels(await backend.executionStore.historyLabels(second.run));
        expect(joined.complete).to.equal(false);
      });

      it('ST-6: a label that cannot be joined is unknown, and the run still ends', async () => {
        const first = await send(alice);
        const store = backend.executionStore;
        const original = store.historyLabels.bind(store);
        store.historyLabels = () => Promise.reject(new Error('store down'));
        try {
          await answer(first, labelOf('r1'));
        } finally {
          store.historyLabels = original;
        }
        expect((await h.service.get(orgId, first.run.runId))?.status).to.equal('completed');
        expect(await storedLabels(first.sessionId, bob)).to.deep.equal([]);
      });

      it('S2-1 (two users, readable): Alice\'s turn built only from records Bob can read reaches Bob\'s model', async () => {
        records.grant(`Bearer ${bob}`, 'r1');
        const first = await sharedSession();
        await answer(first, labelOf('r1'));
        const mine = await send(bob, { sessionId: first.sessionId });
        expect(await visibleOf(mine)).to.deep.equal([first.run.runId]);
        expect(records.queries.map((q) => q.authorization)).to.deep.equal([`Bearer ${bob}`]);
        const claimed = await h.claim(mine.run);
        expect(claimed.requires?.features).to.include(TURN_LABELS_FEATURE);
        const pinned = await backend.executionStore.readClaimSubject(orgId, mine.run.runId);
        const audience = (pinned?.pinned?.spec?.extensions?.['x.pipeshub'] as Record<string, unknown>)['audience'];
        expect(audience).to.deep.include({ visibleRuns: [first.run.runId] });
      });

      it("S2-1c: a turn whose stored answer's own steps do not allow it never reaches another person's model", async () => {
        records.grant(`Bearer ${bob}`, 'r1');
        const first = await sharedSession();
        await answer(first, labelOf('r1'));
        const second = await send(alice, { sessionId: first.sessionId });
        await answer(second, labelOf('r1'));
        const asked: unknown[] = [];
        counted = async (scope) => {
          const { signal: _signal, ...of } = scope;
          asked.push({ ...of, runIds: [...scope.runIds].sort() });
          return new Set([first.run.runId]);
        };
        const mine = await send(bob, { sessionId: first.sessionId });
        expect(await visibleOf(mine)).to.deep.equal([first.run.runId]);
        expect(asked).to.deep.equal([{ orgId, sessionId: first.sessionId, runIds: [first.run.runId, second.run.runId].sort() }]);
        await answer(mine, labelOf('r1'));
        // Not read: none.
        counted = async () => {
          throw new Error('the chat cannot be read');
        };
        expect(await visibleOf(await send(bob, { sessionId: first.sessionId }))).to.equal(undefined);
      });

      describe("what the stored answers say, for another person's model", () => {
        const as = <T>(work: () => Promise<T>): Promise<T> => asRequestUser({ orgId, userId: alice }, work);
        const answersOf = async (sessionId: string): Promise<string[]> =>
          (await as(() => getConversationRepository().listMessages(sessionId, { orgId })))
            .filter(({ dto }) => dto.messageType === 'bot_response')
            .map(({ dto }) => String(dto._id));
        /** Alice's next turn in the chat, answered; the clock moves, so the turns have an order. */
        const next = async (sessionId: string, tool?: string, over: Partial<SubmitDurableRun> = {}): Promise<string> => {
          clock.set(clock.now() + 10);
          const turn = await send(alice, { sessionId, ...over });
          await answer(turn, labelOf('r1'), [], tool);
          return turn.run.runId;
        };
        const givenToBob = async (sessionId: string): Promise<unknown> => {
          clock.set(clock.now() + 10);
          const asked = await send(bob, { sessionId });
          const given = await visibleOf(asked);
          await end(asked.run);
          return given;
        };
        /** A chat whose first turn, made with `tool`, is answered. */
        const chat = async (tool?: string): Promise<{ sessionId: string; first: string }> => {
          const { run, sessionId, ...rest } = await sharedSession();
          await answer({ run, sessionId, ...rest }, labelOf('r1'), [], tool);
          return { sessionId, first: run.runId };
        };

        beforeEach(function () {
          if (backend.messages === undefined) this.skip();
          records.grant(`Bearer ${bob}`, 'r1');
          counted = (scope) => as(() => countedAnswers(scope));
        });

        it('S2-1d: every turn passes while each answer is there and names what it used', async () => {
          const { sessionId, first } = await chat();
          const second = await next(sessionId);
          expect(await givenToBob(sessionId)).to.deep.equal([first, second].sort());
        });

        // The sub-agent here was never pinned: what it ran on can't be told, so its open call counts.
        for (const [status, how] of [['ok', 'answered passes'], ['error', 'failed without a record is kept back'], ['cancelled', 'was still open at its end is kept back']] as const)
          it(`S2-1n: a turn whose sub-agent's call ${how}, by the answer as it is stored`, async () => {
            const failed = status !== 'ok';
            const { sessionId, first } = await chat();
            clock.set(clock.now() + 10);
            const second = await send(alice, { sessionId });
            const childRunId = `child-of-${second.run.runId}`;
            const write = (streamId: string, runId: string, events: ReturnType<typeof workerEvent>[]) =>
              (backend.transact ?? ((work) => work(undefined as never)))(
                (tx) => (backend.journal as JournalStore<Tx>).append({ orgId, sessionId, streamId, runId, writer: 'worker', events }, tx),
                orgId,
              );
            await write(sessionId, second.run.runId, [workerEvent('child.spawned', { childRunId }), workerEvent('child.completed', { childRunId, status: 'ok' })]);
            await write(childRunId, childRunId, [
              workerEvent('tool.intent', { invocationId: 'i1', toolId: 'pipeshub@sql/execute_sql_query' }),
              workerEvent('tool.outcome', { invocationId: 'i1', status }),
              workerEvent('x.pipeshub.answer.finalized', { label: labelOf() }),
            ]);
            await answer(second, labelOf('r1'));
            const stored = (await as(() => getConversationRepository().listMessages(sessionId, { orgId })))
              .map(({ dto }) => dto as unknown as Record<string, unknown>)
              .find((row) => row['runId'] === second.run.runId && row['messageType'] === 'bot_response');
            expect((stored?.['sourcesRead'] as { complete?: unknown }).complete, 'its list').to.equal(!failed);
            expect((stored?.['parts'] as Array<Record<string, unknown>>).filter((part) => part['type'] === 'sub_agent').map((part) => part['parts'])).to.deep.equal([[]]);
            expect(await givenToBob(sessionId)).to.deep.equal(failed ? [first] : [first, second.run.runId].sort());
          });

        it('S2-1e: none after a removed answer passes, asked before or after its removal', async () => {
          const { sessionId } = await chat();
          clock.set(clock.now() + 10);
          const going = await send(alice, { sessionId });
          const [removed] = await answersOf(sessionId);
          expect(await as(() => getConversationRepository().retireMessages(sessionId, orgId, [removed!], alice))).to.equal(1);
          await answer(going, labelOf('r1'));
          await next(sessionId);
          expect(await givenToBob(sessionId)).to.equal(undefined);
        });

        it('S2-1f: none after an answer that was asked again passes: its run may have left more than the answer', async () => {
          const { sessionId, first } = await chat();
          const second = await next(sessionId);
          const messageId = (await answersOf(sessionId)).at(-1)!;
          const again = await next(sessionId, undefined, { regenerate: { messageId } });
          expect((await storedLabels(sessionId, bob)).map(({ id }) => id)).to.deep.equal([again, second, first]);
          expect(await givenToBob(sessionId)).to.deep.equal([first]);
        });

        it('S2-1g: an answer from before the turns a run may be given still decides for them', async () => {
          othersTurns = { visible: 2, judged: 10, timeoutMs: 5_000 };
          const used = await chat('jira__search_issues');
          await next(used.sessionId);
          await next(used.sessionId);
          expect(await givenToBob(used.sessionId), 'made with a tool nothing names').to.equal(undefined);

          const gone = await chat();
          await next(gone.sessionId);
          await next(gone.sessionId);
          const [removed] = await answersOf(gone.sessionId);
          await as(() => getConversationRepository().retireMessages(gone.sessionId, orgId, [removed!], alice));
          expect(await givenToBob(gone.sessionId), 'removed').to.equal(undefined);

          const whole = await chat();
          const last = [await next(whole.sessionId), await next(whole.sessionId)];
          expect(await givenToBob(whole.sessionId), 'only as many as a run may be given').to.deep.equal(last.sort());
        });

        it('S2-1h: a chat with as many turns as are judged passes none', async () => {
          const { sessionId } = await chat();
          await next(sessionId);
          await next(sessionId);
          const ids = (await storedLabels(sessionId, bob)).map(({ id }) => id);
          expect(ids).to.have.length(3);
          expect(await backend.admissionStore.labelledRunIds!(orgId, sessionId, bob, 2)).to.deep.equal(ids.slice(0, 2));
          expect(await backend.admissionStore.labelledRunIds!(orgId, sessionId, alice, 9)).to.deep.equal([]);
          expect(await backend.admissionStore.labelledRunIds!(userId(), sessionId, bob, 9), 'another org').to.deep.equal([]);
          othersTurns = { visible: 1, judged: 3, timeoutMs: 5_000 };
          expect(await givenToBob(sessionId)).to.equal(undefined);
        });

        describe('in a chat with an answer no run of its own made', () => {
          const row = (over: object): NewMessage =>
            ({ messageType: 'bot_response', content: 'An answer.', contentFormat: 'MARKDOWN', ...over }) as unknown as NewMessage;
          const add = (sessionId: string, message: NewMessage) =>
            as(() => getConversationRepository().appendMessages(sessionId, orgId, [message]));
          const holdsOther = (sessionId: string, org = orgId) => backend.admissionStore.holdsOtherAnswers!(org, sessionId);

          for (const [what, message] of [
            ['a fork (copied, no run)', row({ copied: true })],
            ["a fork's question", row({ messageType: 'user_query', copied: true })],
            ["a stand-in for another person's turn", row({ messageType: 'user_query', foreignTurn: true })],
            ["an old fork: unmarked, naming the source chat's run", row({ runId: 'run-of-the-source' })],
            ['an answer from before durable runs', row({})],
          ] as const) {
            it(`S2-1j: none passes: ${what}`, async () => {
              const { sessionId, first } = await chat();
              expect(await holdsOther(sessionId)).to.equal(false);
              expect(await givenToBob(sessionId), 'before').to.deep.equal([first]);
              await add(sessionId, message);
              expect(await holdsOther(sessionId)).to.equal(true);
              expect(await givenToBob(sessionId)).to.equal(undefined);
            });
          }

          it('S2-1k: none passes once the answer of a Compare branch was chosen', async () => {
            const { sessionId, first } = await chat();
            clock.set(clock.now() + 10);
            await answer(await send(alice, { sessionId }), null);
            expect(await givenToBob(sessionId), 'before').to.deep.equal([first]);
            await as(async () => {
              const repo = getConversationRepository();
              const actor = { userId: alice, orgId };
              const parent = (await repo.findOwned({ kind: 'chat' }, sessionId, actor))!;
              const rows = await repo.listMessages(sessionId, { orgId });
              // Bob's last question goes first: a choice never replaces what someone else wrote.
              const mine = rows.filter(({ dto }) => dto.seq <= rows[3]!.dto.seq);
              await repo.deleteMessages(rows.slice(4).map(({ dto }) => dto._id), orgId, undefined, sessionId);
              const { conversation: branch } = await createCompareBranch(parent, mine[2]!.dto, alice, orgId);
              await repo.appendMessages(branch._id, orgId, [
                row({ messageType: 'user_query', content: 'asked in the branch' }),
                row({ runId: 'run-of-the-branch', label: labelOf('r1') }),
              ]);
              expect(await replaceTurnWithBranch(parent, branch, 2)).to.equal(2);
            });
            expect(await givenToBob(sessionId)).to.equal(undefined);
          });

          it('S2-1l: an answer in another chat or of another org, and a question or an error that names no run, change nothing', async () => {
            const { sessionId, first } = await chat();
            const other = await chat();
            await add(other.sessionId, row({ copied: true }));
            await add(sessionId, row({ messageType: 'error' }));
            await add(sessionId, row({ messageType: 'user_query' }));
            expect(await holdsOther(sessionId)).to.equal(false);
            expect(await holdsOther(other.sessionId, userId()), 'asked for another org').to.equal(false);
            expect(await givenToBob(sessionId)).to.deep.equal([first]);
          });

          it('S2-1m: none passes when it cannot be read', async () => {
            const { sessionId } = await chat();
            const read = sinon.stub(backend.admissionStore, 'holdsOtherAnswers').rejects(new Error('no answer'));
            try {
              expect(await givenToBob(sessionId)).to.equal(undefined);
            } finally {
              read.restore();
            }
          });
        });

        it('S2-1i: none passes when the answers are not read in time, and the read stops', async () => {
          const { sessionId } = await chat();
          let stopped: AbortSignal | undefined;
          counted = ({ signal }) => {
            stopped = signal;
            return new Promise(() => undefined);
          };
          othersTurns = { visible: 100, judged: 500, timeoutMs: 50 };
          expect(await givenToBob(sessionId)).to.equal(undefined);
          expect(stopped?.aborted).to.equal(true);
        });
      });

      it('S2-1b: a turn whose host pinned its earlier turns is never passed whole to another person\'s later run', async () => {
        // Its stored label counts its own work only, never the turns its host pinned: a check of that label cannot
        // say Bob may read what its answer built on.
        records.grant(`Bearer ${bob}`, 'r1');
        const first = await sharedSession();
        await answer(first, labelOf('r1'));
        const pinned = await send(alice, {
          sessionId: first.sessionId,
          pinnedHistory: [{ role: 'user_query', content: 'a private earlier turn' }],
        } as never);
        expect(pinned.run.requires?.features).to.include('pinned_history');
        await answer(pinned, labelOf('r1'));
        const mine = await send(bob, { sessionId: first.sessionId });
        expect(await visibleOf(mine)).to.deep.equal([first.run.runId]);
      });

      it('S2-2 (two users, not readable): a turn from a record Bob cannot read, an unlabelled one and an incomplete one stay stubs', async () => {
        records.grant(`Bearer ${bob}`, 'r1');
        const first = await sharedSession();
        await answer(first, labelOf('r1', 'r-secret'));
        const unlabelled = await send(alice, { sessionId: first.sessionId });
        await answer(unlabelled, null);
        const mine = await send(bob, { sessionId: first.sessionId });
        expect(await visibleOf(mine)).to.equal(undefined);
        expect(mine.run.requires?.features).to.not.include(TURN_LABELS_FEATURE);

        const incomplete = await sharedSession();
        await answer(incomplete, { complete: false, sources: [] });
        const again = await send(bob, { sessionId: incomplete.sessionId });
        expect(await visibleOf(again)).to.equal(undefined);
      });

      it('S2-3 (revocation): access removed after a turn that saw Alice\'s means the next admission stubs it', async () => {
        records.grant(`Bearer ${bob}`, 'r1');
        const first = await sharedSession();
        await answer(first, labelOf('r1'));
        const seen = await send(bob, { sessionId: first.sessionId });
        expect(await visibleOf(seen)).to.deep.equal([first.run.runId]);
        await answer(seen, labelOf('r-bob'));
        records.revoke(`Bearer ${bob}`, 'r1');
        const next = await send(bob, { sessionId: first.sessionId });
        expect(await visibleOf(next)).to.equal(undefined);
      });

      describe('answers built on memory (ADR-MEM-06 E4, the reader check)', () => {
        it('M-1: a turn stores the memories its model was given; another participant\'s run sees it only while they pass', async () => {
          const first = await sharedSession();
          await holders.keep(orgId, 'mem-private', alice, userId());
          await answer(first, labelOf(), ['mem-private']);
          expect(await storedLabels(first.sessionId, bob)).to.deep.equal([
            { id: first.run.runId, label: { ...labelOf(), memories: ['mem-private'] } },
          ]);
          const mine = await send(bob, { sessionId: first.sessionId });
          expect(await visibleOf(mine)).to.equal(undefined);
        });

        it('M-2: a memory learned in the conversation the reader takes part in passes; erased, it never does', async () => {
          const first = await sharedSession();
          await holders.keep(orgId, 'mem-here', alice, first.sessionId);
          await answer(first, labelOf(), ['mem-here']);
          const seen = await send(bob, { sessionId: first.sessionId });
          expect(await visibleOf(seen)).to.deep.equal([first.run.runId]);
          await answer(seen, labelOf());
          await holders.erase(orgId, 'mem-here');
          const next = await send(bob, { sessionId: first.sessionId });
          expect(await visibleOf(next)).to.equal(undefined);
        });

        it('M-3: a restatement two turns later carries the memory with it, and stays a stub', async () => {
          const first = await sharedSession();
          await holders.keep(orgId, 'mem-private', alice, userId());
          await answer(first, labelOf(), ['mem-private']);
          const second = await send(alice, { sessionId: first.sessionId });
          await answer(second, labelOf());
          const third = await send(alice, { sessionId: first.sessionId });
          await answer(third, labelOf());
          const stored = await storedLabels(first.sessionId, bob);
          expect(stored.map((turn) => turn.label?.memories)).to.deep.equal([
            ['mem-private'],
            ['mem-private'],
            ['mem-private'],
          ]);
          const mine = await send(bob, { sessionId: first.sessionId });
          expect(await visibleOf(mine)).to.equal(undefined);
        });
      });

      it('ST-4: in a shared context a turn joins its own latest run and its visible runs, never an unseen one', async () => {
        records.grant(`Bearer ${bob}`, 'r1');
        const first = await sharedSession();
        await answer(first, labelOf('r1'));
        const hidden = await send(alice, { sessionId: first.sessionId });
        await answer(hidden, labelOf('r-secret'));
        const mine = await send(bob, { sessionId: first.sessionId });
        expect(await visibleOf(mine)).to.deep.equal([first.run.runId]);
        await answer(mine, labelOf('r-bob'));
        const stored = await storedLabels(first.sessionId, alice);
        expect(stored).to.deep.equal([{ id: mine.run.runId, label: labelOf('r-bob', 'r1') }]);
      });

      it('S2-4: a next run drained without a credential lists no visible run', async () => {
        records.grant(`Bearer ${bob}`, 'r1');
        const first = await sharedSession();
        await answer(first, labelOf('r1'));
        const active = await send(alice, { sessionId: first.sessionId });
        const waiting = await send(bob, { sessionId: first.sessionId });
        expect(waiting.nextRun).to.not.equal(undefined);
        await end(active.run);
        const drains = new NextRunService({
          store: backend.admissionStore,
          readmission: readmissionBy(admission),
          collaboratorTurns: { enabled: async () => true },
          clock,
        });
        expect(await drains.drain(orgId, first.sessionId)).to.equal('admitted');
        const drained = (await h.service.getActive(orgId, first.sessionId)) as HarnessRun;
        expect(drained.actorId).to.equal(bob);
        const subject = await backend.executionStore.readClaimSubject(orgId, drained.runId);
        expect(subject?.audience?.visibleRuns).to.equal(undefined);
      });

      it('S2-5: a personal session checks nothing and pins no audience', async () => {
        const first = await send(alice);
        await answer(first, labelOf('r1'));
        const second = await send(alice, { sessionId: first.sessionId });
        expect(records.queries).to.deep.equal([]);
        expect(await backend.executionStore.readClaimSubject(orgId, second.run.runId)).to.not.have.nested.property(
          'audience.visibleRuns',
        );
        expect(second.run.requires?.features).to.not.include(TURN_LABELS_FEATURE);
      });
    });
  });
}
