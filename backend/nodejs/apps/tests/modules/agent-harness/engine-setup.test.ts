/**
 * ENGINE-SETUP: one readiness answer with every check listed. Each check reads a source the picker already reads
 * and is ok, action_needed (with its fix) or unknown when that source could not be read: an outage is never ok and
 * never "not installed". Ready needs every org-wide check ok and one engine ok on every per-engine check. Only an
 * admin's answer names server commands, and each is a flag the installer takes.
 */
import { expect } from 'chai';
import sinon from 'sinon';
import { InMemoryCodingEnginePreferences } from '../../../src/modules/agent-harness/adapters/in-memory-coding-engine-preferences';
import { HttpEngineAvailability } from '../../../src/modules/agent-harness/adapters/http/http-engine-availability';
import { CodingEngineService } from '../../../src/modules/agent-harness/application/coding-engine-service';
import {
  AI_MODELS_PAGE,
  deriveSetup,
  ENABLE_ENGINES_COMMAND,
  INSTALL_GVISOR_COMMAND,
  LABS_PAGE,
  SETUP_CHECK_ORDER,
  setupLines,
  type CodingEngineSetup,
  type SetupCheck,
  type SetupReadings,
} from '../../../src/modules/agent-harness/application/engine-setup';
import { codingEngineViewSchema } from '../../../src/modules/agent-harness/contracts/generated/ext/pipeshub/api/coding-engine-view';
import {
  engineRef,
  isAcpKind,
  RELEASE_ENGINE_PROFILES,
} from '../../../src/modules/agent-harness/domain/engine-profiles';
import { HarnessModelAccessRefusedError } from '../../../src/modules/agent-harness/domain/errors';
import type { EngineAvailability } from '../../../src/modules/agent-harness/ports/engine-availability';
import { testControlPlane } from '../control-plane/support/in-memory';
import { FakeEngineCeilings } from './support/org-policy-fakes';

const NATIVE = [
  ...new Set(RELEASE_ENGINE_PROFILES.map((p) => p.engine.kind)),
].filter((kind) => !isAcpKind(kind));
const refOf = (kind: string): string => {
  const profile = RELEASE_ENGINE_PROFILES.find((p) => p.engine.kind === kind);
  if (profile === undefined) throw new Error(`no release profile for ${kind}`);
  return engineRef(profile.engine);
};
const DOWN = () =>
  Promise.reject(new Error('getaddrinfo ENOTFOUND sandbox-broker'));

interface BrokerState {
  down?: boolean;
  sandboxMissing?: boolean;
  missing?: string[];
  untrusted?: string[];
  modes?: string[] | null;
  silent?: boolean;
}

const broker = (state: BrokerState): EngineAvailability => ({
  unavailable: () =>
    state.down === true
      ? DOWN()
      : Promise.resolve(
          state.silent === true
            ? null
            : new Set((state.missing ?? []).map(refOf)),
        ),
  untrusted: () =>
    state.down === true
      ? DOWN()
      : Promise.resolve(new Set((state.untrusted ?? []).map(refOf))),
  modes: () =>
    state.down === true
      ? DOWN()
      : Promise.resolve(
          state.silent === true || state.modes === null
            ? null
            : new Set(state.modes ?? ['docker', 'gvisor']),
        ),
  sandboxMissing: () =>
    state.down === true
      ? DOWN()
      : Promise.resolve(state.sandboxMissing === true),
});

const workers = (live: string[] | 'down') => ({
  live: async (feature: string) => {
    if (live === 'down') throw new Error('sightings unreadable');
    return live.includes(feature);
  },
});
const ENGINES_LIVE = ['chat', 'executor_engine'];

interface Sources {
  ceilings?: FakeEngineCeilings;
  broker?: BrokerState;
  workers?: string[] | 'down';
  labs?: boolean | null | 'throws';
  refusals?: Record<string, string> | 'throws';
}

const service = (sources: Sources = {}): CodingEngineService =>
  new CodingEngineService({
    ceilings: sources.ceilings ?? new FakeEngineCeilings(),
    access: {
      engineRefusals: async (_orgId, kinds) => {
        if (sources.refusals === 'throws') throw new Error('models unreadable');
        const refused = sources.refusals ?? {};
        return new Map(
          kinds.map((kind) => [
            kind,
            refused[kind] !== undefined
              ? new HarnessModelAccessRefusedError(
                  refused[kind] as never,
                  'refused',
                )
              : null,
          ]),
        );
      },
      signInsCarried: async () => true,
    },
    preferences: new InMemoryCodingEnginePreferences(),
    transaction: testControlPlane(),
    availability: broker(sources.broker ?? {}),
    engineWorkers: workers(sources.workers ?? ENGINES_LIVE),
    labs: async () => {
      if (sources.labs === 'throws') throw new Error('settings unreadable');
      return sources.labs === undefined ? true : sources.labs;
    },
  });

const ACP = [
  ...new Set(RELEASE_ENGINE_PROFILES.map((p) => p.engine.kind)),
].filter(isAcpKind);
/** An org whose ceiling names only the ACP engines (opted in, so they are allowed). */
const acpOnly = async (): Promise<FakeEngineCeilings> => {
  const ceilings = new FakeEngineCeilings();
  await ceilings.write('org-1', { engines: ACP }, 'p_admin');
  return ceilings;
};
const ADMIN = { admin: true };
const MEMBER = { admin: false };
const check = (setup: CodingEngineSetup, id: SetupCheck['id']): SetupCheck => {
  const found = setup.checks.find((c) => c.id === id);
  if (found === undefined) throw new Error(`no ${id} check`);
  return found;
};
/** Every setup is the contract's, inside a view. */
const valid = (setup: CodingEngineSetup): CodingEngineSetup => {
  const parsed = codingEngineViewSchema.safeParse({
    engines: [],
    orgDefault: null,
    choice: 'none',
    setup,
  });
  expect(
    parsed.success,
    JSON.stringify(parsed.success ? null : parsed.error.issues.slice(0, 3)),
  ).to.equal(true);
  return setup;
};
const setupOf = async (sources: Sources, viewer = ADMIN) =>
  valid(await service(sources).setup('org-1', viewer));

describe('ENGINE-SETUP: every check coding engines need, in one answer', () => {
  it('ES-1: with every source answering well, every check is ok and setup is ready on every native engine', async () => {
    const setup = await setupOf({});
    expect(setup.checks.map((c) => c.id)).to.deep.equal([...SETUP_CHECK_ORDER]);
    expect(
      setup.checks.every((c) => c.state === 'ok'),
      JSON.stringify(setup),
    ).to.equal(true);
    expect(setup.checks.some((c) => c.fix !== undefined)).to.equal(false);
    expect(setup.ready).to.equal(true);
    expect(setup.readyEngines).to.deep.equal(NATIVE);
  });

  describe('each check', () => {
    it('ES-2 engine_sandbox: missing is action_needed with the guide; a broker that cannot be asked, or says nothing, is unknown', async () => {
      const missing = check(
        await setupOf({ broker: { sandboxMissing: true } }),
        'engine_sandbox',
      );
      expect(missing.state).to.equal('action_needed');
      expect(missing.fix?.kind).to.equal('doc_link');
      expect(
        check(await setupOf({ broker: { down: true } }), 'engine_sandbox')
          .state,
      ).to.equal('unknown');
      expect(
        check(await setupOf({ broker: { silent: true } }), 'engine_sandbox')
          .state,
      ).to.equal('unknown');
    });

    it('ES-3 engine_runs: live workers that run none are action_needed; no worker seen or unreadable sightings are unknown', async () => {
      const off = check(await setupOf({ workers: ['chat'] }), 'engine_runs');
      expect(off).to.deep.equal({
        id: 'engine_runs',
        state: 'action_needed',
        fix: { kind: 'server_command', value: ENABLE_ENGINES_COMMAND },
      });
      expect(
        check(await setupOf({ workers: [] }), 'engine_runs').state,
      ).to.equal('unknown');
      expect(
        check(await setupOf({ workers: 'down' }), 'engine_runs').state,
      ).to.equal('unknown');
    });

    it('ES-4 isolation: no runtime at the floor is action_needed (install gVisor); modes unsaid or unreadable are unknown', async () => {
      const runc = check(
        await setupOf({ broker: { modes: ['docker'] } }),
        'isolation',
      );
      expect(runc.state).to.equal('action_needed');
      expect(runc.fix).to.deep.equal({
        kind: 'server_command',
        value: INSTALL_GVISOR_COMMAND,
      });
      expect(runc.engines?.every((e) => e.state === 'action_needed')).to.equal(
        true,
      );
      expect(
        check(await setupOf({ broker: { modes: null } }), 'isolation').state,
      ).to.equal('unknown');
      expect(
        check(await setupOf({ broker: { down: true } }), 'isolation').state,
      ).to.equal('unknown');
    });

    it('ES-5 images: a missing image or an untrusted profile is action_needed on that engine only; an unreadable broker is unknown, never not installed', async () => {
      const [first, second] = NATIVE;
      const images = check(
        await setupOf({ broker: { missing: [first!], untrusted: [second!] } }),
        'images',
      );
      expect(images.state).to.equal('action_needed');
      expect(images.fix).to.deep.equal({
        kind: 'server_command',
        value: ENABLE_ENGINES_COMMAND,
      });
      const state = new Map(images.engines?.map((e) => [e.kind, e.state]));
      expect(state.get(first!)).to.equal('action_needed');
      expect(state.get(second!)).to.equal('action_needed');
      expect(
        NATIVE.slice(2).every((kind) => state.get(kind) === 'ok'),
      ).to.equal(true);
      const down = check(await setupOf({ broker: { down: true } }), 'images');
      expect(down.state).to.equal('unknown');
      expect(down.fix).to.equal(undefined);
      expect(down.engines?.every((e) => e.state === 'unknown')).to.equal(true);
    });

    it('ES-6 models: a vendor rule refusing an engine is action_needed with the AI models page; unreadable models are unknown', async () => {
      const [first] = NATIVE;
      const models = check(
        await setupOf({ refusals: { [first!]: 'offering_not_permitted' } }),
        'models',
      );
      expect(models.state).to.equal('action_needed');
      expect(models.fix).to.deep.equal({
        kind: 'app_link',
        value: AI_MODELS_PAGE,
      });
      expect(models.engines?.find((e) => e.kind === first)?.state).to.equal(
        'action_needed',
      );
      expect(
        check(await setupOf({ refusals: 'throws' }), 'models').state,
      ).to.equal('unknown');
    });

    it('ES-7 labs: off is action_needed with the Labs page; a setting that cannot be read is unknown, never off', async () => {
      expect(check(await setupOf({ labs: false }), 'labs')).to.deep.equal({
        id: 'labs',
        state: 'action_needed',
        fix: { kind: 'app_link', value: LABS_PAGE },
      });
      expect(check(await setupOf({ labs: null }), 'labs').state).to.equal(
        'unknown',
      );
      expect(check(await setupOf({ labs: 'throws' }), 'labs').state).to.equal(
        'unknown',
      );
    });
  });

  describe('ready', () => {
    it('ES-8: one engine ok on every per-engine check is enough; the others are listed as they are', async () => {
      const [first, ...rest] = NATIVE;
      const setup = await setupOf({ broker: { missing: rest } });
      expect(setup.ready).to.equal(true);
      expect(setup.readyEngines).to.deep.equal([first]);
      expect(check(setup, 'images').state).to.equal('action_needed');
    });

    it('ES-9: no single engine ok on all of them is not ready, though each check has an ok engine', async () => {
      const [first, second] = NATIVE;
      const others = NATIVE.slice(2);
      const setup = await setupOf({
        broker: { missing: [first!, ...others] },
        refusals: Object.fromEntries(
          [second!, ...others].map((k) => [k, 'route_not_configured']),
        ),
      });
      expect(setup.ready).to.equal(false);
      expect(setup.readyEngines).to.deep.equal([]);
    });

    it('ES-10: any org-wide check not ok, unknown included, is not ready', async () => {
      for (const sources of [
        { labs: false },
        { labs: null },
        { workers: [] },
        { workers: ['chat'] },
        { broker: { sandboxMissing: true } },
        { broker: { down: true } },
      ] satisfies Sources[]) {
        const setup = await setupOf(sources);
        expect(setup.ready, JSON.stringify(sources)).to.equal(false);
      }
    });

    it('ES-11: an org whose ceiling allows no engine is not ready, and the CLI says why', () => {
      const setup = deriveSetup(
        { sandboxMissing: false, engineRuns: 'live', labs: true, engines: [] },
        ADMIN,
      );
      expect(setup.ready).to.equal(false);
      expect(setupLines(setup).join('\n')).to.contain(
        'allows no coding engine',
      );
    });
  });

  describe('who sees which fix', () => {
    const allNeeded: SetupReadings = {
      sandboxMissing: true,
      engineRuns: 'absent',
      labs: false,
      engines: [
        {
          kind: 'codex',
          isolation: 'action_needed',
          images: 'action_needed',
          models: 'action_needed',
        },
      ],
    };

    it('ES-12: an admin gets the installer commands; anyone else gets the guides and the app pages only', () => {
      const admin = valid(deriveSetup(allNeeded, ADMIN));
      const member = valid(deriveSetup(allNeeded, MEMBER));
      expect(
        admin.checks
          .filter((c) => c.fix?.kind === 'server_command')
          .map((c) => c.id),
      ).to.deep.equal(['engine_runs', 'isolation', 'images']);
      expect(
        member.checks.some((c) => c.fix?.kind === 'server_command'),
      ).to.equal(false);
      expect(member.checks.map((c) => c.fix?.kind)).to.deep.equal([
        'doc_link',
        'doc_link',
        'doc_link',
        'doc_link',
        'app_link',
        'app_link',
      ]);
      expect(member.checks.map((c) => c.state)).to.deep.equal(
        admin.checks.map((c) => c.state),
      );
    });

    it('ES-13: every server command is a flag the installer takes (as tests/cohesion/test_install_flags_exist.py scans)', () => {
      expect(ENABLE_ENGINES_COMMAND).to.equal('./install.sh --enable-engines');
      expect(INSTALL_GVISOR_COMMAND).to.equal('./install.sh --install-gvisor');
    });
  });

  describe('a re-check that skips the cache', () => {
    const health = (modes: string[]) =>
      new Response(
        JSON.stringify({ ok: true, modes, detail: { enginesUnavailable: '' } }),
        { status: 200 },
      );

    it('ES-14: a view answers from the broker answer of the last 30 s; fresh asks it again, once for the whole view', async () => {
      const fetchImpl = sinon.stub().callsFake(async () => health(['docker']));
      const availability = new HttpEngineAvailability(
        async () => 'http://sandbox-broker:8095',
        async () => 'worker-credential',
        fetchImpl as unknown as typeof fetch,
      );
      const engines = new CodingEngineService({
        ceilings: new FakeEngineCeilings(),
        access: {
          engineRefusals: async (_o, kinds) =>
            new Map(kinds.map((k) => [k, null])),
          signInsCarried: async () => true,
        },
        preferences: new InMemoryCodingEnginePreferences(),
        transaction: testControlPlane(),
        availability,
        engineWorkers: workers(ENGINES_LIVE),
        labs: async () => true,
      });
      const first = await engines.view('org-1', 'u1', { setup: ADMIN });
      expect(
        fetchImpl.callCount,
        'one broker call however many fields the view reads',
      ).to.equal(1);
      expect(first.setup?.ready).to.equal(false);
      fetchImpl.callsFake(async () => health(['docker', 'gvisor']));
      const cached = await engines.view('org-1', 'u1', { setup: ADMIN });
      expect(fetchImpl.callCount).to.equal(1);
      expect(cached.setup?.ready).to.equal(false);
      const fresh = await engines.view('org-1', 'u1', {
        setup: ADMIN,
        fresh: true,
      });
      expect(fetchImpl.callCount).to.equal(2);
      expect(fresh.setup?.ready).to.equal(true);
      expect(fresh.engines.every((e) => e.available)).to.equal(true);
    });

    it('ES-15: a view without setup asked for carries none, as the PUT routes answer', async () => {
      const view = await service().view('org-1', 'u1');
      expect(view).to.not.have.property('setup');
    });
  });

  describe('every engine the ceiling allows is checked, installed or not', () => {
    it('ES-17: an ACP-only ceiling with the broker down lists its engines as unknown, not as none allowed', async () => {
      expect(ACP.length).to.be.greaterThan(0);
      const setup = await setupOf({
        ceilings: await acpOnly(),
        broker: { down: true },
      });
      const images = check(setup, 'images');
      expect(images.engines?.map((e) => e.kind)).to.deep.equal(ACP);
      expect(images.engines?.every((e) => e.state === 'unknown')).to.equal(
        true,
      );
      expect(images.state).to.equal('unknown');
      expect(setup.ready).to.equal(false);
      expect(setupLines(setup).join('\n')).to.not.contain(
        'allows no coding engine',
      );
    });

    it('ES-18: an ACP engine the picker leaves out as not installed is images action_needed here', async () => {
      const setup = await setupOf({
        ceilings: await acpOnly(),
        broker: { missing: ACP },
      });
      const images = check(setup, 'images');
      expect(images.engines?.map((e) => [e.kind, e.state])).to.deep.equal(
        ACP.map((k) => [k, 'action_needed']),
      );
      expect(setup.ready).to.equal(false);
      expect(setupLines(setup).join('\n')).to.not.contain(
        'allows no coding engine',
      );
    });
  });

  describe('the broker client behind fresh', () => {
    const health = (modes: string[]) =>
      new Response(
        JSON.stringify({ ok: true, modes, detail: { enginesUnavailable: '' } }),
        { status: 200 },
      );
    const client = (fetchImpl: sinon.SinonStub) =>
      new HttpEngineAvailability(
        async () => 'http://sandbox-broker:8095',
        async () => 'worker-credential',
        fetchImpl as unknown as typeof fetch,
      );

    it('ES-19: an answer in flight when forget() runs is not remembered; the next read asks again', async () => {
      let answer: (value: Response) => void = () => undefined;
      let markStarted: () => void = () => undefined;
      // ask() awaits the endpoint and credential before it fetches: forget() must land once the fetch is under way.
      const started = new Promise<void>((resolve) => (markStarted = resolve));
      const fetchImpl = sinon.stub();
      fetchImpl.onFirstCall().callsFake(() => {
        const pending = new Promise<Response>((resolve) => (answer = resolve));
        markStarted();
        return pending;
      });
      fetchImpl.callsFake(async () => health(['docker', 'gvisor']));
      const availability = client(fetchImpl);
      const before = availability.modes();
      await started;
      availability.forget();
      answer(health(['docker']));
      expect([...((await before) ?? [])]).to.deep.equal(['docker']);
      expect([...((await availability.modes()) ?? [])].sort()).to.deep.equal([
        'docker',
        'gvisor',
      ]);
      expect(fetchImpl.callCount).to.equal(2);
    });

    it('ES-20: a failed question is not remembered; the next read asks again', async () => {
      const fetchImpl = sinon.stub();
      fetchImpl.onFirstCall().rejects(new TypeError('fetch failed'));
      fetchImpl.callsFake(async () => health(['gvisor']));
      const availability = client(fetchImpl);
      let failed = false;
      await availability.modes().catch(() => {
        failed = true;
      });
      expect(failed).to.equal(true);
      expect([...((await availability.modes()) ?? [])]).to.deep.equal([
        'gvisor',
      ]);
      expect(fetchImpl.callCount).to.equal(2);
      await availability.modes();
      expect(fetchImpl.callCount, 'the good answer is remembered').to.equal(2);
    });
  });

  describe('the CLI text', () => {
    it('ES-16: one line per check, the engines not ok under it, and its fix', () => {
      const lines = setupLines(
        deriveSetup(
          {
            sandboxMissing: false,
            engineRuns: 'live',
            labs: true,
            engines: [
              {
                kind: 'opencode',
                isolation: 'action_needed',
                images: 'ok',
                models: 'ok',
              },
              {
                kind: 'codex',
                isolation: 'action_needed',
                images: 'unknown',
                models: 'ok',
              },
            ],
          },
          ADMIN,
        ),
      );
      expect(lines[0]).to.equal('Coding engines are not ready');
      expect(lines.join('\n')).to.contain(`fix: run ${INSTALL_GVISOR_COMMAND}`);
      expect(lines.join('\n')).to.contain('codex: unknown (could not be read)');
      expect(lines.some((line) => line.includes('opencode: ok'))).to.equal(
        false,
      );
    });
  });
});
