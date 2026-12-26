/**
 * ExecutionStore contract, part of `describeExecutionStoreContract`. A run that goes on after a wait reads the chat's
 * earlier turns it was admitted with again, so its claim asks the conversation module's check again: when something it
 * was given may not be told to its actor any more, the run ends and they ask again. Everything else goes on.
 */
import { expect } from 'chai';
import { ChildRunService } from '../../../../../src/modules/agent-harness/application/child-run-service';
import type { SenderHistory } from '../../../../../src/modules/agent-harness/application/sender-history';
import { InteractionService } from '../../../../../src/modules/agent-harness/application/interaction-service';
import { JournalService } from '../../../../../src/modules/agent-harness/application/journal-service';
import { ExecutionService } from '../../../../../src/modules/agent-harness/application/execution-service';
import { HarnessUnavailableError } from '../../../../../src/modules/agent-harness/domain/errors';
import { APPROVAL_WAIT_ENV, HarnessRun } from '../../../../../src/modules/agent-harness/domain/execution';
import { inlineContentRef } from '../../../../../src/modules/agent-harness/domain/run-content';
import { principalRefFor } from '../../../../../src/modules/agent-harness/domain/run-spec';
import { ExecutionStore } from '../../../../../src/modules/agent-harness/ports/execution-store';
import { agentDefinition } from '../agent-definition';
import { testCipher } from '../data-protection';
import { workerEvent } from '../journal-fixtures';
import { HARNESS_ENABLED } from '../rollout';
import { ContractHarness, DURABLE_CAPABILITIES, START, conflictCode } from './harness';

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
        events,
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
        destination: { key: `sha256:${'2'.repeat(64)}` },
      });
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
    const working = async (check: SenderHistory = OPEN): Promise<HarnessRun> => {
      const turn = { agentKey: 'agent-1', authorization: 'Bearer user', deadlineMs: 24 * HOUR };
      h.setSenderHistory(async () => check);
      const first = await h.admit(turn);
      await commit(await h.claim(first.run, 'worker-0', LEASE), 'done', { status: 'completed', outcome: 'answer' });
      const { run } = await h.admit({ ...turn, sessionId: first.sessionId });
      return h.claim(run, 'worker-a', LEASE);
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
      ['its approval was answered', async (run) => void (await answer(await ask(run)))],
      // As `ConversationGrantReach` answers it for a grant given in another run of the chat.
      ['a grant saved for the chat answered it', async (run) => void (await answer(await ask(run), { scope: 'conversation', by: principalRefFor(run.actorId) }))],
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
        const claimed = await h.claim(await get(run), 'worker-b', LEASE);
        expect(claimed.status).to.equal('running');
        await commit(claimed, 'done', { status: 'completed', outcome: 'answer' });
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

    /** `h.service` over a store that says the run was given the answer of another person's run. */
    const givenAnothers = (): ExecutionService =>
      new ExecutionService({
        store: new Proxy(h.backend.executionStore, {
          get: (target, property) => {
            const value = Reflect.get(target, property) as unknown;
            if (property === 'readClaimSubject')
              return async (orgId: string, runId: string) => {
                const subject = await target.readClaimSubject(orgId, runId);
                return subject === null
                  ? null
                  : { ...subject, audience: { sessionRole: 'owner', ownerRef: 'p_actor', ownRuns: [], visibleRuns: ['run-of-carol'] } };
              };
            return typeof value === 'function' ? (value as (...args: unknown[]) => unknown).bind(target) : value;
          },
        }) as ExecutionStore,
        journal: h.backend.journal,
        journals: new JournalService(h.backend.payloads, testCipher()),
        history: h.backend.history ?? null,
        inputs: h.backend.inputs ?? null,
        capabilities: DURABLE_CAPABILITIES,
        senderHistory: () => async () => checkNow(),
      });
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

    describe('before a decision sets it going', () => {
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
