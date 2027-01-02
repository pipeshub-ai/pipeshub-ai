/** The real schedule router and the real connection check, over HTTP, against stand-ins of the connector and the query service. */
import 'reflect-metadata';
import { expect } from 'chai';
import express from 'express';
import { Container } from 'inversify';
import { AddressInfo } from 'node:net';
import { createServer, Server, ServerResponse } from 'node:http';
import { registerUpstreams } from '../../../src/libs/http/upstream-call';
import { ErrorMiddleware } from '../../../src/libs/middlewares/error.middleware';
import { InMemoryScheduleStore } from '../../../src/modules/agent-harness/adapters/in-memory-schedules';
import { ScheduleFirer } from '../../../src/modules/agent-harness/application/schedule-firer';
import { ScheduleService } from '../../../src/modules/agent-harness/application/schedule-service';
import { AGENT_HARNESS_SCHEDULES } from '../../../src/modules/agent-harness/composition';
import { createScheduleRouter, SCHEDULES_PREFIX } from '../../../src/modules/agent-harness/transport/schedule-routes';
import { ADMIN_USER, ALICE, BOB, FakeActors, FakeAdmission, FakeSetting, FakeTriggerSettings, ORG, TestClock } from './support/schedules';
import { testControlPlane } from '../control-plane/support/in-memory';

const BODY = {
  name: 'Digest', agentKey: 'support-agent', input: { query: 'Summarise' },
  trigger: { kind: 'cron', cron: '0 9 * * 1', timeZone: 'Europe/Berlin' },
};
const listen = async (server: Server): Promise<string> => {
  if (!server.listening) await new Promise((resolve) => server.once('listening', resolve));
  return `http://127.0.0.1:${String((server.address() as AddressInfo).port)}`;
};

describe('whose connections a schedule may name', () => {
  let api: Server; let connector: Server; let query: Server; let base: string;
  let caller: Record<string, unknown>; let store: InMemoryScheduleStore; let service: ScheduleService;
  let seen: Array<{ url: string; authorization: string | undefined }>;
  let broken: ((res: ServerResponse) => void) | null;
  // Owner null: the organization's.
  const connections: Record<string, { type: string; owner: string | null }> = {
    'org-jira': { type: 'jira', owner: null }, 'org-dc': { type: 'jira data center', owner: null }, 'org-slack': { type: 'slack', owner: null },
    alices: { type: 'Jira', owner: ALICE }, bobs: { type: 'jira', owner: BOB },
  };

  beforeEach(async () => {
    seen = []; broken = null; caller = { userId: ALICE, orgId: ORG, tokenClass: 'session' };
    // As in the product: it mounts the same routes without wiring them, so every one refuses.
    query = createServer((_req, res) => { res.writeHead(403, { 'content-type': 'application/json' }); res.end('{"detail":"Actions are disabled for this organization."}'); }).listen(0, '127.0.0.1');
    connector = createServer((req, res) => {
      seen.push({ url: String(req.url), authorization: req.headers.authorization });
      if (broken) return broken(res);
      const id = decodeURIComponent(String(req.url).split('/').pop() ?? '');
      const found = Object.hasOwn(connections, id) ? connections[id] : undefined;
      const ok = found && (found.owner === null || req.headers.authorization === `Bearer ${found.owner}`);
      res.writeHead(ok ? 200 : 404, { 'content-type': 'application/json' });
      res.end(JSON.stringify(ok ? { status: 'success', instance: { _id: id, toolsetType: found.type } } : { detail: 'This toolset was not found' }));
    }).listen(0, '127.0.0.1');
    const [aiBackend, connectorBackend] = [await listen(query), await listen(connector)];
    registerUpstreams({ query: [aiBackend], connector: [connectorBackend] });
    store = new InMemoryScheduleStore(new TestClock(Date.parse('2026-07-01T00:00:00.000Z')));
    const actors = new FakeActors(); const setting = new FakeSetting(); const admission = new FakeAdmission();
    const container = new Container();
    container.bind('AppConfig').toConstantValue({ aiBackend, connectorBackend });
    container.bind('AuthMiddleware').toConstantValue({
      authenticate: (req: Record<string, unknown>, _res: unknown, next: () => void) => { req['user'] = { ...caller }; next(); },
    });
    service = new ScheduleService({
      transaction: testControlPlane(), store, firer: new ScheduleFirer({ store, admission, actors, setting }), actors, setting,
      triggers: new FakeTriggerSettings(), slackBots: { hasBot: async () => true }, agentVersions: { resolve: async () => 1 },
    });
    container.bind(AGENT_HARNESS_SCHEDULES).toConstantValue(service);
    const app = express();
    app.use(express.json());
    app.use(SCHEDULES_PREFIX, createScheduleRouter(container));
    app.use(ErrorMiddleware.handleError());
    api = app.listen(0, '127.0.0.1');
    base = await listen(api);
  });
  afterEach(() => { api.closeAllConnections(); api.close(); for (const s of [query, connector]) { s.closeAllConnections(); s.close(); } registerUpstreams({}); });

  const call = async (method: string, path: string, body?: unknown, headers: Record<string, string> = {}) => {
    const r = await fetch(`${base}${SCHEDULES_PREFIX}${path}`, {
      method, headers: { 'content-type': 'application/json', authorization: `Bearer ${String(caller['userId'])}`, ...headers },
      ...(body !== undefined ? { body: JSON.stringify(body) } : {}),
    });
    const text = await r.text();
    return { status: r.status, json: text ? JSON.parse(text) : null };
  };
  const make = (held?: unknown) => call('POST', '', held === undefined ? BODY : { ...BODY, connections: held });
  const count = async () => (await call('GET', '')).json.schedules.length;
  const said = (r: { status: number; json: any }) => { const error = { ...r.json.error }; delete error.requestId; delete error.timestamp; return JSON.stringify([r.status, error]); };

  it('takes the organization’s and one’s own, asked as the person', async () => {
    expect((await make({ jira: 'alices', slack: 'org-slack' })).status).to.equal(201);
    expect(seen.map((s) => s.url).sort()).to.deep.equal(['/api/v1/toolsets/instances/alices', '/api/v1/toolsets/instances/org-slack']);
    expect(new Set(seen.map((s) => s.authorization))).to.deep.equal(new Set([`Bearer ${ALICE}`]));
    expect((await make({ jiradatacenter: 'org-dc' })).status).to.equal(201);
  });

  it('answers another’s, one that never was, and one of another app with the same words, and stores nothing', async () => {
    const answers: string[] = [];
    for (const held of [{ jira: 'bobs' }, { jira: 'never-was' }, { jira: 'org-slack' }, { jira: 'org-dc' }, { jira: 'alices', slack: 'bobs' }, { constructor: 'org-jira' }, { jira: '..' }, { jira: '.' }]) answers.push(said(await make(held)));
    expect(new Set(answers).size, answers.join('\n')).to.equal(1);
    expect(JSON.parse(answers[0]!)[0]).to.equal(400);
    expect(await count()).to.equal(0);
    const id = (await make()).json.schedule.id as string;
    for (const other of ['bobs', 'never-was', 'org-slack']) expect(said(await call('PUT', `/${id}/connections/jira`, { instanceId: other }))).to.equal(answers[0]);
    expect((await store.get(ORG, id))?.connections).to.equal(undefined);
  });

  it('an administrator names no other person’s connection either, and nobody keeps one on another’s schedule', async () => {
    const id = (await make()).json.schedule.id as string;
    caller = { userId: ADMIN_USER, orgId: ORG, role: 'admin', tokenClass: 'session' };
    expect((await make({ jira: 'alices' })).status).to.equal(400);
    expect((await call('PUT', `/${id}/connections/jira`, { instanceId: 'org-jira' })).status).to.equal(404);
    caller = { userId: BOB, orgId: ORG, tokenClass: 'session' };
    expect((await call('PUT', `/${id}/connections/jira`, { instanceId: 'bobs' })).status).to.equal(404);
    expect((await store.get(ORG, id))?.connections).to.equal(undefined);
  });

  it('reads and keeps a schedule’s connections for its own person only', async () => {
    const id = (await make({ jira: 'alices' })).json.schedule.id as string;
    expect(await service.connections(ORG, ALICE, id)).to.deep.equal({ jira: 'alices' });
    expect(await service.connections(ORG, BOB, id)).to.equal(null);
    expect(await service.keepConnection(ORG, BOB, id, 'slack', 'bobs')).to.equal(null);
    expect((await store.get(ORG, id))?.connections).to.deep.equal({ jira: 'alices' });
  });

  it('a change of a schedule takes no connections, and the one held stays', async () => {
    const made = (await make({ jira: 'alices' })).json.schedule;
    for (const held of [{ jira: 'bobs' }, { jira: 'org-jira' }, {}]) {
      expect((await call('PATCH', `/${made.id}`, { revision: made.revision, name: 'x', connections: held })).status).to.equal(400);
    }
    expect((await call('PATCH', `/${made.id}`, { revision: made.revision, name: 'x' })).status).to.equal(200);
    expect((await call('PUT', `/${made.id}/connections/jira`, { instanceId: 'org-jira' })).json).to.deep.equal({ instanceId: 'alices' });
    expect((await store.get(ORG, made.id))?.connections).to.deep.equal({ jira: 'alices' });
  });

  for (const token of [{ oauthClientId: 'app-1' }, { oauthClientId: 'pat-1' }, { principalKind: 'app' }, { principalKind: 'service_account' }]) {
    it(`a token (${JSON.stringify(token)}) is refused before any connection is asked about`, async () => {
      caller = { userId: ALICE, orgId: ORG, isOAuth: true, oauthScopes: ['agent:execute', 'agent:read'], ...token };
      expect((await make({ jira: 'alices' })).status).to.equal(403);
      expect(seen).to.deep.equal([]);
    });
  }

  it('stores nothing when the check cannot be answered', async () => {
    const json = { 'content-type': 'application/json' };
    const faults: Array<(res: ServerResponse) => void> = [
      (res) => { res.writeHead(500); res.end('{}'); },
      (res) => { res.writeHead(200, json); res.end('{}'); },
      (res) => { res.writeHead(200, { 'content-type': 'text/html' }); res.end('<html>jira</html>'); },
      (res) => { res.writeHead(200, json); res.end(JSON.stringify({ instance: { toolsetType: ['jira'] } })); },
      (res) => { res.destroy(); },
    ];
    const answers: unknown[] = [];
    // An answer that names no app is a "no"; one that cannot be read is no answer.
    const unchecked = [503, 'SCHEDULE_CONNECTION_UNCHECKED'];
    const none = [400, 'HTTP_AGENT_HARNESS_SCHEDULE_INVALID'];
    for (const fault of faults) {
      broken = fault; seen = [];
      const refused = await make({ jira: 'alices' });
      expect(seen).to.not.have.length(0);
      answers.push([refused.status, refused.json?.error?.code]);
      expect(JSON.stringify(refused.json)).to.not.contain('127.0.0.1');
    }
    broken = null;
    expect(await count()).to.equal(0);
    broken = faults[0]!;
    // Without the field a schedule is made while the check is down.
    expect((await make()).status).to.equal(201);
    expect((await make({})).status).to.equal(201);
    expect(answers).to.deep.equal([unchecked, none, unchecked, none, unchecked]);
  });

  it('no answer shows the connections, to the person or an administrator', async () => {
    const id = (await make({ jira: 'alices' })).json.schedule.id as string;
    const shown = [(await call('GET', '')).json, (await call('GET', `/${id}`)).json];
    caller = { userId: ADMIN_USER, orgId: ORG, role: 'admin', tokenClass: 'session' };
    shown.push((await call('GET', `/${id}`)).json, (await call('GET', `/${id}/firings`)).json);
    expect(JSON.stringify(shown)).to.not.contain('alices');
  });

  it('a right lost after saving: a later keep is refused, the schedule keeps what it had', async () => {
    const id = (await make({ jira: 'alices' })).json.schedule.id as string;
    delete connections['alices'];
    try {
      expect((await call('PUT', `/${id}/connections/jira`, { instanceId: 'alices' })).status).to.equal(400);
      expect((await store.get(ORG, id))?.connections).to.deep.equal({ jira: 'alices' });
    } finally { connections['alices'] = { type: 'Jira', owner: ALICE }; }
  });
});
