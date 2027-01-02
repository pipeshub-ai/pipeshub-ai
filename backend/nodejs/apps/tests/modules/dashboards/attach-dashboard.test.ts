/**
 * "Edit in chat": a turn of the assistant's chat that names a dashboard, by the real conversation routes. The model is handed
 * what the server read as the person who asks, and never a word of the body; a turn that may not have it is refused before
 * anything of it is stored or streamed.
 */
import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import * as context from '../../../src/libs/context/request-context';
import { TooManyRequestsError } from '../../../src/libs/errors/http.errors';
import { registerUpstreams } from '../../../src/libs/http/upstream-call';
import { setDashboardRepository, type DashboardDto } from '../../../src/libs/repositories/dashboard';
import * as drain from '../../../src/libs/repositories/drain';
import { Logger } from '../../../src/libs/services/logger.service';
import { getUserRepository } from '../../../src/libs/repositories/user';
import * as availability from '../../../src/modules/dashboards/availability';
import { readStored } from '../../../src/modules/dashboards/contract/reader';
import { DashboardsFeature } from '../../../src/modules/dashboards/feature';
import { TileService } from '../../../src/modules/dashboards/services/tile-service';
import { registerAppUpstreams } from '../../../src/modules/tokens_manager/config/config';
import { settle } from '../enterprise_search/controller/chat-test-harness';
import { AGENT_KEY, CONVERSATION_ROUTES, urlOf } from '../enterprise_search/helpers/conversation-routes';
import { ACTORS, buildRouters, ORG, type Seed } from '../enterprise_search/helpers/conversation-world';
import { invokeRoute, type RouteOutcome } from '../enterprise_search/helpers/route-invoker';
import { turnWorld } from '../enterprise_search/helpers/turn-world';
import type { Json } from './support/dashboards-http';
import { DASHBOARD, dashboard, oneDashboard, stubPeople, twoTiles, WORDS } from './support/fake-dashboards';

type Way = 'a new chat' | 'a follow-up' | 'an answer again';
const WAYS: Way[] = ['a new chat', 'a follow-up', 'an answer again'];
const LEVELS = ['debug', 'info', 'warn', 'error'] as const;
const APP = { tokenClass: 'session' };
/** Without a person, a container or a parent there is nothing to ask the query service about. */
const keyless = (): Json => {
  const { queries, tiles, ...rest } = twoTiles() as Json;
  return { ...rest, queries: { [WORDS.query]: queries[WORDS.query] }, tiles: [tiles[0]] };
};

describe('a chat turn about an open dashboard', function () {
  this.timeout(20_000);
  let made: Seed;
  let routers: ReturnType<typeof buildRouters>;
  let deps: ReturnType<typeof turnWorld>['deps'];
  let stored: DashboardDto;

  const mine = (own: Partial<DashboardDto> = {}): DashboardDto => dashboard({ orgId: String(ORG), ownerUserId: String(ACTORS.A.userId), version: 7, ...own });
  const keep = (d: DashboardDto, more: Json = {}): void => {
    stored = d;
    setDashboardRepository({ ...oneDashboard(d), ...more } as never);
  };
  /** The query service names the container, or does not, or cannot say. */
  /** `silent`: it answers and says nothing of the container. */
  let sees: string | null | undefined;

  beforeEach(() => {
    const world = turnWorld();
    made = world.s;
    made.store.stubNotifications();
    registerAppUpstreams({ aiBackend: 'http://ai.test', jwtSecret: 'j', scopedJwtSecret: 's', iamBackend: 'http://iam.test' } as never);
    sinon.stub(availability, 'DASHBOARDS_AVAILABLE').value(true);
    sinon.stub(DashboardsFeature, 'isOn').resolves(true);
    sinon.stub(drain, 'refuseIfDraining').resolves(false);
    stubPeople();
    deps = world.deps;
    routers = buildRouters({ stop: false, deps });
    keep(mine());
    sees = 'Team space';
    made.ai.replyWith(/dashboard-tiles\/describe/, () => (sees === undefined
      ? { status: 503, body: { detail: 'away' } }
      : { status: 200, body: { tiles: [], requests: [], names: sees === 'silent' ? [] : [{ kind: 'container', id: WORDS.container, name: sees }] } }));
  });
  afterEach(() => {
    registerUpstreams({});
    setDashboardRepository();
    sinon.restore();
  });

  const url = (way: Way): string => {
    if (way === 'a new chat') return '/stream';
    const id = way === 'a follow-up' ? 'C3' : 'C11';
    return urlOf(CONVERSATION_ROUTES.find((r) => r.id === id)!, { conversationId: made.ids.chat, messageId: made.messageIds.chat });
  };
  const post = (kind: 'chat' | 'agent', to: string, body: Json, as: Json = APP): Promise<RouteOutcome> =>
    invokeRoute(routers[kind], { method: 'post', url: to, body, request: { params: {} }, user: { userId: String(ACTORS.A.userId), orgId: String(ORG), email: 'x@example.com', ...as } });
  const bodyOf = (way: Way, more: Json = {}): Json => ({
    chatMode: 'internal_search', ...(way !== 'an answer again' && { query: 'Leave the first one out' }), dashboardId: DASHBOARD, ...more,
  });
  /** The body of the one request the model's service was sent. */
  const given = async (way: Way, more: Json = {}): Promise<Json> => {
    const pending = post('chat', url(way), bodyOf(way, more));
    let ended: RouteOutcome | undefined;
    void pending.then((out) => { ended = out; });
    for (let n = 0; n < 200 && made.ai.streamCalls.length === 0 && ended === undefined; n += 1) await new Promise((r) => setTimeout(r, 5));
    expect(ended?.error?.message, way).to.equal(undefined);
    made.ai.send('RUN_FINISHED', { runId: 'run-root', result: { answer: 'Done.', citations: [], confidence: 'High' } });
    made.ai.finish();
    await pending;
    await settle();
    expect(made.ai.streamCalls, way).to.have.length(1);
    return made.ai.streamCalls[0]!.body as Json;
  };
  const refusedBy = async (way: Way, as: Json = APP): Promise<{ status: unknown; reason: unknown; text: string }> => {
    made.store.writes.length = 0;
    const out = await post('chat', url(way), bodyOf(way), as);
    await settle();
    expect(made.ai.streamCalls, `${way}: the model`).to.deep.equal([]);
    expect(made.store.writes, `${way}: the store`).to.deep.equal([]);
    expect(out.res.body, `${way}: the stream`).to.equal('');
    const error = out.error as unknown as { statusCode?: number; metadata?: Json } | undefined;
    return { status: error?.statusCode, reason: error?.metadata?.reasonCode, text: JSON.stringify(out.body) };
  };

  for (const way of WAYS) {
    it(`${way}: its owner's model has what the store holds now, with its id and version`, async () => {
      expect((await given(way)).dashboard).to.deep.equal({ id: DASHBOARD, version: 7, definition: twoTiles() });
    });

    it(`${way}: nothing the body says of a dashboard is handed on`, async () => {
      const forged = { id: 'forged', version: 99, definition: { title: 'Forged words' } };
      const sent = await given(way, { dashboard: forged, definition: forged.definition, attachedDashboard: forged, baseVersion: 99 });
      expect(sent.dashboard).to.deep.equal({ id: DASHBOARD, version: 7, definition: twoTiles() });
      expect(JSON.stringify(sent)).to.not.match(/orged/);
      made.ai.calls.length = 0;
    });

    it(`${way}: without an id no dashboard is read or handed on, whatever the body holds`, async () => {
      const findOpenable = sinon.spy();
      keep(mine(), { findOpenable });
      const sent = await given(way, { dashboardId: undefined, dashboard: { id: DASHBOARD, version: 1, definition: twoTiles() } });
      expect(sent).to.not.have.property('dashboard');
      expect(findOpenable.called).to.equal(false);
    });

    it(`${way}: not theirs, only shared with them, of another organisation, gone, or none: one 404, and nothing of the turn is kept`, async () => {
      keep(mine({ ownerUserId: String(ACTORS.B.userId) }));
      const before = await refusedBy(way);
      // With a code of its own: the chat of the turn may be what is gone, and is a 404 too.
      expect(before).to.include({ status: 404, reason: 'dashboard_not_found' });
      const cases: Array<[string, () => void]> = [
        ['a reader', () => keep(mine(), { findOpenable: async () => ({ relation: 'reader', dashboard: mine({ ownerUserId: String(ACTORS.B.userId) }) }) })],
        ['another organisation', () => keep(mine({ orgId: 'f'.repeat(24) }))],
        ['gone', () => keep(mine(), { findOpenable: async () => null })],
      ];
      for (const [what, use] of cases) {
        use();
        expect(await refusedBy(way), what).to.deep.equal(before);
      }
      expect(before.text).to.not.contain(WORDS.title);
    });

    it(`${way}: how long the names took is left out of the log of the request`, async () => {
      const left = sinon.spy(context, 'leaveTimeOutOfLogs');
      await given(way);
      expect(left.called).to.equal(true);
    });

    it(`${way}: too many questions is told as that, and not as away`, async () => {
      sinon.stub(TileService.prototype, 'describe').rejects(new TooManyRequestsError('Too many dashboard requests under way'));
      expect(await refusedBy(way)).to.include({ status: 429 });
    });

    it(`${way}: one that is refused is in the audit, by its id alone`, async () => {
      const lines: string[] = [];
      // By hand: the route helper stubs the one logger there is, and a stub cannot be stubbed.
      const log = Logger.prototype as unknown as Json;
      const whole = LEVELS.map((level) => log[level]);
      LEVELS.forEach((level) => { log[level] = (...args: unknown[]) => { lines.push(JSON.stringify(args)); }; });
      keep(mine({ ownerUserId: String(ACTORS.B.userId) }));
      try {
        await refusedBy(way);
      } finally {
        LEVELS.forEach((level, n) => { log[level] = whole[n]; });
      }
      const said = lines.filter((line) => line.includes('dashboard.open'));
      expect(said).to.have.length(1);
      expect(said[0]).to.contain(DASHBOARD).and.to.contain('not_found').and.to.not.contain(WORDS.title);
    });

    it(`${way}: where dashboards are off, or this build has none, it is the same 404`, async () => {
      keep(mine(), { findOpenable: async () => null });
      const none = await refusedBy(way);
      keep(mine());
      (DashboardsFeature.isOn as sinon.SinonStub).resolves(false);
      expect(await refusedBy(way)).to.deep.equal(none);
      (DashboardsFeature.isOn as sinon.SinonStub).resolves(true);
      sinon.stub(availability, 'DASHBOARDS_AVAILABLE').value(false);
      routers = buildRouters({ stop: false, deps });
      expect(await refusedBy(way)).to.deep.equal(none);
    });

    it(`${way}: one that names what they cannot see is refused whole, and one nobody can say it of too`, async () => {
      sees = null;
      const hidden = await refusedBy(way);
      expect(hidden).to.include({ status: 409, reason: 'not_all_visible' });
      sees = undefined;
      const unknown = await refusedBy(way);
      expect(unknown).to.include({ status: 503, reason: 'unavailable' });
      sees = 'silent';
      expect(await refusedBy(way)).to.deep.equal(unknown);
      for (const { text } of [hidden, unknown]) expect(text).to.not.contain(WORDS.container);
    });

    it(`${way}: one with a part of a newer version is refused, for a save would lose it`, async () => {
      const own = twoTiles() as Json;
      keep(mine({ definition: readStored({ ...own, tiles: [...own.tiles, { id: 't3', type: 'map' }] }) }));
      expect(await refusedBy(way)).to.include({ status: 409, reason: 'newer_version' });
    });
  }

  it('one that names nobody and nothing is handed over without asking what they can see', async () => {
    sees = undefined;
    keep(mine({ definition: readStored(keyless()) }));
    expect((await given('a follow-up')).dashboard.definition).to.deep.equal(keyless());
  });

  it('the query service is asked with the token of the person, and about nothing else', async () => {
    await given('a follow-up');
    const asked = made.ai.calls.filter((c) => c.url.includes('dashboard-tiles'));
    expect(asked).to.have.length(1);
    expect(asked[0]!.headers['authorization']).to.equal('Bearer token');
    expect(asked[0]!.body).to.deep.equal({ definition: stored.definition!.data, timezone: 'UTC' });
  });

  it('a token of a program is refused, and so is an account that is closed', async () => {
    for (const as of [{ tokenClass: 'pat', isOAuth: true, principalKind: 'human', oauthScopes: ['conversation:chat'] }, { tokenClass: 'oauth', isOAuth: true, principalKind: 'human', oauthScopes: ['conversation:chat'] }])
      expect(await refusedBy('a new chat', as), as.tokenClass).to.include({ status: 403 });
    (getUserRepository().getAuthSnapshot as sinon.SinonStub).resolves({ role: 'member', isDisabled: true });
    expect(await refusedBy('a new chat')).to.include({ status: 401 });
  });

  it("every other route that takes a question answers 400: agents' chats, those without a stream, and the bot's", async () => {
    const at = (id: string): string => urlOf(CONVERSATION_ROUTES.find((r) => r.id === id)!, { conversationId: made.ids.chat, messageId: made.messageIds.chat });
    const agent = `/${AGENT_KEY}/conversations`;
    const turn = { query: 'Change it', dashboardId: DASHBOARD };
    const routes: Array<['chat' | 'agent', string, Json]> = [
      ['chat', '/create', { ...turn, chatMode: 'internal_search' }], ['chat', at('C1'), { ...turn, chatMode: 'internal_search' }],
      ['agent', agent, { ...turn, chatMode: 'quick' }], ['agent', `${agent}/stream`, { ...turn, chatMode: 'quick' }],
      ['agent', at('A1'), { ...turn, chatMode: 'quick' }], ['agent', at('A2'), { ...turn, chatMode: 'quick' }], ['agent', at('A4'), { chatMode: 'quick', dashboardId: DASHBOARD }],
      ...(['/internal/create', '/internal/stream', at('C2'), at('C4')].map((to) => ['chat', to, { ...turn, chatMode: 'internal_search' }] as ['chat', string, Json])),
      ...([`${agent}/internal/stream`, at('A3')].map((to) => ['agent', to, { ...turn, chatMode: 'quick' }] as ['agent', string, Json])),
    ];
    for (const [kind, to, body] of routes) {
      const out = await post(kind, to, body);
      expect(out.error?.statusCode, `${kind} ${to}`).to.equal(400);
      expect(JSON.stringify(out.body), `${kind} ${to}`).to.contain('dashboardId');
    }
    expect(made.ai.streamCalls).to.deep.equal([]);
  });

  it('no line of the log holds a word of it, given or refused', async () => {
    const lines: unknown[] = [];
    // By hand: the route helper stubs the one logger there is, and a stub cannot be stubbed.
    const log = Logger.prototype as unknown as Json;
    const whole = LEVELS.map((level) => log[level]);
    LEVELS.forEach((level) => { log[level] = (...line: unknown[]) => { lines.push(line.map((x) => (x instanceof Error ? String(x.stack) : x))); }; });
    try {
      await given('a follow-up');
      made.ai.calls.length = 0;
      sees = null;
      await refusedBy('a follow-up');
      sees = undefined;
      await refusedBy('a follow-up');
      keep(mine(), { findOpenable: async () => null });
      await refusedBy('a new chat');
    } finally {
      LEVELS.forEach((level, n) => { log[level] = whole[n]; });
    }
    expect(lines, 'something was written').to.not.deep.equal([]);
    const text = JSON.stringify(lines);
    for (const word of [WORDS.title, WORDS.value, WORDS.tile, WORDS.query, WORDS.container]) expect(text, word).to.not.contain(word);
  });
});
