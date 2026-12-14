/**
 * A run whose host pinned its earlier turns: a guard in front of the harness chose what the sender's model is given
 * (`pinTurnHistory`), and the turn's run carries exactly that. The run requires a worker that gives its model those
 * turns and its own, nothing else of the session's journal (`pinned_history`), and its spec says so
 * (`x.pipeshub.history` `pinned`). A guard that cannot give the turns keeps the turn on today's loop; a turn with no
 * guard is admitted as before.
 */
import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import type express from 'express';
import { capabilitySnapshot, LEAST_CAPABILITIES } from '../../../src/modules/agent-harness/domain/capabilities';
import { HarnessRun } from '../../../src/modules/agent-harness/domain/execution';
import {
  ANSWERS_ONLY_HISTORY_FEATURE,
  PINNED_HISTORY_FEATURE,
  resolveRunSpec,
} from '../../../src/modules/agent-harness/domain/run-spec';
import {
  AdmitRunCommand,
  rootRunDocument,
  rootRunRequirements,
  sessionJournalFeatures,
  withAnswersOnlyHistory,
  pinsHistory,
  withPinnedHistory,
} from '../../../src/modules/agent-harness/domain/admission';
import {
  GUARDED_WORKER_FEATURES,
  KNOWN_WORKER_FEATURES,
  LEGACY_RUN_FEATURES,
} from '../../../src/modules/agent-harness/domain/worker-compat';
import { keepTurnOnClassicLoop } from '../../../src/modules/agent-harness/transport/classic-turn-mark';
import {
  pinnedTurnHistory,
  pinTurnHistory,
  pinnedHostFields,
  PinnedTurnHistory,
  PinnedTurnRows,
} from '../../../src/modules/agent-harness/transport/pinned-history';
import { persistedRun } from '../../contracts/support/surfaces';
import { InMemoryExecutionStore } from '../../../src/modules/agent-harness/adapters/in-memory-execution-store';
import { RunAdmissionService } from '../../../src/modules/agent-harness/application/run-admission-service';
import { ChatTurnHarness, logged, startChatTurnHarness } from './support/chat-turn-harness';
import { fixedRollout, HARNESS_ENABLED } from './support/rollout';
import { grantingAccess } from './support/agent-definition';

const DURABLE = capabilitySnapshot({ ...LEAST_CAPABILITIES, 'journal.durable': true }, 1);
const PINNED = [
  { role: 'user_query', content: 'what is the launch date?' },
  { role: 'bot_response', content: 'The launch is on 3 May.', _ref: 'row-2', _ver: 'v1' },
];
const ROWS: PinnedTurnRows = {
  question: { origin: 'host', audience: 'everyone' },
  answer: { origin: 'host', audience: 'asker' },
  basis: { readers: ['user-1', 'user-2'] },
};

const run = (features: string[]): HarnessRun =>
  ({
    runId: 'run-1', orgId: 'org-1', sessionId: 'ses-1', actorId: 'user-1', userMessageKey: 'm-1',
    idempotencyKey: 'k-1', payloadHash: 'h', harnessMajor: 2, profile: 'dispatched', status: 'queued',
    outcome: null, revision: 0, fence: 0, attemptId: null, workerId: null, leaseExpiresAt: null,
    absoluteDeadlineAt: Date.UTC(2026, 10, 11, 12), checkpoint: null,
    input: { query: 'q', recordIds: [], filters: {}, attachments: [], model: { chatMode: 'quick' } },
    createdAt: Date.UTC(2026, 10, 11, 11), updatedAt: Date.UTC(2026, 10, 11, 11),
    requires: { foldVersion: 1, features: features as never },
  }) as HarnessRun;

const command = (): AdmitRunCommand => ({
  orgId: 'o1',
  actorId: 'u1',
  sessionId: 's1',
  idempotencyKey: 'k',
  payloadHash: 'sha256:00',
  runId: 'r1',
  dispatchCommandId: 'dispatch:1',
  absoluteDeadlineAt: 2_000,
  input: {
    query: 'q',
    model: { chatMode: 'quick' },
    filters: {},
    attachments: [],
    recordIds: [],
    previousConversations: [],
  } as unknown as AdmitRunCommand['input'],
  harnessMajor: 2,
  via: 'session',
});

const placement = {
  sessionId: 's1',
  userMessageKey: 'm1',
  idempotencyKey: 'd',
  absoluteDeadlineAt: 2_000,
  input: command().input,
  now: 1_000,
};

describe('a run whose host pinned its earlier turns', () => {
  it('requires a worker that gives its model those turns, in place of the earlier answers only', () => {
    const base = rootRunRequirements(rootRunDocument(command(), placement), command(), [], null, null);
    const pinned = withPinnedHistory(withAnswersOnlyHistory(base, true), true);
    expect(pinned?.features).to.include(PINNED_HISTORY_FEATURE);
    expect(pinned?.features).to.not.include(ANSWERS_ONLY_HISTORY_FEATURE);
    expect(pinned?.features).to.deep.equal([...(pinned?.features ?? [])].sort());
    expect(withPinnedHistory(base, false)).to.deep.equal(base);
    expect(withPinnedHistory(undefined, true)).to.equal(undefined);
  });

  it('is decided for each run, not kept for the session', () => {
    expect(sessionJournalFeatures(run([PINNED_HISTORY_FEATURE]), command())).to.not.include(PINNED_HISTORY_FEATURE);
  });

  it('pins x.pipeshub.history pinned on the spec of a run that requires it, and on no other', () => {
    const spec = (features: string[]) =>
      resolveRunSpec({ run: run(features), agentDefinition: null, via: 'session' }, DURABLE).extensions?.['x.pipeshub'] as
        Record<string, unknown>;
    expect(spec([PINNED_HISTORY_FEATURE])['history']).to.deep.equal({ earlierTurns: 'pinned' });
    // A run that somehow carried both is given its pinned turns, never the answers-only cut of the journal.
    expect(spec([ANSWERS_ONLY_HISTORY_FEATURE, PINNED_HISTORY_FEATURE])['history']).to.deep.equal({ earlierTurns: 'pinned' });
    expect(spec([ANSWERS_ONLY_HISTORY_FEATURE])['history']).to.deep.equal({ earlierTurns: 'answers' });
    expect(spec([])).to.not.have.property('history');
  });

  it('never runs on a worker without it: a known feature, not guarded, and no run admitted before it needs it', () => {
    expect(KNOWN_WORKER_FEATURES).to.include(PINNED_HISTORY_FEATURE);
    expect(GUARDED_WORKER_FEATURES).to.not.include(PINNED_HISTORY_FEATURE);
    expect(LEGACY_RUN_FEATURES).to.not.include(PINNED_HISTORY_FEATURE);
  });

  it('is pinned only by a guard holding the request: a client can neither set it nor read one off another request', async () => {
    const req = {} as express.Request;
    expect(pinnedTurnHistory(req)).to.equal(undefined);
    pinTurnHistory(req, async () => ({ previousConversations: PINNED }));
    expect(await pinnedTurnHistory(req)?.()).to.deep.equal({ previousConversations: PINNED });
    expect(pinnedTurnHistory({ ...req } as express.Request)).to.equal(undefined);
  });
});

describe('the chat turn route with a pinned history', () => {
  let conversation: Record<string, unknown>;
  let http: ChatTurnHarness | undefined;
  const ask = { query: 'and the budget?', chatMode: 'internal_search', protocol: 'agui' };
  const FOLLOW_UP = '/conversations/6b1869f5afa229a213983390/messages/stream';

  before(async () => {
    conversation = (await persistedRun('chat_answer_with_citations')).conversation;
    sinon.restore();
  });

  afterEach(async () => {
    await http?.close();
    http = undefined;
    sinon.restore();
  });

  const start = (send?: express.RequestHandler) =>
    startChatTurnHarness({
      conversation,
      publicSurface: 'web',
      placement: { inProject: false, durable: true },
      ...(send !== undefined ? { commands: { send, regenerate: send } } : {}),
    });

  const pinning =
    (build: () => Promise<PinnedTurnHistory>): express.RequestHandler =>
    (req, _res, next) => {
      pinTurnHistory(req, build);
      next();
    };

  it('gives admission the pinned turns the guard built, once', async () => {
    const build = sinon.spy(async () => ({ previousConversations: PINNED }));
    http = await start(pinning(build));
    await (await http.post(FOLLOW_UP, 'session', ask)).text();
    expect(build.calledOnce).to.equal(true);
    expect(http.legacy.called, "today's loop never ran").to.equal(false);
    expect(http.submit.firstCall.args[0].pinnedHistory).to.deep.equal(PINNED);
  });

  it('a guard that cannot give the turns keeps the turn on today\'s loop, and nothing is admitted', async () => {
    http = await start(pinning(async () => Promise.reject(new Error('the reader check timed out'))));
    const reply = await http.post(FOLLOW_UP, 'session', ask);
    expect(await reply.text()).to.equal('legacy');
    expect(http.submit.called, 'admission never ran').to.equal(false);
    expect(logged(http.lines, 'admission.legacy')[0]).to.include({ reason: 'surface_request_not_supported' });
  });

  it('a turn kept on today\'s loop never builds its pinned turns', async () => {
    const build = sinon.spy(async () => ({ previousConversations: PINNED }));
    http = await start((req, res, next) => {
      keepTurnOnClassicLoop(req);
      void pinning(build)(req, res, next);
    });
    expect(await (await http.post(FOLLOW_UP, 'session', ask)).text()).to.equal('legacy');
    expect(build.called).to.equal(false);
    expect(http.submit.called).to.equal(false);
  });

  it('with no guard pinning anything the turn is admitted as before, with no pinned turns', async () => {
    http = await start();
    await (await http.post(FOLLOW_UP, 'session', ask)).text();
    expect(http.submit.called).to.equal(true);
    expect(http.submit.firstCall.args[0]).to.not.have.property('pinnedHistory');
    expect(http.submit.firstCall.args[0]).to.not.have.property('turnRows');
  });

  it("gives admission the fields the guard stores on the turn's rows, with its pinned turns", async () => {
    http = await start(pinning(async () => ({ previousConversations: PINNED, rows: ROWS })));
    await (await http.post(FOLLOW_UP, 'session', ask)).text();
    expect(http.legacy.called, "today's loop never ran").to.equal(false);
    expect(http.submit.firstCall.args[0].pinnedHistory).to.deep.equal(PINNED);
    expect(http.submit.firstCall.args[0].turnRows).to.deep.equal(ROWS);
  });

  describe('body fields the host served', () => {
    const withHostField = { ...ask, mentions: [{ type: 'assistant', id: 'self' }] };
    const pinningServed =
      (fields: readonly string[]): express.RequestHandler =>
      (req, _res, next) => {
        pinTurnHistory(req, async () => ({ previousConversations: PINNED }), { hostFields: fields });
        next();
      };

    it('a field the harness does not know keeps an unpinned turn on today\'s loop', async () => {
      http = await start();
      expect(await (await http.post(FOLLOW_UP, 'session', withHostField)).text()).to.equal('legacy');
      expect(http.submit.called).to.equal(false);
    });

    it('a pin that names it as served: the harness takes the turn, and the run does not carry the field', async () => {
      http = await start(pinningServed(['mentions']));
      await (await http.post(FOLLOW_UP, 'session', withHostField)).text();
      expect(http.legacy.called, "today's loop never ran").to.equal(false);
      expect(http.submit.called).to.equal(true);
      expect(JSON.stringify(http.submit.firstCall.args[0])).to.not.include('mentions');
    });

    it('a pin that names another field: still today\'s loop', async () => {
      http = await start(pinningServed(['somethingElse']));
      expect(await (await http.post(FOLLOW_UP, 'session', withHostField)).text()).to.equal('legacy');
      expect(http.submit.called).to.equal(false);
    });

    it("a field only today's loop serves stays there, even named", async () => {
      http = await start(pinningServed(['temporary']));
      expect(await (await http.post(FOLLOW_UP, 'session', { ...ask, temporary: true })).text()).to.equal('legacy');
      expect(http.submit.called).to.equal(false);
    });

    it('a served field is never read off a request the pin was not set on', () => {
      const req = {} as express.Request;
      pinTurnHistory(req, async () => ({ previousConversations: [] }), { hostFields: ['mentions'] });
      expect([...pinnedHostFields(req)]).to.deep.equal(['mentions']);
      expect([...pinnedHostFields({ ...req } as express.Request)]).to.deep.equal([]);
    });
  });

  it("a guard that gives no fields for the turn's rows: admission gets its pinned turns only", async () => {
    http = await start(pinning(async () => ({ previousConversations: PINNED })));
    await (await http.post(FOLLOW_UP, 'session', ask)).text();
    expect(http.submit.firstCall.args[0].pinnedHistory).to.deep.equal(PINNED);
    expect(http.submit.firstCall.args[0]).to.not.have.property('turnRows');
  });
});

describe('admission of a run whose host pinned its earlier turns', () => {
  const admission = (store: InMemoryExecutionStore) =>
    new RunAdmissionService({ store, rollout: fixedRollout(() => ({ ...HARNESS_ENABLED, harnessMajor: 2 })), agentAccess: grantingAccess() });
  const submit = async (
    store: InMemoryExecutionStore,
    sessionId: string | undefined,
    query: string,
    pinnedHistory?: Array<Record<string, unknown>>,
    turnRows?: PinnedTurnRows,
  ) => {
    const outcome = await admission(store).submit({
      orgId: 'org-1',
      actorId: 'user-1',
      ...(sessionId !== undefined ? { sessionId } : {}),
      idempotencyKey: `k-${query}`,
      deadlineMs: 9_000,
      input: { query, recordIds: [], filters: {}, attachments: [], model: { chatMode: 'auto' } },
      ...(pinnedHistory !== undefined ? { pinnedHistory } : {}),
      ...(turnRows !== undefined ? { turnRows } : {}),
    });
    if (outcome.route !== 'durable') expect.fail('expected durable');
    return outcome.admission;
  };

  it('the run carries exactly the pinned turns and requires the worker that reads them', async () => {
    const { run } = await submit(new InMemoryExecutionStore(), undefined, 'first', PINNED);
    expect(run.input?.previousConversations).to.deep.equal(PINNED);
    expect(run.requires?.features).to.include(PINNED_HISTORY_FEATURE);
  });

  it('a run without a pin is admitted as before', async () => {
    const { run } = await submit(new InMemoryExecutionStore(), undefined, 'first');
    expect(run.input?.previousConversations).to.deep.equal([]);
    expect(run.requires?.features).to.not.include(PINNED_HISTORY_FEATURE);
  });

  it('a pinned turn is never steered into the session\'s active run: refused RUN_ACTIVE', async () => {
    const store = new InMemoryExecutionStore();
    const first = await submit(store, undefined, 'first');
    let refused: unknown;
    try {
      await submit(store, first.sessionId, 'second', PINNED);
    } catch (error) {
      refused = error;
    }
    expect(refused).to.have.property('code', 'RUN_ACTIVE');
    // The same turn with no pin joins the active run, as before.
    expect((await submit(store, first.sessionId, 'third')).run.runId).to.equal(first.run.runId);
  });

  it("a pinned run keeps the host's fields for its answer and their basis, never its question's", async () => {
    const rows = structuredClone(ROWS);
    const { run } = await submit(new InMemoryExecutionStore(), undefined, 'first', PINNED, rows);
    expect(pinsHistory(run)).to.equal(true);
    expect(run.turnRows).to.deep.equal({ answer: ROWS.answer, basis: ROWS.basis });
    // A copy: a later change to what the guard built never reaches the run.
    rows.answer!['origin'] = 'changed';
    expect(run.turnRows?.answer).to.deep.equal(ROWS.answer);
  });

  it('a pinned run given fields for its question only keeps none', async () => {
    const { run } = await submit(new InMemoryExecutionStore(), undefined, 'first', PINNED, { question: { origin: 'host' } });
    expect(run).to.not.have.property('turnRows');
    const answered = await submit(new InMemoryExecutionStore(), undefined, 'first', PINNED, { answer: { origin: 'host' } });
    expect(answered.run.turnRows).to.deep.equal({ answer: { origin: 'host' } });
  });

  it('fields for the rows of a turn nobody pinned are never admitted', async () => {
    const store = new InMemoryExecutionStore();
    const admit = sinon.spy(store, 'admit');
    const { run } = await submit(store, undefined, 'first', undefined, ROWS);
    expect(pinsHistory(run)).to.equal(false);
    expect(run).to.not.have.property('turnRows');
    expect(admit.firstCall.args[0]).to.not.have.property('turnRows');
    admit.restore();
  });

  it('the command a pinned turn is admitted with carries every field the guard gave', async () => {
    const store = new InMemoryExecutionStore();
    const admit = sinon.spy(store, 'admit');
    await submit(store, undefined, 'first', PINNED, ROWS);
    expect(admit.firstCall.args[0].turnRows).to.deep.equal(ROWS);
    admit.restore();
  });
});
