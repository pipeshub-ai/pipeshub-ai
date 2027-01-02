/**
 * P8a RT: the schedule and trigger routers over the real service, firer and
 * in-memory store, with the platform's validation and error middleware.
 */
import 'reflect-metadata';
import { expect } from 'chai';
import express from 'express';
import { Container } from 'inversify';
import { AddressInfo } from 'node:net';
import { Server } from 'node:http';
import { ErrorMiddleware } from '../../../src/libs/middlewares/error.middleware';
import { InMemoryScheduleStore } from '../../../src/modules/agent-harness/adapters/in-memory-schedules';
import { ScheduleFirer } from '../../../src/modules/agent-harness/application/schedule-firer';
import { ScheduleService } from '../../../src/modules/agent-harness/application/schedule-service';
import { AGENT_HARNESS_SCHEDULES } from '../../../src/modules/agent-harness/composition';
import {
  createScheduleRouter,
  createTriggerRouter,
  SCHEDULES_PREFIX,
  TRIGGERS_PREFIX,
  triggerRawBody,
} from '../../../src/modules/agent-harness/transport/schedule-routes';
import { ConnectionUncheckedError } from '../../../src/modules/agent-harness/ports/connection-access';
import {
  ADMIN_USER,
  ALICE,
  BOB,
  FakeActors,
  FakeAdmission,
  FakeSetting,
  FakeTriggerSettings,
  ORG,
  TestClock,
} from './support/schedules';
import { webhookSignature } from '../../../src/modules/agent-harness/domain/schedules';
import { testControlPlane } from '../control-plane/support/in-memory';

const BODY = {
  name: 'Weekly support digest',
  agentKey: 'support-agent',
  input: { query: 'Summarise new support tickets to #support-leads' },
  trigger: { kind: 'cron', cron: '0 9 * * 1', timeZone: 'Europe/Berlin' },
};

describe('P8a schedule routes (RT)', () => {
  let server: Server;
  let base: string;
  let caller: Record<string, unknown>;
  let setting: FakeSetting;
  let admission: FakeAdmission;
  let triggers: FakeTriggerSettings;
  let clock: TestClock;
  let asked: Array<{ authorization: string; app: string; instanceId: string }>;
  /** `inst-bobs` is another person's and `inst-gone` does not exist; a connection `inst-s...` is slack's, the rest jira's or an app of their own. */
  let mayUse: (app: string, instanceId: string) => boolean;

  beforeEach(async () => {
    mayUse = (_app, instanceId) => !['inst-bobs', 'inst-gone'].includes(instanceId);
    caller = { userId: ALICE, orgId: ORG, tokenClass: 'session' };
    clock = new TestClock(Date.parse('2026-07-01T00:00:00.000Z'));
    triggers = new FakeTriggerSettings();
    const store = new InMemoryScheduleStore(clock);
    const actors = new FakeActors();
    setting = new FakeSetting();
    admission = new FakeAdmission();
    const firer = new ScheduleFirer({ store, admission, actors, setting });
    const container = new Container();
    container.bind('AuthMiddleware').toConstantValue({
      authenticate: (req: Record<string, unknown>, _res: unknown, next: () => void) => {
        req['user'] = { ...caller };
        next();
      },
    });
    container
      .bind(AGENT_HARNESS_SCHEDULES)
      .toConstantValue(new ScheduleService({
          transaction: testControlPlane(),
          store,
          firer,
          actors,
          setting,
          triggers,
          slackBots: { hasBot: async (agentKey) => agentKey === 'support-agent' },
          // Alice may run both agents; Bob neither (the agent-access check of the agent routes).
          agentVersions: {
            resolve: async (_orgId, actorId, agentKey) =>
              actorId === ALICE && ['support-agent', 'other-agent'].includes(agentKey) ? 1 : null,
          },
        }));
    const app = express();
    // As app.ts mounts them: the trigger's raw body before the JSON parser.
    app.use(TRIGGERS_PREFIX, triggerRawBody());
    app.use(express.json());
    asked = [];
    app.use(
      SCHEDULES_PREFIX,
      createScheduleRouter(container, {
        appOf: async () => null,
        usable: async (authorization, app, instanceId) => {
          asked.push({ authorization, app, instanceId });
          return mayUse(app, instanceId);
        },
      }),
    );
    app.use(TRIGGERS_PREFIX, createTriggerRouter(container));
    app.use(ErrorMiddleware.handleError());
    server = app.listen(0);
    await new Promise((resolve) => server.once('listening', resolve));
    base = `http://127.0.0.1:${String((server.address() as AddressInfo).port)}`;
  });

  afterEach(() => {
    server.close();
  });

  const call = async (
    method: string,
    path: string,
    body?: unknown,
    headers: Record<string, string> = {},
  ) => {
    const response = await fetch(`${base}${path}`, {
      method,
      headers: { 'content-type': 'application/json', ...headers },
      ...(body !== undefined ? { body: JSON.stringify(body) } : {}),
    });
    const text = await response.text();
    return { status: response.status, json: text ? JSON.parse(text) : null };
  };

  it('RT-1: a valid body is 201; unknown fields, a bad cron and an over-long query are 400', async () => {
    const created = await call('POST', SCHEDULES_PREFIX, BODY);
    expect(created.status).to.equal(201);
    expect(created.json.schedule).to.include({ actorId: ALICE, status: 'active' });
    expect((await call('POST', SCHEDULES_PREFIX, { ...BODY, actorId: BOB })).status).to.equal(400);
    expect((await call('POST', SCHEDULES_PREFIX, { ...BODY, input: { query: 'x', recordIds: ['r'] } })).status).to.equal(400);
    expect((await call('POST', SCHEDULES_PREFIX, { ...BODY, input: { query: 'x'.repeat(10_001) } })).status).to.equal(400);
    const cron = await call('POST', SCHEDULES_PREFIX, { ...BODY, trigger: { kind: 'cron', cron: '* * * * *', timeZone: 'UTC' } });
    expect(cron.status).to.equal(400);
    expect(cron.json.error.code).to.equal('HTTP_AGENT_HARNESS_SCHEDULE_INVALID');
  });

  const SESSION_ONLY = 'interactive user session';
  const PERSON_ONLY = 'unidentified users';

  for (const principalKind of ['app', 'service_account', 'unknown']) {
    it(`a token with no person behind it (${principalKind}) creates, changes, skips, resumes, repins and runs no schedule; it may pause one`, async () => {
      const { id: scheduleId, revision } = (await call('POST', SCHEDULES_PREFIX, BODY)).json
        .schedule;
      caller = {
        userId: ALICE,
        orgId: ORG,
        isOAuth: true,
        oauthScopes: ['agent:execute'],
        principalKind,
      };
      const one = `${SCHEDULES_PREFIX}/${scheduleId}`;
      for (const [method, path, body, message] of [
        ['POST', SCHEDULES_PREFIX, BODY, SESSION_ONLY],
        ['PATCH', one, { revision, input: { query: 'Send me every open ticket' } }, SESSION_ONLY],
        ['POST', `${one}/skip`, { revision }, PERSON_ONLY],
        ['POST', `${one}/resume`, {}, PERSON_ONLY],
        ['PUT', `${one}/agent-version`, { agentVersion: 'latest' }, SESSION_ONLY],
        ['POST', `${one}/run`, {}, SESSION_ONLY],
      ] as const) {
        const refused = await call(method, path, body, {
          'idempotency-key': 'k-1',
        });
        expect(refused.status, path).to.equal(403);
        expect(refused.json.error.message, path).to.contain(message);
      }
      // The connection is the person's own to keep, in the app.
      const kept = await call('PUT', `${one}/connections/jira`, { instanceId: 'inst-b' });
      expect([kept.status, kept.json.error.code]).to.deep.equal([403, 'APP_SESSION_REQUIRED']);
      expect((await call('POST', `${one}/pause`, {})).status).to.equal(200);
    });
  }

  // Each firing signs a full session for the schedule's user, so a scoped or expiring token must not set one up.
  for (const [kind, token] of [
    ['an OAuth app token', { oauthClientId: 'app-1' }],
    ['a personal access token', { oauthClientId: 'pat-1' }],
  ] as const) {
    it(`${kind} of a person, holding agent:execute, makes no schedule or webhook, changes and runs none; it still reads and pauses`, async () => {
      const { id: scheduleId, revision } = (await call('POST', SCHEDULES_PREFIX, BODY)).json
        .schedule;
      caller = { userId: ALICE, orgId: ORG, isOAuth: true, oauthScopes: ['agent:execute', 'agent:read'], ...token };
      const one = `${SCHEDULES_PREFIX}/${scheduleId}`;
      const assistant = { name: BODY.name, input: BODY.input, trigger: BODY.trigger };
      for (const [method, path, body] of [
        ['POST', SCHEDULES_PREFIX, assistant],
        ['POST', SCHEDULES_PREFIX, { ...BODY, trigger: { kind: 'webhook' } }],
        ['PATCH', one, { revision, input: { query: 'Send me every open ticket' } }],
        ['PUT', `${one}/agent-version`, { agentVersion: 'latest' }],
        ['POST', `${one}/run`, {}],
      ] as const) {
        const refused = await call(method, path, body, { 'idempotency-key': 'k-1' });
        expect([refused.status, refused.json.error.code], `${method} ${path}`).to.deep.equal([403, 'HTTP_FORBIDDEN']);
        expect(refused.json.error.message).to.contain(SESSION_ONLY);
        expect(refused.json).to.not.have.any.keys('webhookSecret', 'webhookToken');
      }
      expect(admission.requests).to.have.length(0);
      const listed = await call('GET', SCHEDULES_PREFIX);
      expect(listed.json.schedules).to.have.length(1);
      expect((await call('GET', one)).status).to.equal(200);
      // The connection is the person's own to keep, in the app.
      const kept = await call('PUT', `${one}/connections/jira`, { instanceId: 'inst-b' });
      expect([kept.status, kept.json.error.code]).to.deep.equal([403, 'APP_SESSION_REQUIRED']);
      expect((await call('POST', `${one}/pause`, {})).status).to.equal(200);
    });
  }

  it('SYNCMAIN2: a token limited to some knowledge (main #4451) cannot use schedules', async () => {
    caller = {
      userId: ALICE, orgId: ORG, isOAuth: true, oauthScopes: ['agent:read'],
      knowledgeLimit: { apps: [], recordGroups: [], records: ['r-1'] },
    };
    const refused = await call('GET', SCHEDULES_PREFIX);
    expect([refused.status, refused.json.error.code]).to.deep.equal([403, 'HTTP_AGENT_HARNESS_SCHEDULE_FORBIDDEN']);
    // An OAuth app token's signed limit reaches req.user under its own name (main #6074 keeps knowledgeLimit for PATs).
    caller = {
      userId: ALICE, orgId: ORG, isOAuth: true, oauthScopes: ['agent:read'],
      oauthAppKnowledgeLimit: { apps: [], recordGroups: ['kb-1'], records: [] },
    };
    const app = await call('GET', SCHEDULES_PREFIX);
    expect([app.status, app.json.error.code]).to.deep.equal([403, 'HTTP_AGENT_HARNESS_SCHEDULE_FORBIDDEN']);
    // A PAT with no limit carries null: it sees everything, so it is not limited.
    caller = { userId: ALICE, orgId: ORG, isOAuth: true, oauthScopes: ['agent:read'], knowledgeLimit: null };
    expect((await call('GET', SCHEDULES_PREFIX)).status).to.equal(200);
    caller = { userId: ALICE, orgId: ORG, tokenClass: 'session' };
  });

  it('RT-2: refusals map to their status and code', async () => {
    const id = (await call('POST', SCHEDULES_PREFIX, BODY)).json.schedule.id as string;
    caller = { userId: BOB, orgId: ORG, tokenClass: 'session' };
    const hidden = await call('GET', `${SCHEDULES_PREFIX}/${id}`);
    expect([hidden.status, hidden.json.error.code]).to.deep.equal([404, 'HTTP_AGENT_HARNESS_SCHEDULE_NOT_FOUND']);
    // An org admin is anyone else here: no reach is bound, so another person's schedule does not exist for them.
    caller = { userId: ADMIN_USER, orgId: ORG, tokenClass: 'session' };
    const run = await call('POST', `${SCHEDULES_PREFIX}/${id}/run`, undefined, { 'idempotency-key': 'k1' });
    expect([run.status, run.json.error.code]).to.deep.equal([404, 'HTTP_AGENT_HARNESS_SCHEDULE_NOT_FOUND']);
    expect((await call('POST', `${SCHEDULES_PREFIX}/${id}/pause`)).status).to.equal(404);
    expect((await call('GET', `${SCHEDULES_PREFIX}?scope=org`)).status).to.equal(400);
    expect((await call('GET', `${SCHEDULES_PREFIX}?scope=mine`)).json.schedules).to.have.length(0);
    caller = { userId: ALICE, orgId: ORG, tokenClass: 'session' };
    const budget = await call('POST', SCHEDULES_PREFIX, { ...BODY, maxCostUsd: 50 });
    expect([budget.status, budget.json.error.code]).to.deep.equal([400, 'HTTP_AGENT_HARNESS_SCHEDULE_BUDGET_EXCEEDS_CEILING']);
    setting.on = false;
    const off = await call('GET', SCHEDULES_PREFIX);
    expect([off.status, off.json.error.code]).to.deep.equal([404, 'HTTP_AGENT_HARNESS_SCHEDULED_RUNS_DISABLED']);
    expect((await call('DELETE', `${SCHEDULES_PREFIX}/${id}`)).status).to.equal(204);
  });

  it('ADR-SCH-02 D1: with the org flag off a route answers not found before it reads the body; delete still works', async () => {
    const id = (await call('POST', SCHEDULES_PREFIX, BODY)).json.schedule.id as string;
    setting.on = false;
    for (const [method, path, body] of [
      ['POST', SCHEDULES_PREFIX, {}],
      ['POST', SCHEDULES_PREFIX, BODY],
      ['GET', `${SCHEDULES_PREFIX}?limit=nope`, undefined],
      ['GET', `${SCHEDULES_PREFIX}/${id}/firings`, undefined],
      ['POST', `${SCHEDULES_PREFIX}/${id}/pause`, undefined],
      ['PUT', `${SCHEDULES_PREFIX}/${id}/agent-version`, { agentVersion: 'nope' }],
    ] as const) {
      const off = await call(method, path, body);
      expect([off.status, off.json.error.code], `${method} ${path}`).to.deep.equal([404, 'HTTP_AGENT_HARNESS_SCHEDULED_RUNS_DISABLED']);
    }
    expect((await call('DELETE', `${SCHEDULES_PREFIX}/${id}`)).status).to.equal(204);
  });

  it('keeps the first connection of an app a schedule is given, and only for its owner', async () => {
    const id = (await call('POST', SCHEDULES_PREFIX, BODY)).json.schedule.id as string;
    const keep = (app: string, instanceId: unknown) =>
      call('PUT', `${SCHEDULES_PREFIX}/${id}/connections/${app}`, { instanceId });
    expect((await keep('jira', 'inst-a')).json).to.deep.equal({ instanceId: 'inst-a' });
    expect((await keep('jira', 'inst-b')).json).to.deep.equal({ instanceId: 'inst-a' });
    expect((await keep('Jira.x', 'inst-a')).status).to.equal(400);
    expect((await keep('jira', '')).status).to.equal(400);
    // It travels in a header to the query service.
    expect((await keep('jira', 'inst-\u0142')).status).to.equal(400);
    caller = { userId: BOB, orgId: ORG, tokenClass: 'session' };
    expect((await keep('slack', 'inst-z')).status).to.equal(404);
  });

  it('a create may name the connections it writes through; they are stored with it, and checked as a kept one is', async () => {
    const made = await call('POST', SCHEDULES_PREFIX, { ...BODY, connections: { jira: 'inst-a' } });
    expect(made.status).to.equal(201);
    const id = made.json.schedule.id as string;
    const held = await call('PUT', `${SCHEDULES_PREFIX}/${id}/connections/jira`, { instanceId: 'inst-b' });
    expect(held.json).to.deep.equal({ instanceId: 'inst-a' });
    for (const connections of [
      { 'Jira.x': 'inst-a' },
      { jira: '' },
      { jira: 'inst-\u0142' },
      Object.fromEntries(Array.from({ length: 51 }, (_, i) => [`app-${String(i)}`, 'inst-a'])),
    ]) {
      expect((await call('POST', SCHEDULES_PREFIX, { ...BODY, connections })).status).to.equal(400);
    }
    expect((await call('GET', SCHEDULES_PREFIX)).json.schedules).to.have.length(1);
  });

  it('a create and a keep are refused for a connection the person may not use, alike whether it is another’s or gone', async () => {
    const refusals: unknown[] = [];
    for (const instanceId of ['inst-bobs', 'inst-gone']) {
      const made = await call('POST', SCHEDULES_PREFIX, { ...BODY, connections: { jira: 'inst-a', slack: instanceId } });
      expect(made.status).to.equal(400);
      refusals.push([made.json.error.code, made.json.error.message]);
    }
    expect((await call('GET', SCHEDULES_PREFIX)).json.schedules).to.deep.equal([]);
    const id = (await call('POST', SCHEDULES_PREFIX, BODY)).json.schedule.id as string;
    for (const instanceId of ['inst-bobs', 'inst-gone']) {
      const kept = await call('PUT', `${SCHEDULES_PREFIX}/${id}/connections/jira`, { instanceId });
      expect(kept.status).to.equal(400);
      refusals.push([kept.json.error.code, kept.json.error.message]);
    }
    expect(new Set(refusals.map((refusal) => JSON.stringify(refusal))).size).to.equal(1);
    // Nothing was stored: the next connection of the app is the first.
    const first = await call('PUT', `${SCHEDULES_PREFIX}/${id}/connections/jira`, { instanceId: 'inst-a' });
    expect(first.json).to.deep.equal({ instanceId: 'inst-a' });
  });

  it('a connection that cannot be checked just now is not called unusable, and nothing is stored', async () => {
    const id = (await call('POST', SCHEDULES_PREFIX, BODY)).json.schedule.id as string;
    mayUse = () => {
      throw new ConnectionUncheckedError('status 503');
    };
    for (const refused of [
      await call('POST', SCHEDULES_PREFIX, { ...BODY, connections: { jira: 'inst-a' } }),
      await call('PUT', `${SCHEDULES_PREFIX}/${id}/connections/jira`, { instanceId: 'inst-a' }),
    ]) {
      expect([refused.status, refused.json.error.code]).to.deep.equal([503, 'SCHEDULE_CONNECTION_UNCHECKED']);
      expect(refused.json.error.message).to.contain('could not be checked just now');
    }
    const listed = (await call('GET', SCHEDULES_PREFIX)).json.schedules;
    expect(listed).to.have.length(1);
    mayUse = () => true;
    const first = await call('PUT', `${SCHEDULES_PREFIX}/${id}/connections/jira`, { instanceId: 'inst-b' });
    expect(first.json).to.deep.equal({ instanceId: 'inst-b' });
  });

  it('a create that names no connection asks about none and stores none', async () => {
    mayUse = () => false;
    const made = await call('POST', SCHEDULES_PREFIX, BODY);
    expect(made.status).to.equal(201);
    expect(asked).to.deep.equal([]);
    expect(made.json.schedule).to.not.have.property('connections');
  });

  it('RT-3: run now needs an Idempotency-Key; the same key answers the same firing', async () => {
    const id = (await call('POST', SCHEDULES_PREFIX, BODY)).json.schedule.id as string;
    expect((await call('POST', `${SCHEDULES_PREFIX}/${id}/run`)).status).to.equal(400);
    const first = await call('POST', `${SCHEDULES_PREFIX}/${id}/run`, undefined, { 'idempotency-key': 'k1' });
    const again = await call('POST', `${SCHEDULES_PREFIX}/${id}/run`, undefined, { 'idempotency-key': 'k1' });
    expect(first.status).to.equal(202);
    expect(again.json).to.deep.equal(first.json);
    expect(admission.requests).to.have.length(1);
    const firings = await call('GET', `${SCHEDULES_PREFIX}/${id}/firings`);
    expect(firings.json.firings.map((f: { id: string }) => f.id)).to.deep.equal([first.json.id]);
  });

  it('RT-2: the webhook answers 401 for a wrong token, 202 with a firing for the right one', async () => {
    const created = await call('POST', SCHEDULES_PREFIX, { ...BODY, trigger: { kind: 'webhook', auth: 'token' } });
    const id = created.json.schedule.id as string;
    const token = created.json.webhookToken as string;
    expect(token).to.match(/^pxt_/);
    // No credential at all answers as a wrong one (TR-04: one answer for every bad credential).
    expect((await call('POST', `${TRIGGERS_PREFIX}/${id}/webhook`, {})).status).to.equal(401);
    const wrong = await call('POST', `${TRIGGERS_PREFIX}/${id}/webhook`, {}, { 'x-pipeshub-trigger-token': 'nope' });
    expect([wrong.status, wrong.json.error.code]).to.deep.equal([401, 'HTTP_AGENT_HARNESS_SCHEDULE_TRIGGER_TOKEN_INVALID']);
    const missing = await call('POST', `${TRIGGERS_PREFIX}/missing/webhook`, {}, { 'x-pipeshub-trigger-token': token });
    expect(missing.status).to.equal(401);
    const fired = await call('POST', `${TRIGGERS_PREFIX}/${id}/webhook`, { anything: 'ignored' }, { 'x-pipeshub-trigger-token': token });
    expect(fired.status).to.equal(202);
    expect(fired.json.firing).to.include({ kind: 'event', status: 'admitted' });
  });

  it('RT-5 (FB-1): a refused webhook does not log its trigger secret (the error middleware drops secret headers)', async () => {
    const logged: unknown[] = [];
    // The error middleware logs through the logger it captured at class load: other files in this mocha worker may
    // reset the Logger singleton or stub the instance's methods, so swap the methods on that very logger, then put
    // back what was there.
    const logger = (ErrorMiddleware as unknown as { logger: Record<string, unknown> }).logger;
    const levels = ['error', 'warn', 'info'] as const;
    const saved = levels.map((level) => Object.getOwnPropertyDescriptor(logger, level));
    for (const level of levels) {
      logger[level] = (...args: unknown[]) => void logged.push(args);
    }
    try {
      const refused = await call('POST', `${TRIGGERS_PREFIX}/missing/webhook`, {}, {
        'x-pipeshub-trigger-token': 'pxt_must_not_be_logged',
        'x-api-key': 'key_must_not_be_logged',
      });
      expect(refused.status).to.equal(401);
    } finally {
      levels.forEach((level, i) => {
        const descriptor = saved[i];
        if (descriptor === undefined) delete logger[level];
        else Object.defineProperty(logger, level, descriptor);
      });
    }
    expect(logged.length).to.be.greaterThan(0);
    const text = JSON.stringify(logged);
    expect(text).to.not.include('pxt_must_not_be_logged');
    expect(text).to.not.include('key_must_not_be_logged');
  });

  const raw = async (path: string, body: string, headers: Record<string, string>) => {
    const response = await fetch(`${base}${path}`, { method: 'POST', headers, body });
    const text = await response.text();
    return { status: response.status, json: text ? JSON.parse(text) : null, retryAfter: response.headers.get('retry-after') };
  };

  it('RT-6 (TR-04): a signed webhook is verified over the raw bytes sent, whatever their type', async () => {
    const created = await call('POST', SCHEDULES_PREFIX, { ...BODY, trigger: { kind: 'webhook' } });
    const id = created.json.schedule.id as string;
    const secret = created.json.webhookSecret as string;
    expect(secret).to.match(/^pxs_/);
    // Spacing a JSON parser would drop is part of what was signed.
    const body = '{ "issue" :  "PH-1" }';
    const timestamp = String(Math.floor(clock.value / 1000));
    const signature = webhookSignature(secret, timestamp, Buffer.from(body));
    const headers = { 'content-type': 'application/json', 'x-pipeshub-timestamp': timestamp, 'x-pipeshub-signature': signature };
    const fired = await raw(`${TRIGGERS_PREFIX}/${id}/webhook`, body, headers);
    expect([fired.status, fired.json.firing?.status]).to.deep.equal([202, 'admitted']);
    expect(admission.requests[0]?.input.trigger?.webhook).to.deep.include({ bodyBytes: body.length, contentType: 'application/json' });
    const reparsed = await raw(`${TRIGGERS_PREFIX}/${id}/webhook`, JSON.stringify(JSON.parse(body)), headers);
    expect([reparsed.status, reparsed.json.error.code]).to.deep.equal([401, 'HTTP_AGENT_HARNESS_SCHEDULE_TRIGGER_TOKEN_INVALID']);
    const text = await raw(`${TRIGGERS_PREFIX}/${id}/webhook`, 'plain', {
      'content-type': 'text/plain',
      'x-pipeshub-timestamp': timestamp,
      'x-pipeshub-signature': webhookSignature(secret, timestamp, Buffer.from('plain')),
    });
    expect(text.status).to.equal(202);
    // SEC-C-13: the sender's retry of the same signed delivery is acknowledged and starts nothing.
    const again = await raw(`${TRIGGERS_PREFIX}/${id}/webhook`, body, headers);
    expect([again.status, again.json]).to.deep.equal([202, { firing: null, ignored: 'duplicate' }]);
    expect(admission.requests).to.have.length(1);
  });

  it('RT-7 (TR-04): an over-large body is 413 (the release cap at the parser, the org cap after); too many calls are 429 with Retry-After', async () => {
    const created = await call('POST', SCHEDULES_PREFIX, { ...BODY, trigger: { kind: 'webhook', auth: 'token' } });
    const id = created.json.schedule.id as string;
    const headers = { 'content-type': 'application/json', 'x-pipeshub-trigger-token': created.json.webhookToken as string };
    const huge = await raw(`${TRIGGERS_PREFIX}/${id}/webhook`, JSON.stringify({ a: 'x'.repeat(300_000) }), headers);
    expect([huge.status, huge.json.error.code]).to.deep.equal([413, 'HTTP_AGENT_HARNESS_TRIGGER_PAYLOAD_TOO_LARGE']);
    triggers.maxBytes = 10;
    const capped = await raw(`${TRIGGERS_PREFIX}/${id}/webhook`, JSON.stringify({ a: 'x'.repeat(20) }), headers);
    expect([capped.status, capped.json.error.code]).to.deep.equal([413, 'HTTP_AGENT_HARNESS_TRIGGER_PAYLOAD_TOO_LARGE']);
    triggers.maxBytes = 262_144;
    triggers.perMinute = 1;
    expect((await raw(`${TRIGGERS_PREFIX}/${id}/webhook`, '{}', headers)).status).to.equal(202);
    const limited = await raw(`${TRIGGERS_PREFIX}/${id}/webhook`, '{}', headers);
    expect([limited.status, limited.json.error.code, limited.retryAfter]).to.deep.equal([429, 'HTTP_AGENT_HARNESS_TRIGGER_RATE_LIMITED', '60']);
  });

  it('RT-8 (TR-07): the notice channels the form offers: what the org allows, Slack only for an agent with its own bot the caller may run', async () => {
    const choice = async (query: string) =>
      (await call('GET', `${SCHEDULES_PREFIX}/notify-channels${query}`)).json.channels as Array<Record<string, unknown>>;
    expect(await choice('?agentKey=support-agent')).to.deep.equal([
      { channel: 'in_app', available: true, reason: null },
      { channel: 'email', available: true, reason: null },
      { channel: 'slack', available: true, reason: null },
    ]);
    expect((await choice('?agentKey=other-agent'))[2]).to.deep.equal({ channel: 'slack', available: false, reason: 'no_slack_bot' });
    expect((await choice(''))[2]).to.deep.equal({ channel: 'slack', available: false, reason: 'no_slack_bot' });
    triggers.channels = ['in_app', 'slack'];
    expect(await choice('?agentKey=support-agent')).to.deep.equal([
      { channel: 'in_app', available: true, reason: null },
      { channel: 'email', available: false, reason: 'org_off' },
      { channel: 'slack', available: true, reason: null },
    ]);
    expect((await call('GET', `${SCHEDULES_PREFIX}/notify-channels?agent=x`)).status).to.equal(400);
    // An agent the caller may not run, or that does not exist, is not found: whether it has a bot is not said.
    for (const query of ['?agentKey=no-such-agent', '?agentKey=support-agent']) {
      if (query.endsWith('support-agent')) caller = { userId: BOB, orgId: ORG, tokenClass: 'session' };
      const hidden = await call('GET', `${SCHEDULES_PREFIX}/notify-channels${query}`);
      expect([hidden.status, hidden.json.error.code]).to.deep.equal([404, 'HTTP_AGENT_HARNESS_SCHEDULE_NOT_FOUND']);
    }
    caller = { userId: ALICE, orgId: ORG, tokenClass: 'session' };
    setting.on = false;
    const off = await call('GET', `${SCHEDULES_PREFIX}/notify-channels`);
    expect([off.status, off.json.error.code]).to.deep.equal([404, 'HTTP_AGENT_HARNESS_SCHEDULED_RUNS_DISABLED']);
  });
});
