/**
 * ExecutionStore contract, part of `describeExecutionStoreContract`. A run that goes on after a wait reads the chat's
 * earlier turns it was admitted with again, so its claim asks the conversation module's check again: when something it
 * was given may not be told to its actor any more, the run ends and they ask again. Everything else goes on.
 */
import { randomUUID } from 'crypto';
import { expect } from 'chai';
import { withAdmittedHistoryCheck } from '../../../../../src/modules/agent-harness/application/admitted-history-check';
import { RunAdmissionService } from '../../../../../src/modules/agent-harness/application/run-admission-service';
import { ChildRunService } from '../../../../../src/modules/agent-harness/application/child-run-service';
import type { SenderHistory, SenderHistoryCheck } from '../../../../../src/modules/agent-harness/application/sender-history';
import { InteractionService } from '../../../../../src/modules/agent-harness/application/interaction-service';
import { JournalService } from '../../../../../src/modules/agent-harness/application/journal-service';
import {
  ADMISSION_CHECK_HOLDS_MS,
  CLAIM_NEXT_BUDGET_MS,
  CLAIM_NEXT_CANDIDATES,
  ExecutionService,
  HISTORY_CHECK_BACKOFF_MS,
} from '../../../../../src/modules/agent-harness/application/execution-service';
import { knowledgeLimitOf, runWithRequestContext } from '../../../../../src/libs/context/request-context';
import { HarnessUnavailableError } from '../../../../../src/modules/agent-harness/domain/errors';
import { APPROVAL_WAIT_ENV, HarnessRun, INTERACTIVE_CLAIM_DEADLINE_MS, NOT_STARTED } from '../../../../../src/modules/agent-harness/domain/execution';
import { inlineContentRef } from '../../../../../src/modules/agent-harness/domain/run-content';
import { principalRefFor } from '../../../../../src/modules/agent-harness/domain/run-spec';
import { ClaimSubject, ExecutionStore } from '../../../../../src/modules/agent-harness/ports/execution-store';
import { agentDefinition } from '../agent-definition';
import { testCipher } from '../data-protection';
import { workerEvent } from '../journal-fixtures';
import { fixedRollout, HARNESS_ENABLED } from '../rollout';
import { ContractHarness, DURABLE_CAPABILITIES, START, Tenant, conflictCode } from './harness';

const HOUR = 60 * 60_000;
const LEASE = 60_000;
const INTERACTION = 'ix.approve.t2.0';
const GIVEN = { recordIds: [], complete: true };
const OPEN: SenderHistory = { given: GIVEN, shownRuns: [] };
/** Two earlier answers, the ones named left out of what the run is given. */
const leavingOut = (...left: string[]): SenderHistory => ({
  given: GIVEN,
  shownRuns: [],
  withheld: {
    turns: ['one', 'two'].flatMap((n) => [
      { role: 'user_query', content: `question ${n}` },
      { role: 'bot_response', content: left.includes(n) ? '' : `answer ${n}` },
    ]),
    key: `key-${left.join('-')}`.padEnd(32, '0'),
  },
});

export function describeGivenHistoryCases(harness: () => ContractHarness): void {
  describe('a run that goes on after a wait, and what it was given of its chat', () => {
    let h: ContractHarness;
    let savedApprovalWait: string | undefined;
    beforeEach(() => {
      h = harness();
      h.setRollout({ ...HARNESS_ENABLED, harnessMajor: 2 as const });
      h.setAgentDefinition((agentKey) => agentDefinition({ agentKey, maxChildren: 1 }));
      savedApprovalWait = process.env[APPROVAL_WAIT_ENV];
      process.env[APPROVAL_WAIT_ENV] = '1';
    });
    afterEach(() => {
      if (savedApprovalWait === undefined) delete process.env[APPROVAL_WAIT_ENV];
      else process.env[APPROVAL_WAIT_ENV] = savedApprovalWait;
    });

    const get = async (run: HarnessRun): Promise<HarnessRun> => (await h.service.get(run.orgId, run.runId))!;
    const commit = (run: HarnessRun, name: string, transition?: Record<string, unknown>, events: Parameters<typeof h.service.commit>[0]['events'] = []) =>
      h.service.commit({
        commandId: `${run.runId}:${name}`,
        orgId: run.orgId,
        runId: run.runId,
        workerId: run.workerId as string,
        attemptId: run.attemptId as string,
        fence: run.fence,
        events: events as never,
        legacyEvents: [],
        ...(transition !== undefined ? { transition: transition as never } : {}),
        outbox: [],
      });
    const askEvent = () =>
      workerEvent('interaction.requested', { interactionId: INTERACTION, kind: 'approval', bindingDigest: `sha256:${'1'.repeat(64)}` });
    /** What the worker says of the ask: it may be allowed for the whole chat. */
    const explained = () =>
      workerEvent('interaction.explained', {
        interactionId: INTERACTION,
        rule: 'flow_external_write',
        conversationGrant: true,
        toolId: 'slack@default/send_message',
        destination: { label: '#sales', key: `sha256:${'2'.repeat(64)}` },
        sensitivity: 'private',
        sources: [],
        moreSources: 0,
      }, { critical: false });
    const ask = async (run: HarnessRun): Promise<HarnessRun> => {
      await commit(run, 'ask', undefined, [explained(), askEvent()]);
      const { run: waiting } = await commit(run, 'suspend', {
        status: 'waiting_approval',
        detail: { kind: 'suspend', reason: 'approval', interactionId: INTERACTION },
      });
      expect(waiting.status).to.equal('waiting_approval');
      return waiting;
    };
    const answer = (run: HarnessRun, over: Record<string, unknown> = {}) =>
      new InteractionService(h.service).resolve({
        orgId: run.orgId,
        runId: run.runId,
        interactionId: INTERACTION,
        decision: 'approved',
        channel: 'web',
        by: 'p_actor',
        commandId: `${run.runId}:decide`,
        ...over,
      });
    /** The second turn of a chat, working. */
    const working = async (check: SenderHistory = OPEN, person: Partial<Tenant> = {}): Promise<HarnessRun> =>
      h.claim(await queued(check, person), 'worker-a', LEASE);
    const queued = async (check: SenderHistory = OPEN, person: Partial<Tenant> = {}): Promise<HarnessRun> => {
      const turn = { ...person, agentKey: 'agent-1', authorization: 'Bearer user', deadlineMs: 24 * HOUR };
      h.setSenderHistory(async () => check);
      const first = await h.admit(turn);
      await commit(await h.claim(first.run, 'worker-0', LEASE), 'done', { status: 'completed', outcome: 'answer' });
      const { run } = await h.admit({ ...turn, sessionId: first.sessionId });
      return run;
    };
    const errorOf = async (run: HarnessRun): Promise<unknown> =>
      (await h.backend.journal.readRun(run.orgId, run.runId, 0, 100)).find((event) => event.type === 'run.failed')?.data?.['errorType'];
    const expectEnded = async (run: HarnessRun): Promise<void> => {
      expect((await get(run)).status).to.equal('failed');
      expect(await errorOf(run)).to.equal('history_changed');
    };

    const WAYS: Array<[string, (run: HarnessRun) => Promise<void>]> = [
      ['its worker was lost', async () => h.setNow(START + 2 * LEASE)],
      [
        'the child it joined ended',
        async (run) => {
          const children = new ChildRunService({
            runs: h.backend.executionStore,
            inputs: h.backend.inputs,
            children: h.backend.childRuns!,
            journals: new JournalService(h.backend.payloads, testCipher()),
          });
          const { childRunId } = await children.spawn(
            { orgId: run.orgId, runId: run.runId, workerId: run.workerId!, attemptId: run.attemptId!, fence: run.fence },
            { invocationId: 't1.0', goal: 'look it up', grants: {} },
          );
          await commit(run, 'join', { status: 'paused', detail: { kind: 'suspend', reason: 'join' } });
          const child = await h.claim((await h.service.get(run.orgId, childRunId))!, 'worker-c', LEASE);
          await commit(child, 'done', {
            status: 'completed',
            outcome: 'answer',
            childResult: { resultRef: inlineContentRef(Buffer.from('{"output":"found"}')), labels: { integrity: 'internal' } },
          });
        },
      ],
      [
        'nobody answered its approval in time',
        async (run) => {
          h.setNow((await ask(run)).absoluteDeadlineAt);
          expect(await h.service.sweep(10)).to.equal(1);
        },
      ],
      [
        'its approval was answered',
        async (run) => {
          await answer(await ask(run));
        },
      ],
      // As `ConversationGrantReach` answers it for a grant given in another run of the chat.
      [
        'a grant saved for the chat answered it',
        async (run) => {
          await answer(await ask(run), { scope: 'conversation', by: principalRefFor(run.actorId) });
        },
      ],
    ];
    for (const [way, wait] of WAYS) {
      it(`${way}, everything it was given still open: it goes on`, async () => {
        const run = await working();
        await wait(run);
        expect((await h.claim(await get(run), 'worker-b', LEASE)).status).to.equal('running');
      });

      it(`${way}, an earlier answer it was given closed since: it ends, and nobody claims it`, async () => {
        const run = await working();
        await wait(run);
        h.setSenderHistory(async () => leavingOut('one'));
        expect(await conflictCode(h.claim(await get(run), 'worker-b', LEASE))).to.equal('RUN_NOT_CLAIMABLE');
        await expectEnded(run);
      });
    }

    it('a check that cannot answer leaves it queued; it goes on once the check answers, and its deadline still ends it', async () => {
      for (const [ends, check] of [
        [false, async () => ({ ...leavingOut('one', 'two'), unchecked: true as const })],
        [true, async () => Promise.reject(new Error('conversation store down'))],
      ] as const) {
        h.setNow(START);
        const run = await working();
        await answer(await ask(run));
        h.setSenderHistory(check);
        expect(await conflictCode(h.claim(await get(run), 'worker-b', LEASE))).to.equal('RUN_NOT_CLAIMABLE');
        expect((await get(run)).status).to.equal('queued');
        // The poll moves on past it.
        expect(await h.service.claimNext({ role: 'dispatched', workerId: 'w', attemptId: 'attempt-w', leaseDurationMs: LEASE })).to.equal(null);
        if (ends) {
          h.setNow((await get(run)).absoluteDeadlineAt);
          await h.service.sweep(10);
          expect(await errorOf(run)).to.equal('deadline_exceeded');
          continue;
        }
        h.setSenderHistory(async () => OPEN);
        h.setNow(START + HISTORY_CHECK_BACKOFF_MS);
        const claimed = await h.claim(await get(run), 'worker-b', LEASE);
        expect(claimed.status).to.equal('running');
        await commit(claimed, 'done', { status: 'completed', outcome: 'answer' });
      }
    });

    const poll = () => h.service.claimNext({ role: 'dispatched', workerId: 'w', attemptId: 'attempt-w', leaseDurationMs: LEASE });

    it('runs whose check cannot answer never keep another organization waiting; they are tried again later', async () => {
      const { orgId } = h.newTenant();
      const stuck: HarnessRun[] = [];
      for (let n = 0; n < CLAIM_NEXT_CANDIDATES; n += 1) {
        const run = await working(OPEN, { ...h.newTenant(), orgId });
        await answer(await ask(run));
        stuck.push(run);
      }
      h.setNow(START + 1);
      const healthy = await working(OPEN, h.newTenant());
      await answer(await ask(healthy));
      h.setSenderHistory(async (query) => {
        if (query.orgId === orgId) throw new Error('conversation store down');
        return OPEN;
      });
      expect((await poll())?.run.runId).to.equal(healthy.runId);
      for (const run of stuck) expect((await get(run)).status).to.equal('queued');
      expect(await poll()).to.equal(null);
      h.setSenderHistory(async () => OPEN);
      h.setNow(START + 1 + HISTORY_CHECK_BACKOFF_MS);
      expect(stuck.map(({ runId }) => runId)).to.include((await poll())?.run.runId);
    });

    it('a check that never answers is given up on before the worker gives up on its claim', async function () {
      this.timeout(30_000);
      for (let n = 0; n < 2; n += 1) await answer(await ask(await working(OPEN, h.newTenant())));
      h.setSenderHistory(() => new Promise(() => undefined));
      const started = Date.now();
      expect(await poll()).to.equal(null);
      expect(Date.now() - started).to.be.lessThan(9_000);
    });

    it('one claim starts no further run once its checks took their time, whatever they said', async function () {
      this.timeout(30_000);
      const runs: HarnessRun[] = [];
      for (let n = 0; n < 3; n += 1) {
        const run = await working(OPEN, h.newTenant());
        await answer(await ask(run));
        runs.push(run);
      }
      h.setSenderHistory(async () => {
        await new Promise((resolve) => setTimeout(resolve, CLAIM_NEXT_BUDGET_MS / 2 + 100));
        return leavingOut('one');
      });
      expect(await poll()).to.equal(null);
      const statuses = await Promise.all(runs.map(async (run) => (await get(run)).status));
      expect(statuses.sort()).to.deep.equal(['failed', 'failed', 'queued']);
    });

    it('a run held for its admitted-history check stays held: a claim by id asks nothing, and nothing brings it nearer', async () => {
      const store = withAdmittedHistoryCheck(
        h.backend.admissionStore,
        () => async () => Promise.reject(new Error('node died')),
        async () => Promise.reject(new Error('node died')),
      );
      const runId = randomUUID();
      await new RunAdmissionService({ store, rollout: fixedRollout(), clock: h.clock, newId: () => runId })
        .submit({
          ...h.tenant,
          idempotencyKey: randomUUID(),
          deadlineMs: 24 * HOUR,
          input: { query: 'q', recordIds: [], filters: {}, attachments: [], model: { chatMode: 'auto' } },
        })
        .catch(() => undefined);
      const held = (await h.service.get(h.tenant.orgId, runId))!;
      let isAsked = false;
      h.setSenderHistory(async () => {
        isAsked = true;
        throw new Error('conversation store down');
      });
      h.setNow(START + ADMISSION_CHECK_HOLDS_MS);
      expect(await conflictCode(h.claim(held, 'worker-b', LEASE))).to.equal('RUN_NOT_CLAIMABLE');
      expect(isAsked).to.equal(false);
      expect(await h.backend.executionStore.putOff(held.orgId, runId, held.revision, HISTORY_CHECK_BACKOFF_MS)).to.equal(false);
      h.setNow(START + HOUR);
      expect(await poll()).to.equal(null);
      expect(await h.backend.executionStore.unclaimedRuns(INTERACTIVE_CLAIM_DEADLINE_MS, 10)).to.deep.equal([]);
      expect((await get(held)).notBefore).to.equal(held.notBefore);
    });

    it('a first claim that is put off still ends as not started at its claim deadline', async () => {
      const run = await queued();
      h.setSenderHistory(async () => Promise.reject(new Error('conversation store down')));
      h.setNow(START + ADMISSION_CHECK_HOLDS_MS + 5_000);
      expect(await conflictCode(h.claim(run, 'worker-a', LEASE))).to.equal('RUN_NOT_CLAIMABLE');
      expect(await get(run)).to.not.have.property('putOffSince');
      h.setNow(START + INTERACTIVE_CLAIM_DEADLINE_MS - 1);
      await h.service.sweep(10);
      expect((await get(run)).status).to.equal('queued');
      h.setNow(START + INTERACTIVE_CLAIM_DEADLINE_MS);
      await h.service.sweep(10);
      expect(await errorOf(run)).to.equal(NOT_STARTED);
    });

    it('once claimed, a run that yields counts from the end of its own wait, not from when it was put off', async () => {
      const run = await queued();
      h.setSenderHistory(async () => Promise.reject(new Error('conversation store down')));
      h.setNow(START + ADMISSION_CHECK_HOLDS_MS);
      expect(await conflictCode(h.claim(run, 'worker-a', LEASE))).to.equal('RUN_NOT_CLAIMABLE');
      h.setSenderHistory(async () => OPEN);
      const claimedAt = START + ADMISSION_CHECK_HOLDS_MS + HISTORY_CHECK_BACKOFF_MS;
      h.setNow(claimedAt);
      const until = claimedAt + 120_000;
      await commit(await h.claim(run, 'worker-a', LEASE), 'yield', {
        status: 'queued',
        detail: { kind: 'yield', reason: 'drain', notBefore: new Date(until).toISOString() },
      });
      const unclaimed = async () =>
        (await h.backend.executionStore.unclaimedRuns(INTERACTIVE_CLAIM_DEADLINE_MS, 10)).map(({ runId }) => runId);
      h.setNow(claimedAt + INTERACTIVE_CLAIM_DEADLINE_MS + 1_000);
      expect(await unclaimed()).to.not.include(run.runId);
      h.setNow(until + INTERACTIVE_CLAIM_DEADLINE_MS);
      expect(await unclaimed()).to.include(run.runId);
      // Put off again, it counts from that wait's end once more.
      h.setSenderHistory(async () => Promise.reject(new Error('conversation store down')));
      expect(await conflictCode(h.claim(run, 'worker-b', LEASE))).to.equal('RUN_NOT_CLAIMABLE');
      expect(await unclaimed()).to.include(run.runId);
    });

    it('a first claim long after the admission asks again; one soon after it does not', async () => {
      for (const [waitedMs, status] of [
        [ADMISSION_CHECK_HOLDS_MS - 1, 'running'],
        [ADMISSION_CHECK_HOLDS_MS, 'failed'],
      ] as const) {
        h.setNow(START);
        const run = await queued();
        h.setSenderHistory(async () => leavingOut('one'));
        h.setNow(START + waitedMs);
        await h.claim(run, 'worker-a', LEASE).catch(() => undefined);
        expect((await get(run)).status).to.equal(status);
      }
    });

    it('a claim of a run that still waits for a person never ends it', async () => {
      const run = await ask(await working());
      h.setSenderHistory(async () => leavingOut('one'));
      await conflictCode(h.claim(run, 'worker-b', LEASE));
      expect((await get(run)).status).to.equal('waiting_approval');
    });

    it('one admitted with an answer left out: the same or less left out goes on, one more ends it', async () => {
      const cases: Array<[string, SenderHistory, boolean]> = [
        ['the same', leavingOut('one'), true],
        ['access came back', leavingOut(), true],
        ['nothing left out any more', OPEN, true],
        ['another one instead', leavingOut('two'), false],
        ['one more', leavingOut('one', 'two'), false],
      ];
      for (const [name, now, goesOn] of cases) {
        h.setNow(START);
        const run = await working(leavingOut('one'));
        expect(run.historyWithheld, name).to.equal(true);
        await answer(await ask(run));
        h.setSenderHistory(async () => now);
        if (goesOn) {
          const claimed = await h.claim(await get(run), 'worker-b', LEASE);
          expect(claimed.status, name).to.equal('running');
          await commit(claimed, 'done', { status: 'completed', outcome: 'answer' });
        } else {
          expect(await conflictCode(h.claim(await get(run), 'worker-b', LEASE)), name).to.equal('RUN_NOT_CLAIMABLE');
          await expectEnded(run);
        }
      }
    });

    it('one admitted for a regenerate that left the only closed answer goes on: that answer is no turn of the chat now', async () => {
      const without: SenderHistory = { ...leavingOut('two') };
      without.withheld = { ...without.withheld!, turns: without.withheld!.turns.slice(0, 2) };
      const run = await working(without);
      await answer(await ask(run));
      h.setSenderHistory(async () => OPEN);
      expect((await h.claim(await get(run), 'worker-b', LEASE)).status).to.equal('running');
    });

    /** `h.service` over a store whose claim subjects read as `change` makes them. */
    const serviceWhere = (change: (subject: ClaimSubject) => ClaimSubject, check: SenderHistoryCheck): ExecutionService =>
      new ExecutionService({
        store: new Proxy(h.backend.executionStore, {
          get: (target, property) => {
            const value = Reflect.get(target, property) as unknown;
            if (property === 'readClaimSubject')
              return async (orgId: string, runId: string) => {
                const subject = await target.readClaimSubject(orgId, runId);
                return subject === null ? null : change(subject);
              };
            return typeof value === 'function' ? (value as (...args: unknown[]) => unknown).bind(target) : value;
          },
        }) as ExecutionStore,
        journal: h.backend.journal,
        journals: new JournalService(h.backend.payloads, testCipher()),
        history: h.backend.history ?? null,
        inputs: h.backend.inputs ?? null,
        capabilities: DURABLE_CAPABILITIES,
        clock: h.clock,
        senderHistory: () => check,
      });
    /** The run was given the answer of another person's run. */
    const givenAnothers = (): ExecutionService =>
      serviceWhere(
        (subject) => ({ ...subject, audience: { sessionRole: 'owner', ownerRef: 'p_actor', ownRuns: [], visibleRuns: ['run-of-carol'] } }),
        async () => checkNow(),
      );
    let checkNow: () => Promise<SenderHistory> | SenderHistory;

    it("another person's answer it was given: shown still, it goes on; hidden or gone, it ends; unknown, it waits", async () => {
      for (const [now, status] of [
        [{ given: GIVEN, shownRuns: ['run-of-carol', 'a-later-run'] }, 'running'],
        [{ given: GIVEN, shownRuns: ['a-later-run'], unchecked: true as const }, 'queued'],
        [{ given: GIVEN, shownRuns: ['a-later-run'] }, 'failed'],
      ] as const) {
        const run = await working();
        await answer(await ask(run));
        checkNow = () => now as unknown as SenderHistory;
        await givenAnothers()
          .claim({ orgId: run.orgId, runId: run.runId, workerId: 'worker-b', attemptId: 'attempt-b', leaseDurationMs: LEASE })
          .catch(() => undefined);
        expect((await get(run)).status).to.equal(status);
        if (status === 'failed') await expectEnded(run);
      }
    });

    it("a child that starts from an earlier engine's state is judged by what its parent was given; any other child goes on", async () => {
      const children = new ChildRunService({
        runs: h.backend.executionStore,
        inputs: h.backend.inputs,
        children: h.backend.childRuns!,
        journals: new JournalService(h.backend.payloads, testCipher()),
      });
      for (const [carries, now, status, isFirstClaim] of [
        [true, leavingOut('one'), 'failed', false],
        [true, OPEN, 'running', false],
        [false, leavingOut('one'), 'running', false],
        // Right after it was started: nothing was checked for it yet.
        [true, leavingOut('one'), 'failed', true],
        [true, OPEN, 'running', true],
        [false, leavingOut('one'), 'running', true],
      ] as const) {
        h.setNow(START);
        const run = await working();
        const { childRunId } = await children.spawn(
          { orgId: run.orgId, runId: run.runId, workerId: run.workerId!, attemptId: run.attemptId!, fence: run.fence },
          { invocationId: 't1.0', goal: 'fix it', grants: {} },
        );
        const queued = (await h.service.get(run.orgId, childRunId))!;
        const child = isFirstClaim ? queued : await h.claim(queued, 'worker-c', LEASE);
        if (!isFirstClaim) h.setNow(START + 2 * LEASE);
        await serviceWhere((subject) => {
          if (!carries || subject.run.runId !== childRunId) return subject;
          const spec = subject.pinned!.spec as { extensions?: Record<string, unknown> };
          const own = spec.extensions?.['x.pipeshub'] as Record<string, unknown> | undefined;
          return {
            ...subject,
            pinned: { ...subject.pinned!, spec: { ...spec, extensions: { ...spec.extensions, 'x.pipeshub': { ...own, engineCarry: { runId: 'run-before' } } } } as never },
          };
        }, async () => now)
          .claim({ orgId: child.orgId, runId: childRunId, workerId: 'worker-d', attemptId: 'attempt-d', leaseDurationMs: LEASE })
          .catch(() => undefined);
        expect((await get(child)).status).to.equal(status);
        if (status === 'failed') await expectEnded(child);
      }
    });

    describe('before a decision sets it going', () => {
      it('a decision with a token limited to some knowledge never ends it; the next claim asks as the person', async () => {
        for (const isLost of [false, true]) {
          const run = await ask(await working());
          // What the limit leaves out reads as closed while the request of the person's token is under way.
          h.setSenderHistory(async ({ actorId }) =>
            isLost || knowledgeLimitOf(actorId) !== undefined ? leavingOut('one') : OPEN,
          );
          await runWithRequestContext(
            { rootId: 'r', userId: run.actorId, knowledgeLimit: { apps: ['app-1'], recordGroups: [], records: [] } },
            async () => {
              await h.service.recheckHistory(run.orgId, run.runId, async () => false);
              await answer(run);
            },
          );
          expect((await get(run)).status).to.equal('queued');
          await h.claim(await get(run), 'worker-b', LEASE).catch(() => undefined);
          if (isLost) await expectEnded(run);
          else expect((await get(run)).status).to.equal('running');
        }
      });

      it('one a worker still holds ends too: the worker’s next commit is refused', async () => {
        const run = await working();
        await commit(run, 'ask', undefined, [askEvent()]);
        h.setSenderHistory(async () => leavingOut('one'));
        expect(await conflictCode(h.service.recheckHistory(run.orgId, run.runId))).to.equal('RUN_ENDED');
        await expectEnded(run);
        expect(await commit(run, 'next').then(() => 'taken', () => 'refused')).to.equal('refused');
      });

      it("another person's answer that does not pass with the person's own credential ends it; everything open, it stays", async () => {
        checkNow = () => ({ given: GIVEN, shownRuns: ['run-of-carol'] });
        const run = await ask(await working());
        await givenAnothers().recheckHistory(run.orgId, run.runId, async (runIds) => runIds.includes('run-of-carol'));
        expect((await get(run)).status).to.equal('waiting_approval');
        expect(await conflictCode(givenAnothers().recheckHistory(run.orgId, run.runId, async () => false))).to.equal('RUN_ENDED');
        await expectEnded(run);
      });

      it('a check that cannot answer refuses the decision and leaves the ask open', async () => {
        const run = await ask(await working());
        h.setSenderHistory(async () => ({ ...leavingOut('one'), unchecked: true }));
        const refused = await h.service.recheckHistory(run.orgId, run.runId).catch((error: unknown) => error);
        expect(refused).to.be.instanceOf(HarnessUnavailableError);
        expect((await get(run)).status).to.equal('waiting_approval');
      });
    });
  });
}
