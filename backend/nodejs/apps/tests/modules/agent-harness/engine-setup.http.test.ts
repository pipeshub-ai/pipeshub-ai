/**
 * ENGINE-SETUP over HTTP: `GET …/model-accounts/coding-engine` answers `setup` (checked against the
 * `CodingEngineView` contract by the harness), with server commands for an org admin only, and an admin's
 * `fresh=1` asks the sandbox broker again. The operator's engine-readiness route answers the same setup on the
 * internal listener, and the CLI exits by it.
 */
import { expect } from 'chai';
import express from 'express';
import { Container } from 'inversify';
import { spawnSync } from 'node:child_process';
import { AddressInfo } from 'node:net';
import { Server } from 'node:http';
import { join } from 'node:path';
import sinon from 'sinon';
import { InMemoryCodingEnginePreferences } from '../../../src/modules/agent-harness/adapters/in-memory-coding-engine-preferences';
import { CodingEngineService } from '../../../src/modules/agent-harness/application/coding-engine-service';
import { ENABLE_ENGINES_COMMAND } from '../../../src/modules/agent-harness/application/engine-setup';
import { AGENT_HARNESS_CODING_ENGINES } from '../../../src/modules/agent-harness/composition';
import type { EngineAvailability } from '../../../src/modules/agent-harness/ports/engine-availability';
import {
  ENGINE_READINESS_PATH,
  engineReadinessHandler,
  engineReadinessSchema,
  type EngineReadinessAnswer,
} from '../../../src/modules/agent-harness/transport/engine-readiness-route';
import { ValidationMiddleware } from '../../../src/libs/middlewares/validation.middleware';
import { ErrorMiddleware } from '../../../src/libs/middlewares/error.middleware';
import * as identity from '../../../src/libs/repositories/identity';
import {
  EXIT,
  parseArgs,
  readinessUrl,
  run,
} from '../../../src/scripts/engine-readiness';
import { testControlPlane } from '../control-plane/support/in-memory';
import { Harness, startHarness } from './support/model-accounts';
import { FakeEngineCeilings } from './support/org-policy-fakes';

const MINE = '/api/v1/agent-harness/model-accounts/coding-engine';
const ADMIN = { userId: 'admin-1', orgId: 'org-1' };
const USER = { userId: 'u1', orgId: 'org-1' };

/** A broker whose health reads are counted: `forget` is how a fresh view asks it again. */
const countedBroker = () => {
  let asked = 0;
  let remembered = false;
  let engineRuns = true;
  const read =
    <T>(value: T) =>
    async (): Promise<T> => {
      if (!remembered) {
        asked += 1;
        remembered = true;
      }
      return value;
    };
  const availability: EngineAvailability = {
    unavailable: read(new Set<string>()),
    untrusted: read(new Set<string>()),
    modes: read(new Set(['docker', 'gvisor'])),
    sandboxMissing: read(false),
    forget: () => {
      remembered = false;
    },
  };
  return {
    availability,
    asked: () => asked,
    setEngineRuns: (on: boolean) => {
      engineRuns = on;
    },
    workers: {
      live: async (feature: string) =>
        feature === 'chat' || (engineRuns && feature === 'executor_engine'),
    },
  };
};

const codingEngines = (b: ReturnType<typeof countedBroker>) =>
  new CodingEngineService({
    ceilings: new FakeEngineCeilings(),
    access: {
      engineRefusals: async (_o, kinds) => new Map(kinds.map((k) => [k, null])),
      signInsCarried: async () => true,
    },
    preferences: new InMemoryCodingEnginePreferences(),
    transaction: testControlPlane(),
    availability: b.availability,
    engineWorkers: b.workers,
    labs: async () => true,
  });

describe('ENGINE-SETUP: the coding-engine view answers its setup checks', () => {
  let h: Harness;
  let b: ReturnType<typeof countedBroker>;

  beforeEach(async () => {
    h = await startHarness();
    b = countedBroker();
    if (h.container.isBound(AGENT_HARNESS_CODING_ENGINES))
      h.container.unbind(AGENT_HARNESS_CODING_ENGINES);
    h.container
      .bind(AGENT_HARNESS_CODING_ENGINES)
      .toConstantValue(codingEngines(b));
  });
  afterEach(() => h.close());

  it('ESH-1: a person reads setup, ready, with every check listed', async () => {
    h.setCaller(USER);
    const read = await h.call('GET', MINE);
    expect(read.status, read.text).to.equal(200);
    expect(read.json.setup.ready).to.equal(true);
    expect(
      read.json.setup.checks.map((c: { id: string }) => c.id),
    ).to.deep.equal([
      'engine_sandbox',
      'engine_runs',
      'isolation',
      'images',
      'models',
      'labs',
    ]);
  });

  it('ESH-2: an admin is told the installer command; a member the guide, with the same states', async () => {
    b.setEngineRuns(false);
    h.setCaller(ADMIN, true);
    const admin = (await h.call('GET', MINE)).json.setup;
    h.setCaller(USER, false);
    const member = (await h.call('GET', MINE)).json.setup;
    const runs = (setup: {
      checks: Array<{
        id: string;
        state: string;
        fix?: { kind: string; value: string };
      }>;
    }) => setup.checks.find((c) => c.id === 'engine_runs');
    expect(runs(admin)).to.deep.equal({
      id: 'engine_runs',
      state: 'action_needed',
      fix: { kind: 'server_command', value: ENABLE_ENGINES_COMMAND },
    });
    expect(runs(member)?.state).to.equal('action_needed');
    expect(runs(member)?.fix?.kind).to.equal('doc_link');
    expect(JSON.stringify(member)).to.not.contain('install.sh');
    expect(admin.ready).to.equal(false);
  });

  it("ESH-3: an admin's fresh=1 asks the broker again; a member's is read as without it", async () => {
    h.setCaller(ADMIN, true);
    await h.call('GET', MINE);
    expect(b.asked()).to.equal(1);
    await h.call('GET', MINE);
    expect(b.asked(), 'the remembered answer').to.equal(1);
    expect((await h.call('GET', `${MINE}?fresh=1`)).status).to.equal(200);
    expect(b.asked()).to.equal(2);
    h.setCaller(USER, false);
    expect((await h.call('GET', `${MINE}?fresh=1`)).status).to.equal(200);
    expect(b.asked(), "a member's fresh=1 does not reach the broker").to.equal(
      2,
    );
  });

  it('ESH-4: a query the route does not take is refused (400) without naming its value', async () => {
    h.setCaller(ADMIN, true);
    for (const query of ['fresh=yes', 'fresh=1&nocache=1', 'other=x']) {
      const refused = await h.call('GET', `${MINE}?${query}`);
      expect(refused.status, query).to.equal(400);
      expect(refused.text).to.not.contain('yes');
    }
  });

  it('ESH-5: a PUT answers the view without setup', async () => {
    h.setCaller(USER);
    const saved = await h.call('PUT', MINE, { choice: 'none' });
    expect(saved.status, saved.text).to.equal(200);
    expect(saved.json).to.not.have.property('setup');
  });
});

describe('ENGINE-SETUP: the operator readiness route and its CLI', () => {
  let server: Server;
  let base: string;
  let b: ReturnType<typeof countedBroker>;
  const restore = sinon.createSandbox();

  beforeEach(async () => {
    b = countedBroker();
    const container = new Container();
    container
      .bind(AGENT_HARNESS_CODING_ENGINES)
      .toConstantValue(codingEngines(b));
    restore
      .stub(identity, 'getIdentityPort')
      .returns({ oldestOrgId: async () => 'org-oldest' } as never);
    const app = express();
    // The worker-credential guard is the internal router's (C-26 pins it); this mounts the handler behind it.
    app.get(
      ENGINE_READINESS_PATH,
      ValidationMiddleware.validate(engineReadinessSchema),
      engineReadinessHandler(container),
    );
    app.use(ErrorMiddleware.handleError());
    server = app.listen(0);
    await new Promise((resolve) => server.once('listening', resolve));
    base = `http://127.0.0.1:${String((server.address() as AddressInfo).port)}`;
  });
  afterEach(() => {
    restore.restore();
    server.close();
  });

  const ask = async (
    query = '',
  ): Promise<{ status: number; body: EngineReadinessAnswer }> => {
    const response = await fetch(`${base}${ENGINE_READINESS_PATH}${query}`);
    return {
      status: response.status,
      body: (await response.json()) as EngineReadinessAnswer,
    };
  };

  it("ESR-1: answers the install's oldest org, or the one named, with an admin's server commands", async () => {
    b.setEngineRuns(false);
    const oldest = await ask();
    expect(oldest.status).to.equal(200);
    expect(oldest.body.orgId).to.equal('org-oldest');
    expect(
      oldest.body.setup.checks.find((c) => c.id === 'engine_runs')?.fix?.kind,
    ).to.equal('server_command');
    expect(
      oldest.body.engines?.every((e) => e.reason?.code === 'ENGINE_RUNS_OFF'),
    ).to.equal(true);
    expect((await ask('?orgId=org-2')).body.orgId).to.equal('org-2');
    expect((await ask('?orgId=../x')).status).to.equal(400);
  });

  it('ESR-2: fresh=1 asks the broker again', async () => {
    await ask();
    await ask();
    expect(b.asked()).to.equal(1);
    await ask('?fresh=1');
    expect(b.asked()).to.equal(2);
  });

  const cli = async (
    args: string[],
    fetchImpl: typeof fetch,
    credential: () => Promise<string | null> = async () => 'phw_test',
  ) => {
    const out: string[] = [];
    const err: string[] = [];
    const code = await run(args, {
      credential,
      fetchImpl,
      env: { AGENT_HARNESS_INTERNAL_PORT: '3002' },
      out: (line) => out.push(line),
      err: (line) => err.push(line),
    });
    return { code, out: out.join('\n'), err: err.join('\n') };
  };
  /** The CLI's request, sent to this test's route instead of the internal listener; the credential is checked. */
  const toRoute: typeof fetch = async (input, init) => {
    const url = new URL(input instanceof Request ? input.url : input);
    expect(url.host).to.equal('127.0.0.1:3002');
    expect((init?.headers as Record<string, string>).Authorization).to.equal(
      'Bearer phw_test',
    );
    return fetch(`${base}${ENGINE_READINESS_PATH}${url.search}`);
  };

  it('ESR-3: the CLI exits 0 when ready and 1 when not, printing every check and never the credential', async () => {
    const ready = await cli([], toRoute);
    expect(ready.code, ready.err).to.equal(EXIT.ready);
    expect(ready.out).to.contain('Coding engines are ready');
    b.setEngineRuns(false);
    const notReady = await cli([], toRoute);
    expect(notReady.code).to.equal(EXIT.notReady);
    expect(notReady.out).to.contain(`fix: run ${ENABLE_ENGINES_COMMAND}`);
    expect(notReady.out).to.contain('ENGINE_RUNS_OFF');
    expect(`${notReady.out}${notReady.err}`).to.not.contain('phw_test');
    const json = await cli(['--json', '--org', 'org-9'], toRoute);
    expect(JSON.parse(json.out).orgId).to.equal('org-9');
    expect(json.code).to.equal(EXIT.notReady);
  });

  it('ESR-4: a usage mistake exits 2; no credential, an app that does not answer or refuses exits 3', async () => {
    expect((await cli(['--org'], toRoute)).code).to.equal(EXIT.usage);
    expect((await cli(['--bogus'], toRoute)).code).to.equal(EXIT.usage);
    expect(
      (await cli(['--org', '--json'], toRoute)).code,
      'a flag is not an org id',
    ).to.equal(EXIT.usage);
    expect((await cli(['--org', '-x'], toRoute)).code).to.equal(EXIT.usage);
    expect((await cli([], toRoute, async () => null)).code).to.equal(
      EXIT.unreachable,
    );
    expect(
      (await cli([], toRoute, async () => Promise.reject(new Error('kv down'))))
        .code,
    ).to.equal(EXIT.unreachable);
    const refused = await cli([], (async () => {
      throw new TypeError('fetch failed');
    }) as typeof fetch);
    expect(refused.code).to.equal(EXIT.unreachable);
    const unauthorized = await cli(
      [],
      (async () =>
        new Response(
          JSON.stringify({
            error: {
              code: 'UNAUTHORIZED',
              message: 'Agent harness worker credential refused',
            },
          }),
          {
            status: 401,
          },
        )) as typeof fetch,
    );
    expect(unauthorized.code).to.equal(EXIT.unreachable);
    expect(unauthorized.err).to.contain('HTTP 401');
  });

  it('ESR-6: a configuration store that does not answer exits 3 within the bound, not after its hour of retries', async () => {
    const out: string[] = [];
    const err: string[] = [];
    const code = await run([], {
      credential: () => new Promise<string | null>(() => undefined),
      fetchImpl: toRoute,
      env: {},
      out: (line) => out.push(line),
      err: (line) => err.push(line),
      credentialTimeoutMs: 50,
    });
    expect(code).to.equal(EXIT.unreachable);
    expect(err.join('\n')).to.contain('configuration store');
  });

  it('ESR-7: a real org id is still taken after --org', () => {
    expect(
      parseArgs(['--org', '665f1c2ab4e8a9d3c1f0e7a2', '--json']),
    ).to.deep.equal({
      orgId: '665f1c2ab4e8a9d3c1f0e7a2',
      json: true,
      fresh: true,
    });
    expect(parseArgs(['--org', 'org_1-a'])?.orgId).to.equal('org_1-a');
  });

  it('ESR-8: run as a command, its log goes to stderr: stdout is only the answer', function () {
    // It waits 20 s for the store, after loading its modules from source, which takes most of a minute on a busy machine.
    this.timeout(190_000);
    const app = join(__dirname, '..', '..', '..');
    // No store answers here: the command logs that, prints no answer and exits 3.
    const run = spawnSync(
      process.execPath,
      ['-r', 'ts-node/register', 'src/scripts/engine-readiness.ts', '--json'],
      {
        cwd: app,
        encoding: 'utf8',
        timeout: 180_000,
        env: {
          PATH: process.env.PATH,
          TS_NODE_TRANSPILE_ONLY: 'true',
          TS_NODE_PROJECT: join(app, 'tsconfig.json'),
          SECRET_KEY: 'c4f1a97be2d8356071fe',
          REDIS_HOST: '127.0.0.1',
          REDIS_PORT: '1',
        },
      },
    );
    expect(run.status, run.stderr).to.equal(3);
    expect(run.stderr).to.contain('Connecting to key-value store');
    expect(run.stdout).to.equal('');
  });

  it('ESR-5: asks fresh by default, on loopback unless the listener has its own address', () => {
    expect(readinessUrl({}, parseArgs([])!)).to.equal(
      'http://127.0.0.1:3002/api/v1/agent-harness/internal/engine-readiness?fresh=1',
    );
    expect(
      readinessUrl(
        { AGENT_HARNESS_INTERNAL_HOST: '10.0.0.5' },
        parseArgs(['--cached', '--org', 'o1'])!,
      ),
    ).to.equal(
      'http://10.0.0.5:3002/api/v1/agent-harness/internal/engine-readiness?orgId=o1',
    );
  });
});
