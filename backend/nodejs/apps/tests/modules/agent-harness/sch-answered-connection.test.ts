/**
 * A schedule's connection is kept by Node from the person's own answer to one card: "allow", in the app, on the open
 * card of their run, in a conversation a firing of their schedule made. The answer is bound by the real guard code and
 * the schedule read from the real service.
 */
import 'reflect-metadata';
import { expect } from 'chai';
import { Types } from 'mongoose';
import sinon from 'sinon';
import { getConversationRepository } from '../../../src/libs/repositories/conversation';
import { InMemoryScheduleStore } from '../../../src/modules/agent-harness/adapters/in-memory-schedules';
import { ScheduleFirer } from '../../../src/modules/agent-harness/application/schedule-firer';
import { ScheduleService } from '../../../src/modules/agent-harness/application/schedule-service';
import {
  ConnectionAccess,
  ConnectionUncheckedError,
} from '../../../src/modules/agent-harness/ports/connection-access';
import { Logger } from '../../../src/libs/services/logger.service';
import { answeredConnectionKeeper } from '../../../src/modules/agent-harness/transport/answered-connection';
import {
  assertApprovalAllowed,
  bindApproval,
  boundApprovalOf,
} from '../../../src/modules/enterprise_search/services/conversation/http/approval-binding';
import { testControlPlane } from '../control-plane/support/in-memory';
import {
  aFiring,
  aSchedule,
  ALICE,
  BOB,
  FakeActors,
  FakeAdmission,
  FakeSetting,
  FakeTriggerSettings,
  ORG,
  TestClock,
} from './support/schedules';

const CHAT = String(new Types.ObjectId());
const APPROVAL = 'a1b2c3d4e5f60718293a4b5c6d7e8f90';
const A = 'inst-a';
const B = 'inst-b';
const LIMITS = { perActor: 50, perOrg: 500 };

let seq = 0;
const row = (fields: Record<string, unknown>) => ({ _id: String(new Types.ObjectId()), seq: ++seq, ...fields });

const rows = (instanceId: string, card: Record<string, unknown> = {}, by = ALICE) => [
  row({ messageType: 'user_query', content: 'File the weekly bug', authorUserId: by }),
  row({
    messageType: 'bot_response', content: 'Waiting for your approval.', requestedBy: by,
    parts: [{
      type: 'tool_call', toolCallId: 'call-1', status: 'awaiting_approval',
      approval: {
        approvalId: APPROVAL, instanceId, source: 'toolset', readOnly: false,
        expiresAt: Date.now() + 15 * 60_000, ...card,
      },
    }],
  }),
];

describe('a schedule keeps the connection its person allowed', () => {
  let store: InMemoryScheduleStore;
  let service: ScheduleService;
  let chat: unknown[];
  let scheduleId: string;
  let firingId: string;
  let asked: string[];
  let apps: Record<string, string | null>;
  const connections: ConnectionAccess = {
    usable: async () => true,
    appOf: async (authorization, instanceId) => {
      asked.push(`${authorization} ${instanceId}`);
      return apps[instanceId] ?? null;
    },
  };

  beforeEach(async () => {
    sinon.stub(getConversationRepository(), 'findById').callsFake((async (id: string) =>
      (id === CHAT ? stored : null)) as never);
    asked = [];
    apps = { [A]: 'jira', [B]: 'jira' };
    chat = rows(A);
    store = new InMemoryScheduleStore(new TestClock(Date.parse('2026-07-01T00:00:00.000Z')));
    const actors = new FakeActors();
    const setting = new FakeSetting();
    service = new ScheduleService({
      transaction: testControlPlane(), store,
      firer: new ScheduleFirer({ store, admission: new FakeAdmission(), actors, setting }),
      actors, setting, triggers: new FakeTriggerSettings(), slackBots: { hasBot: async () => true },
      agentVersions: { resolve: async () => 1 },
    });
    const schedule = await store.create(aSchedule({ actorId: ALICE }), LIMITS);
    scheduleId = schedule.id;
    const { firing } = await store.claimSlot(aFiring(schedule, { slotKey: 'm:1' }));
    firingId = firing.id;
    await store.settle(ORG, firingId, { status: 'admitted', runner: 'harness', runRef: CHAT, runId: CHAT, sessionId: CHAT, watchUntil: 2 }, 1);
    sinon.stub(getConversationRepository(), 'listMessages').callsFake((async (_id: string, q: { order?: string; maxSeq?: number }) => {
      const found = chat.filter((r) => q.maxSeq === undefined || (r as { seq: number }).seq <= q.maxSeq);
      return (q.order === 'desc' ? [...found].reverse() : found).map((dto) => ({ dto }));
    }) as never);
  });
  afterEach(() => sinon.restore());

  interface Sent {
    user?: Record<string, unknown>;
    decision?: 'allow' | 'deny';
    origin?: Record<string, unknown> | null;
    conversationId?: string;
    /** A turn that answers no card: nothing binds it. */
    plain?: string;
    headers?: Record<string, string>;
  }

  /** The chat as the store holds it. */
  let stored: { orgId: string; metadata: Record<string, unknown> };

  /** The turn as it reaches the proxy: the guard binds the answer first, or refuses it. */
  const send = async (sent: Sent = {}): Promise<Record<string, string>> => {
    const user = sent.user ?? { userId: ALICE, orgId: ORG, tokenClass: 'session' };
    const decision = sent.decision ?? 'allow';
    const body = sent.plain !== undefined
      ? { query: sent.plain }
      : { query: `Tool approval: ${decision}`, toolApproval: { approvalId: APPROVAL, decision } };
    const req = { body, user, headers: { authorization: 'Bearer person', ...sent.headers } };
    const bound = await assertApprovalAllowed(
      { sessionId: CHAT, orgId: ORG, callerId: String(user['userId']), ownerId: ALICE },
      body,
    );
    if (bound !== undefined) bindApproval(req, bound);
    const origin = sent.origin === undefined ? { kind: 'schedule', scheduleId, firingId } : sent.origin;
    stored = { orgId: ORG, metadata: origin === null ? {} : { origin } };
    return answeredConnectionKeeper(() => service, connections)(req as never, sent.conversationId ?? CHAT, boundApprovalOf(req)?.card);
  };
  const held = async () => (await store.get(ORG, scheduleId))?.connections;

  it('keeps the card’s connection, asked as the person, and says what the schedule holds', async () => {
    expect(await send()).to.deep.equal({
      'x-pipeshub-schedule-id': scheduleId,
      'x-pipeshub-schedule-connections': JSON.stringify({ jira: A }),
    });
    expect(await held()).to.deep.equal({ jira: A });
    expect(asked).to.deep.equal([`Bearer person ${A}`]);
  });

  for (const [who, user] of [
    ['a run’s token', { userId: ALICE, orgId: ORG, tokenClass: 'run' }],
    ['an application’s token', { userId: ALICE, orgId: ORG, isOAuth: true }],
    ['a personal access token', { userId: ALICE, orgId: ORG, isOAuth: true, personalAccessTokenId: 'pat-1' }],
    ['a token without a class', { userId: ALICE, orgId: ORG }],
  ] as const) {
    it(`keeps nothing for ${who}`, async () => {
      expect(await send({ user: { ...user } })).to.deep.equal({});
      expect(await held()).to.equal(undefined);
      expect(asked).to.deep.equal([]);
    });
  }

  it('keeps nothing for the app’s session relayed by an /mcp call', async () => {
    expect(await send({ headers: { 'x-pipeshub-mcp-relay': '1' } })).to.deep.equal({});
    expect(await held()).to.equal(undefined);
    expect(asked).to.deep.equal([]);
  });

  for (const [what, text] of [
    ['the answer’s words with no card answered', 'Tool approval: allow'],
    ['the words inside a longer message', 'Please note. Tool approval: allow'],
    ['the words quoted', '> Tool approval: allow'],
    ['a tool’s answer repeating them', 'jira said: "Tool approval: allow"'],
  ] as const) {
    it(`keeps nothing for ${what}`, async () => {
      expect(await send({ plain: text })).to.deep.equal({});
      expect(await held()).to.equal(undefined);
    });
  }

  it('keeps nothing for another participant: their card is their own run’s, and the schedule is not theirs', async () => {
    let refused = false;
    await send({ user: { userId: BOB, orgId: ORG, tokenClass: 'session' } }).catch(() => (refused = true));
    expect(refused, 'the owner’s card is not theirs to answer').to.equal(true);
    chat = rows(A, {}, BOB);
    expect(await send({ user: { userId: BOB, orgId: ORG, tokenClass: 'session' } })).to.deep.equal({});
    expect(await held()).to.equal(undefined);
  });

  it('keeps nothing on deny', async () => {
    expect(await send({ decision: 'deny' })).to.deep.equal({});
    expect(await held()).to.equal(undefined);
  });

  it('keeps nothing from a card that expired, or one a later question closed', async () => {
    for (const closed of [
      rows(A, { expiresAt: Date.now() - 1 }),
      [...rows(A), row({ messageType: 'user_query', content: 'never mind', authorUserId: ALICE })],
    ]) {
      chat = closed;
      let refused = false;
      await send().catch(() => (refused = true));
      expect(refused).to.equal(true);
    }
    expect(await held()).to.equal(undefined);
  });

  it('keeps nothing from a read, or a card that is not of a toolset', async () => {
    for (const card of [{ readOnly: true }, { source: 'mcp' }, { readOnly: undefined }]) {
      chat = rows(A, card);
      expect(await send()).to.deep.equal({});
    }
    expect(await held()).to.equal(undefined);
  });

  it('keeps nothing where the conversation is not a firing of that schedule', async () => {
    const other = await store.create(aSchedule({ actorId: ALICE }), LIMITS);
    const theirs = await store.create(aSchedule({ actorId: BOB }), LIMITS);
    for (const sent of [
      { origin: null },
      { origin: { kind: 'schedule', scheduleId: other.id, firingId } },
      { origin: { kind: 'schedule', scheduleId: theirs.id, firingId } },
      { origin: { kind: 'schedule', scheduleId, firingId: 'no-such-firing' } },
      { conversationId: String(new Types.ObjectId()) },
    ]) {
      expect(await send(sent)).to.deep.equal({});
    }
    expect(await held()).to.equal(undefined);
    expect((await store.get(ORG, other.id))?.connections).to.equal(undefined);
    expect((await store.get(ORG, theirs.id))?.connections).to.equal(undefined);
  });

  it('keeps the first of two answers given at once, and tells both what is held', async () => {
    const first = await send();
    chat = rows(B);
    expect(await send()).to.deep.equal(first);
    expect(await held()).to.deep.equal({ jira: A });
    const offered = (instanceId: string) =>
      service.keepAnswered({
        orgId: ORG, userId: ALICE, conversationId: CHAT, firingId, scheduleId, app: 'slack', instanceId,
      });
    const [one, two] = await Promise.all([offered(A), offered(B)]);
    expect(one?.['slack']).to.equal(two?.['slack']);
  });

  it('says in one line why an allowed write kept nothing', async () => {
    const lines = [sinon.stub(Logger.prototype, 'info'), sinon.stub(Logger.prototype, 'warn')];
    const causes = () => lines.flatMap((l) => l.getCalls()).filter((c) => c.args[0].startsWith('schedule.connection_'))
      .map((c) => `${c.args[0]} ${(c.args[1] as { cause?: string }).cause ?? ''}`.trim());
    const theirs = await store.create(aSchedule({ actorId: BOB }), LIMITS);
    for (const [sent, cause] of [
      [{ origin: null }, 'no_schedule_origin'],
      [{ origin: { kind: 'schedule', scheduleId: theirs.id, firingId } }, 'not_this_persons_firing'],
    ] as const) {
      lines.forEach((l) => l.resetHistory());
      await send(sent);
      expect(causes()).to.deep.equal([`schedule.connection_unkept ${cause}`]);
    }
    await send();
    chat = rows(B);
    lines.forEach((l) => l.resetHistory());
    await send();
    expect(causes()).to.deep.equal(['schedule.connection_unkept another_held']);
  });

  it('keeps nothing from a chat of another organisation', async () => {
    await send();
    const chatOf = stored;
    const repository = getConversationRepository().findById as sinon.SinonStub;
    repository.callsFake(async () => ({ ...chatOf, orgId: String(new Types.ObjectId()) }));
    const other = await store.create(aSchedule({ actorId: ALICE }), LIMITS);
    expect(await send({ origin: { kind: 'schedule', scheduleId: other.id, firingId } })).to.deep.equal({});
    expect((await store.get(ORG, other.id))?.connections).to.equal(undefined);
  });

  const sentWith = (holding: Record<string, string>) => ({
    'x-pipeshub-schedule-id': scheduleId,
    'x-pipeshub-schedule-connections': JSON.stringify(holding),
  });

  it('lets the answer through when nothing is held and the connection cannot be checked or stored', async () => {
    apps = {};
    expect(await send()).to.deep.equal(sentWith({}));
    apps = { [A]: 'jira' };
    const down = sinon.stub(store, 'keepConnection').rejects(new Error('store down'));
    expect(await send()).to.deep.equal(sentWith({}));
    down.restore();
    sinon.stub(connections, 'appOf').rejects(new ConnectionUncheckedError('status 503'));
    expect(await send()).to.deep.equal(sentWith({}));
    expect(await held()).to.equal(undefined);
  });

  it('refuses the answer when the schedule holds a connection and the card’s cannot be confirmed', async () => {
    await store.keepConnection(ORG, scheduleId, 'jira', B);
    const appOf = sinon.stub(connections, 'appOf').rejects(new ConnectionUncheckedError('status 503'));
    let refused: unknown;
    await send().catch((error) => (refused = error));
    expect(refused).to.include({ code: 'SCHEDULE_CONNECTION_UNCHECKED', statusCode: 503 });
    expect(await held()).to.deep.equal({ jira: B });
    // The stored connection answers for itself: the connectors service is not asked.
    appOf.resetHistory();
    chat = rows(B);
    expect(await send()).to.deep.equal(sentWith({ jira: B }));
    expect(appOf.called).to.equal(false);
  });

  it('refuses the answer when it cannot read what the schedule holds', async () => {
    sinon.stub(store, 'get').rejects(new Error('store down'));
    let refused: unknown;
    await send().catch((error) => (refused = error));
    expect(refused).to.include({ code: 'SCHEDULE_CONNECTION_UNCHECKED' });
  });

  it('a connection that is gone keeps its place: no other one is taken for it', async () => {
    await send();
    apps = { [B]: 'jira' };
    chat = rows(B);
    expect((await send())['x-pipeshub-schedule-connections']).to.equal(JSON.stringify({ jira: A }));
    expect(await held()).to.deep.equal({ jira: A });
  });

  it('keeps nothing from a chat that names the firing but is not the one the firing made', async () => {
    const other = String(new Types.ObjectId());
    (getConversationRepository().findById as sinon.SinonStub).callsFake(async () => stored);
    expect(await send({ conversationId: other })).to.deep.equal({});
    expect(await held()).to.equal(undefined);
  });

  it('a connection named in the body or in a header is not taken: the card’s is', async () => {
    const body = { query: 'Tool approval: allow', toolApproval: { approvalId: APPROVAL, decision: 'allow' as const, instanceId: B, app: 'jira' } };
    const req = { body, user: { userId: ALICE, orgId: ORG, tokenClass: 'session' }, headers: { authorization: 'Bearer person', 'x-pipeshub-schedule-connections': '{"jira":"inst-b"}' } };
    const bound = await assertApprovalAllowed({ sessionId: CHAT, orgId: ORG, callerId: ALICE, ownerId: ALICE }, body);
    bindApproval(req, bound!);
    stored = { orgId: ORG, metadata: { origin: { kind: 'schedule', scheduleId, firingId } } };
    await answeredConnectionKeeper(() => service, connections)(req as never, CHAT, boundApprovalOf(req)?.card);
    expect(await held()).to.deep.equal({ jira: A });
  });
});
