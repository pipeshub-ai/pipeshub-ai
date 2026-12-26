/**
 * What a turn's model is given of its sender's own earlier answers. Before a turn of an existing chat is admitted, the
 * conversation module says which earlier turns its sender may still be told (`SenderHistoryCheck`). When it leaves
 * something out, the run carries exactly what it gave, and requires the worker that reads nothing else of the
 * session (`pinned_history`), so neither the journal nor an engine's earlier conversation brings the rest back. A check
 * that fails admits nothing.
 */
import { broughtWithQuestion } from '../../../src/modules/enterprise_search/utils/stored-scope';
import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { InMemoryExecutionStore } from '../../../src/modules/agent-harness/adapters/in-memory-execution-store';
import {
  RunAdmissionService,
  SubmitDurableRun,
} from '../../../src/modules/agent-harness/application/run-admission-service';
import {
  SenderHistoryCheck,
  withoutOthersEngineState,
} from '../../../src/modules/agent-harness/application/sender-history';
import {
  AdmitRunCommand,
  pinnedByHost,
  pinnedTurnConflicts,
  pinsHistory,
  sourcesGivenAsRead,
  withoutWithheldHistory,
} from '../../../src/modules/agent-harness/domain/admission';
import { HarnessUnavailableError, HistoryUncheckedError } from '../../../src/modules/agent-harness/domain/errors';
import { HarnessRun } from '../../../src/modules/agent-harness/domain/execution';
import { JournalEvent } from '../../../src/modules/agent-harness/domain/journal';
import { PINNED_HISTORY_FEATURE, principalRefFor } from '../../../src/modules/agent-harness/domain/run-spec';
import { principalWorkspaceId, withheldWorkspaceId } from '../../../src/modules/agent-harness/domain/workspace';
import { agentDefinition, grantingAccess } from './support/agent-definition';
import { fixedRollout, HARNESS_ENABLED } from './support/rollout';

const TURNS = [
  { role: 'user_query', content: 'what is the budget?' },
  { role: 'bot_response', content: '' },
];

const GIVEN = { recordIds: ['rec-2'], complete: true };
const LEFT_OUT = { withheld: { turns: TURNS, key: 'a'.repeat(32) }, given: GIVEN };

describe("a turn whose sender can't open a source of an earlier answer now", () => {
  afterEach(() => sinon.restore());

  const world = (check?: SenderHistoryCheck) => {
    const store = new InMemoryExecutionStore();
    const service = new RunAdmissionService({
      store,
      rollout: fixedRollout(() => ({ ...HARNESS_ENABLED, harnessMajor: 2 })),
      agentAccess: grantingAccess((agentKey) => agentDefinition({ agentKey })),
      senderHistory: () => check,
      questionSources: broughtWithQuestion,
    });
    const submit = async (query: string, over: Partial<SubmitDurableRun> = {}) => {
      const outcome = await service.submit({
        orgId: 'org-1',
        actorId: 'user-1',
        idempotencyKey: `k-${query}`,
        deadlineMs: 9_000,
        input: { query, recordIds: [], filters: {}, attachments: [], model: { chatMode: 'auto' } },
        ...over,
      });
      if (outcome.route !== 'durable') expect.fail('expected durable');
      return outcome.admission;
    };
    const end = async (run: HarnessRun): Promise<void> => {
      await store.control({
        orgId: run.orgId,
        runId: run.runId,
        expectedRevision: (await store.get(run.orgId, run.runId))!.revision,
        action: 'cancel',
        by: principalRefFor(run.actorId),
        commandId: `end-${run.runId}`,
        dispatchCommandId: `end-${run.runId}:dispatch`,
      });
    };
    return { store, service, submit, end };
  };

  it('the run carries exactly the turns the check gave, and requires a worker that reads nothing else', async () => {
    const check = sinon.stub().resolves(LEFT_OUT);
    const { submit, end } = world(check);
    const first = await submit('first');
    expect(check.called, 'a new chat has no earlier turns to check').to.equal(false);
    // Said, not left out: its answer was given none, and a copy of it is read as such.
    expect(first.run.sourcesGiven).to.deep.equal({ recordIds: [], complete: true });
    await end(first.run);

    const { run } = await submit('repeat your last answer', { sessionId: first.sessionId });

    expect(check.calledOnceWithExactly({ orgId: 'org-1', actorId: 'user-1', sessionId: first.sessionId })).to.equal(true);
    expect(run.input?.previousConversations).to.deep.equal(TURNS);
    expect(run.requires?.features).to.include(PINNED_HISTORY_FEATURE);
    expect(run.historyWithheld).to.equal(true);
    expect(run.sourcesGiven).to.deep.equal(GIVEN);
    // To everyone but its model it is an ordinary turn of the chat, not a turn its host made its asker's alone.
    expect([pinsHistory(run), pinnedByHost(run)]).to.deep.equal([true, false]);
  });

  it('nothing left out, or no check bound: admitted as any turn', async () => {
    for (const check of [sinon.stub().resolves({ given: GIVEN }), sinon.stub().resolves(null), undefined]) {
      const { submit, end } = world(check);
      const first = await submit('first');
      await end(first.run);
      const { run } = await submit('second', { sessionId: first.sessionId });
      expect(run.requires?.features).to.not.include(PINNED_HISTORY_FEATURE);
      expect(run).to.not.have.property('historyWithheld');
      expect(run.sourcesGiven, 'what its answer is judged by').to.deep.equal(check !== undefined && (await check()) ? GIVEN : undefined);
    }
  });

  it("another participant's answer is given when its label passes and the chat shows it, and only then", async () => {
    const labels = ['run-a', 'run-b', 'run-c'];
    const visible = async (shownRuns: string[], passes: string[]) => {
      const store = new InMemoryExecutionStore();
      sinon.stub(store, 'labelledTurns').resolves(labels.map((id) => ({ id, label: { complete: true, sources: [] } })) as never);
      const admit = sinon.spy(store, 'admit');
      const service = new RunAdmissionService({
        store,
        rollout: fixedRollout(() => ({ ...HARNESS_ENABLED, harnessMajor: 2 })),
        senderHistory: () => async () => ({ given: GIVEN, shownRuns }),
        turnLabels: { passingAnswers: async () => new Set(passes) },
      });
      const turn = { orgId: 'org-1', actorId: 'user-1', deadlineMs: 9_000, authorization: 'Bearer token' };
      const input = { query: 'q', recordIds: [], filters: {}, attachments: [], model: { chatMode: 'auto' as const } };
      const first = await service.submit({ ...turn, idempotencyKey: 'k1', input });
      if (first.route !== 'durable') return expect.fail('expected durable');
      const { run, sessionId } = first.admission;
      await store.control({
        orgId: run.orgId,
        runId: run.runId,
        expectedRevision: run.revision,
        action: 'cancel',
        by: principalRefFor(run.actorId),
        commandId: 'end',
        dispatchCommandId: 'end:dispatch',
      });
      await service.submit({ ...turn, idempotencyKey: 'k2', input, sessionId });
      return admit.lastCall.args[0].visibleRuns ?? [];
    };
    expect(await visible(labels, labels), 'an ordinary shared chat, everything open').to.deep.equal(labels);
    expect(await visible(['run-a', 'run-b'], ['run-b', 'run-c'])).to.deep.equal(['run-b']);
    expect(await visible([], labels)).to.deep.equal([]);
  });

  it('a new chat whose question picks sources: the check says which its sender can open, and the run keeps it', async () => {
    const given = { recordIds: [], unopened: ['kb-1'], complete: true };
    const check = sinon.stub().resolves({ given });
    const { submit } = world(check);
    const { run } = await submit('first', {
      input: { query: 'first', recordIds: [], filters: { kb: ['kb-1'] }, attachments: [], model: { chatMode: 'auto' } },
    });
    expect(check.calledOnceWithExactly({ orgId: 'org-1', actorId: 'user-1', picks: { filters: { kb: ['kb-1'] } } })).to.equal(true);
    expect(run.sourcesGiven).to.deep.equal(given);
    // What it searches counts, whatever the question shows as picked.
    const appliedFilters = { kb: [] };
    await submit('second', {
      input: { query: 'second', recordIds: [], filters: { kb: ['kb-1'] }, appliedFilters, attachments: [], model: { chatMode: 'auto' } },
    });
    expect(check.lastCall.args[0].picks).to.deep.equal({ appliedFilters, filters: { kb: ['kb-1'] } });
    // So does a record named beside the filters.
    await submit('third', {
      input: { query: 'third', recordIds: ['rec-1'], filters: {}, attachments: [], model: { chatMode: 'auto' } },
    });
    expect(check.lastCall.args[0].picks).to.deep.equal({ filters: {}, recordIds: ['rec-1'] });
  });

  it("an agent's turn also names what its asker brought with the question, first, in a new chat and in a later one", async () => {
    const { store, submit, end } = world(
      async ({ sessionId }) => ({ given: sessionId === undefined ? { recordIds: [], complete: true } : GIVEN }),
    );
    const admitted = sinon.spy(store, 'admit');
    const named = () => admitted.lastCall.args[0].historySources;
    const input = {
      query: 'q', recordIds: [], filters: {}, model: { chatMode: 'auto' },
      appliedFilters: { records: [{ id: 'rec-at', mentioned: true }, { id: 'rec-agent', mentioned: false }] },
      attachments: [{ recordId: 'upload-1' }],
    } as SubmitDurableRun['input'];
    const first = await submit('first', { agentKey: 'agent-1', authorization: 'Bearer token', input });
    expect(named()).to.deep.equal(['rec-at', 'upload-1']);
    await end(first.run);
    await submit('second', { agentKey: 'agent-1', authorization: 'Bearer token', sessionId: first.sessionId, input });
    expect(named()).to.deep.equal(['rec-at', 'upload-1', 'rec-2']);
    await submit('no agent', { input });
    expect(named()).to.deep.equal([]);
  });

  it('a new chat whose host pinned earlier turns, and a `/run`, say nothing of what they were given', async () => {
    const { submit } = world(sinon.stub().resolves(null));
    const pinned = await submit('first', { pinnedHistory: TURNS });
    expect(pinned.run.sourcesGiven).to.equal(undefined);
    const command = await submit('second', { input: RUN_LS });
    expect(command.run.requires?.features).to.include('sandbox_command');
    expect(command.run.sourcesGiven).to.equal(undefined);
  });

  const RUN_LS = {
    query: '/run ls',
    recordIds: [],
    filters: {},
    attachments: [],
    model: { chatMode: 'auto' },
    sandboxCommand: { timeoutS: 60 },
  } as SubmitDurableRun['input'];

  it('a `/run` works on none of the files earlier turns wrote once an answer is left out, in the workspace the next turns use', async () => {
    for (const [left, withheld] of [[LEFT_OUT, true], [{ given: GIVEN }, false]] as const) {
      const { submit, end } = world(sinon.stub().resolves(left));
      const first = await submit('first');
      await end(first.run);
      const { run } = await submit('/run ls', { sessionId: first.sessionId, input: RUN_LS });
      expect([run.historyWithheld === true, pinsHistory(run)]).to.deep.equal([withheld, withheld]);
      expect(run.requires?.features).to.include('sandbox_command');
      // No model writes its answer: it says nothing of what it was given.
      expect(run.sourcesGiven).to.equal(undefined);
      await end(run);
      const { run: turn } = await submit('and now?', { sessionId: first.sessionId });
      expect(run.withheldKey).to.equal(turn.withheldKey);
      if (withheld) expect(withheldWorkspaceId(run, run.withheldKey!)).to.not.equal(principalWorkspaceId(run));
    }
  });

  it('a `/run` whose check fails is refused', async () => {
    const { submit, end } = world(sinon.stub().rejects(new Error('conversation store down')));
    const first = await submit('first');
    await end(first.run);
    const refused = await submit('/run ls', { sessionId: first.sessionId, input: RUN_LS }).catch((error: unknown) => error);
    expect(refused).to.be.instanceOf(HarnessUnavailableError);
  });

  it('a check that fails admits nothing', async () => {
    const check = sinon.stub().rejects(new Error('conversation store down'));
    const { store, submit, end } = world(check);
    const first = await submit('first');
    await end(first.run);
    const admit = sinon.spy(store, 'admit');

    const refused = await submit('second', { sessionId: first.sessionId }).catch((error: unknown) => error);

    expect(refused).to.be.instanceOf(HarnessUnavailableError);
    expect(admit.called).to.equal(false);
  });

  describe('an answer that lands between the check and the admission', () => {
    /** A chat whose stored admission reads `rows` messages, as the stores do; `lands` runs before each admission. */
    const racing = async (check: () => SenderHistoryCheck, rows: () => number, lands: () => void) => {
      let asked = 0;
      const { store, submit, end } = world(async (query) => {
        asked += 1;
        return check()(query);
      });
      const first = await submit('first');
      await end(first.run);
      asked = 0;
      const admit = store.admit.bind(store);
      const admitted: AdmitRunCommand[] = [];
      sinon.stub(store, 'admit').callsFake(async (command, now) => {
        lands();
        sourcesGivenAsRead(command, Array.from({ length: rows() }, (_, i) => ({ seq: i + 1 })));
        admitted.push(command);
        return admit(command, now);
      });
      return { send: () => submit('second', { sessionId: first.sessionId }), admitted, asked: () => asked };
    };

    it('is checked too: the run is given what the second check says', async () => {
      let rows = 2;
      const { send, admitted, asked } = await racing(
        () => async () => (rows < 4 ? { given: { recordIds: [], complete: true }, through: rows } : { ...LEFT_OUT, through: rows }),
        () => rows,
        () => {
          rows = 4;
        },
      );
      const { run } = await send();
      expect(asked()).to.equal(2);
      expect(admitted).to.have.length(1);
      expect(run.input?.previousConversations).to.deep.equal(TURNS);
      expect(run).to.deep.include({ historyWithheld: true, sourcesGiven: GIVEN });
    });

    it('every time: the turn is refused to be sent again, and nothing is admitted', async () => {
      let rows = 2;
      const { send, admitted, asked } = await racing(
        () => async () => ({ given: GIVEN, through: rows }),
        () => rows,
        () => {
          rows += 2;
        },
      );
      let refused: unknown;
      await send().catch((error: unknown) => {
        refused = error;
      });
      expect(refused).to.be.instanceOf(HistoryUncheckedError);
      expect(asked()).to.equal(3);
      expect(admitted).to.deep.equal([]);
    });
  });

  it('is told which agent the chat is of, and which answer a regenerate leaves', async () => {
    const check = sinon.stub().resolves(null);
    const { submit, end } = world(check);
    const first = await submit('first', { agentKey: 'agent-1', authorization: 'Bearer token' });
    await end(first.run);
    await submit('second', {
      sessionId: first.sessionId,
      agentKey: 'agent-1',
      authorization: 'Bearer token',
      regenerate: { messageId: 'answer-1' } as never,
    }).catch(() => undefined);
    expect(check.firstCall.args[0]).to.deep.equal({
      orgId: 'org-1',
      actorId: 'user-1',
      sessionId: first.sessionId,
      agentKey: 'agent-1',
      leaving: 'answer-1',
    });
  });

  it("a host's own pinned turns are kept as it made them; what they used is at most what the check names", async () => {
    const check = sinon.stub().resolves(LEFT_OUT);
    const { submit, end } = world(check);
    const first = await submit('first');
    await end(first.run);
    const pinned = [{ role: 'user_query', content: 'chosen by the host' }];
    const { run } = await submit('second', { sessionId: first.sessionId, pinnedHistory: pinned });
    expect(run.sourcesGiven).to.deep.equal(GIVEN);
    expect(run.input?.previousConversations).to.deep.equal(pinned);
    expect(run).to.not.have.property('historyWithheld');
    expect(pinnedByHost(run)).to.equal(true);
  });

  it("is not sent into the sender's own active run, whose model was given the whole chat", async () => {
    const { submit } = world(sinon.stub().resolves(LEFT_OUT));
    const first = await submit('first');
    const refused = await submit('second', { sessionId: first.sessionId }).catch((error: unknown) => error);
    expect(refused).to.have.property('code', 'RUN_ACTIVE');
  });

  describe('which active run it may join', () => {
    const active = (over: Partial<HarnessRun> = {}) =>
      ({ actorId: 'user-1', requires: { foldVersion: 1, features: [PINNED_HISTORY_FEATURE] }, historyWithheld: true, withheldKey: 'k1', ...over }) as HarnessRun;
    const command = { actorId: 'user-1', pinnedHistory: TURNS, historyWithheld: true as const, withheldKey: 'k1' };

    it("the sender's own that leaves the same out, or behind another person's; no other", () => {
      expect(pinnedTurnConflicts(active(), command)).to.equal(false);
      expect(pinnedTurnConflicts(active({ historyWithheld: undefined }), command)).to.equal(true);
      expect(pinnedTurnConflicts(active({ withheldKey: 'k0' }), command), 'more is left out now').to.equal(true);
      expect(pinnedTurnConflicts(active({ actorId: 'user-2', withheldKey: 'k0' }), command)).to.equal(false);
      expect(pinnedTurnConflicts(active({ actorId: 'user-2', historyWithheld: undefined }), command)).to.equal(false);
      expect(pinnedTurnConflicts(active(), { actorId: 'user-1' })).to.equal(false);
      expect(pinnedTurnConflicts(active({ actorId: 'user-2' }), { actorId: 'user-1', pinnedHistory: TURNS })).to.equal(true);
    });

    it('waiting behind one, it keeps no history: that is decided again as it starts', () => {
      const queued = { ...command, orgId: 'org-1' } as unknown as AdmitRunCommand;
      expect(withoutWithheldHistory(queued)).to.deep.equal({ actorId: 'user-1', orgId: 'org-1' });
      const host = { actorId: 'user-1', pinnedHistory: TURNS } as unknown as AdmitRunCommand;
      expect(withoutWithheldHistory(host)).to.deep.equal(host);
    });
  });

  it("another run's engine state names no stored conversation or sandbox; the run's own is kept for its next attempt", () => {
    const checkpoint = (runId: string): JournalEvent =>
      ({
        runId,
        type: 'engine.checkpointed',
        data: { blob: { objectId: `transcript-of-${runId}`, contentHash: 'h', sizeBytes: 9 } },
      }) as unknown as JournalEvent;
    const snapshot = (runId: string): JournalEvent =>
      ({
        runId,
        type: 'engine.snapshotted',
        data: { snapshot: { objectId: `sandbox-of-${runId}`, contentHash: 'h', sizeBytes: 9 }, turnId: 't1', reason: 'turn_end' },
      }) as unknown as JournalEvent;
    const message = { runId: 'run-0', type: 'turn.started', data: { turn: 1 } } as unknown as JournalEvent;
    const own = checkpoint('run-1');

    const ownSnapshot = snapshot('run-1');

    const read = withoutOthersEngineState([message, checkpoint('run-0'), own, snapshot('run-0'), ownSnapshot], 'run-1');

    expect(read).to.have.length(5);
    expect(read[4]).to.equal(ownSnapshot);
    expect(JSON.stringify(read[3])).to.not.include('sandbox-of-run-0');
    expect(read[0]).to.equal(message);
    expect(read[2]).to.equal(own);
    expect(JSON.stringify(read[1])).to.not.include('transcript-of-run-0');
  });
});
