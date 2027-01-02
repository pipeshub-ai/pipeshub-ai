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
  ADMIN_GUIDE_URL,
  ACP_PROFILES_GUIDE_URL,
  AI_MODELS_PAGE,
  deriveSetup,
  RECONFIGURE_COMMAND,
  sandboxModeGap,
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
import { GVISOR_MIN_RELEASE } from '../../../src/modules/agent-harness/domain/engine-isolation';
import type { HarnessLogger } from '../../../src/modules/agent-harness/application/harness-log';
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
  /** The app's SANDBOX_MODE; undefined: the variable is not set. */
  sandboxMode?: string;
  availability?: EngineAvailability;
  logger?: HarnessLogger;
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
    availability: sources.availability ?? broker(sources.broker ?? {}),
    engineWorkers: workers(sources.workers ?? ENGINES_LIVE),
    ...(sources.sandboxMode !== undefined
      ? { sandboxMode: sources.sandboxMode }
      : {}),
    ...(sources.logger !== undefined ? { logger: sources.logger } : {}),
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

    it('ES-35 images: engines failing only on an untrusted profile get the ACP guide, not --enable-engines, which trusts none', async () => {
      const ceilings = await acpOnly();
      const untrusted = check(
        await setupOf({ ceilings, broker: { untrusted: ACP } }),
        'images',
      );
      expect(untrusted.state).to.equal('action_needed');
      expect(untrusted.fix).to.deep.equal({
        kind: 'doc_link',
        value: ACP_PROFILES_GUIDE_URL,
      });
      // Missing their images too, they still need trust first: the guide says how to build them after.
      const both = check(
        await setupOf({ ceilings, broker: { untrusted: ACP, missing: ACP } }),
        'images',
      );
      expect(both.fix?.value).to.equal(ACP_PROFILES_GUIDE_URL);
      // One engine whose image alone is missing keeps the installer's command, which builds it.
      const [native] = NATIVE;
      const nativeAndAcp = new FakeEngineCeilings();
      await nativeAndAcp.write(
        'org-1',
        { engines: [...NATIVE, ...ACP] },
        'p_admin',
      );
      const mixed = check(
        await setupOf({
          ceilings: nativeAndAcp,
          broker: { missing: [native!], untrusted: ACP },
        }),
        'images',
      );
      const failing = (mixed.engines ?? [])
        .filter((engine) => engine.state === 'action_needed')
        .map((engine) => engine.kind);
      expect(failing).to.have.members([native!, ...ACP]);
      expect(mixed.fix).to.deep.equal({
        kind: 'server_command',
        value: ENABLE_ENGINES_COMMAND,
      });
      const member = check(
        await setupOf({ ceilings, broker: { untrusted: ACP } }, MEMBER),
        'images',
      );
      expect(member.fix?.value).to.equal(ACP_PROFILES_GUIDE_URL);
    });

    it('ES-36 images: each failing engine says why, a missing image or an untrusted profile, so no client reads it from the picker', async () => {
      const [native] = NATIVE;
      const [goose, gemini] = ACP;
      const nativeAndAcp = new FakeEngineCeilings();
      await nativeAndAcp.write(
        'org-1',
        { engines: [...NATIVE, ...ACP] },
        'p_admin',
      );
      const setup = await setupOf({
        ceilings: nativeAndAcp,
        broker: {
          missing: [native!, goose!, gemini!],
          untrusted: [gemini!],
        },
      });
      const causes = Object.fromEntries(
        (check(setup, 'images').engines ?? []).map((e) => [
          e.kind,
          e.reasonCode ?? null,
        ]),
      );
      expect(causes[native!]).to.equal('engine_image_missing');
      // The picker leaves out an ACP engine with no image; the check still names it, with its cause.
      expect(causes[goose!]).to.equal('engine_image_missing');
      expect(causes[gemini!], 'trust first').to.equal(
        'engine_profile_untrusted',
      );
      const ok = NATIVE.filter((kind) => kind !== native);
      for (const kind of ok) expect(causes[kind]).to.equal(null);
      for (const id of ['isolation', 'models'] as const) {
        expect(
          (check(setup, id).engines ?? []).some(
            (e) => e.reasonCode !== undefined,
          ),
          id,
        ).to.equal(false);
      }
      // Waiting on the engine sandbox, the images entries say nothing of images.
      const waiting = check(
        await setupOf({ sandboxMode: '', broker: { missing: [native!] } }),
        'images',
      );
      expect(waiting.reasonCode).to.equal('needs_engine_sandbox');
      expect(
        (waiting.engines ?? []).some((e) => e.reasonCode !== undefined),
      ).to.equal(false);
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
        JSON.stringify({
          ok: true,
          modes,
          detail: { enginesUnavailable: '', gvisorRelease: GVISOR_MIN_RELEASE },
        }),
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
        JSON.stringify({
          ok: true,
          modes,
          detail: { enginesUnavailable: '', gvisorRelease: GVISOR_MIN_RELEASE },
        }),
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

  describe('a server that has no engine sandbox by its own setting', () => {
    /** A broker that records every question, so a test can show it was never asked. */
    const counting = () => {
      let calls = 0;
      const ask =
        <T>(value: T) =>
        () => {
          calls += 1;
          return Promise.resolve(value);
        };
      const availability: EngineAvailability = {
        unavailable: ask(new Set<string>()),
        untrusted: ask(new Set<string>()),
        modes: ask(new Set(['docker', 'gvisor'])),
        sandboxMissing: ask(false),
      };
      return { availability, calls: () => calls };
    };

    it('ES-21: SANDBOX_MODE blank is code_execution_off without asking the broker; the others wait on it with no fix of their own', async () => {
      const { availability, calls } = counting();
      const admin = await setupOf({ sandboxMode: '', availability });
      const member = await setupOf({ sandboxMode: ' ', availability }, MEMBER);
      expect(calls(), 'the broker is never asked').to.equal(0);
      expect(check(admin, 'engine_sandbox')).to.deep.equal({
        id: 'engine_sandbox',
        state: 'action_needed',
        reasonCode: 'code_execution_off',
        fix: { kind: 'server_command', value: RECONFIGURE_COMMAND },
      });
      expect(check(member, 'engine_sandbox').fix).to.deep.equal({
        kind: 'doc_link',
        value: `${ADMIN_GUIDE_URL}#turning-the-harness-on`,
      });
      for (const id of ['engine_runs', 'isolation', 'images'] as const) {
        const blocked = check(admin, id);
        expect(blocked.state, id).to.equal('action_needed');
        expect(blocked.reasonCode, id).to.equal('needs_engine_sandbox');
        expect(blocked.fix, id).to.equal(undefined);
      }
      expect(
        check(admin, 'images').engines?.every(
          (e) => e.state === 'action_needed',
        ),
      ).to.equal(true);
      expect(check(admin, 'models').state).to.equal('ok');
      expect(check(admin, 'labs').state).to.equal('ok');
      expect(admin.ready).to.equal(false);
      expect(
        admin.checks.filter((c) => c.fix !== undefined).map((c) => c.id),
        'one fix on the page, not a dead one',
      ).to.deep.equal(['engine_sandbox']);
    });

    it('ES-22: SANDBOX_MODE e2b or local runs code without the broker: no_sandbox_broker with the guide, not "code execution is off"', async () => {
      for (const mode of ['e2b', 'local', 'LOCAL']) {
        const { availability, calls } = counting();
        const setup = await setupOf({ sandboxMode: mode, availability });
        expect(calls(), mode).to.equal(0);
        expect(check(setup, 'engine_sandbox'), mode).to.deep.equal({
          id: 'engine_sandbox',
          state: 'action_needed',
          reasonCode: 'no_sandbox_broker',
          fix: {
            kind: 'doc_link',
            value: `${ADMIN_GUIDE_URL}#turning-the-harness-on`,
          },
        });
        expect(check(setup, 'isolation').reasonCode, mode).to.equal(
          'needs_engine_sandbox',
        );
      }
    });

    it('ES-23: SANDBOX_MODE broker or docker (a docker install may run the broker) asks the broker; so does an unset variable', async () => {
      expect(sandboxModeGap(undefined)).to.equal(null);
      expect(sandboxModeGap('broker')).to.equal(null);
      expect(sandboxModeGap(' Docker ')).to.equal(null);
      expect(sandboxModeGap('')).to.equal('code_execution_off');
      expect(sandboxModeGap('e2b')).to.equal('no_sandbox_broker');
      expect(sandboxModeGap('Broker '), 'case and spaces').to.equal(null);
      expect(sandboxModeGap('LOCAL')).to.equal('no_sandbox_broker');
      expect(sandboxModeGap('boxd')).to.equal('no_sandbox_broker');
      expect(
        sandboxModeGap('docekr'),
        'a value no service knows: code execution refuses to start',
      ).to.equal('code_execution_off');
      expect(
        check(await setupOf({ sandboxMode: 'docekr' }), 'engine_sandbox')
          .reasonCode,
      ).to.equal('code_execution_off');
      for (const sandboxMode of ['broker', 'docker', 'Broker ', undefined]) {
        const { availability, calls } = counting();
        const setup = await setupOf({ sandboxMode, availability });
        expect(calls(), String(sandboxMode)).to.be.greaterThan(0);
        expect(setup.ready, String(sandboxMode)).to.equal(true);
        expect(
          setup.checks.some((c) => c.reasonCode !== undefined),
          String(sandboxMode),
        ).to.equal(false);
      }
    });

    /** The broker client with no broker address on this server. */
    const unaddressed = (
      endpoint: () => Promise<string | null> = async () => null,
    ) =>
      new HttpEngineAvailability(
        endpoint,
        async () => 'worker-credential',
        sinon.stub().rejects(new Error('nothing to ask')),
      );

    it('ES-33: no broker address on this server is no_sandbox_broker with the guide, not a check to run again', async () => {
      for (const sandboxMode of ['docker', undefined]) {
        const setup = await setupOf({
          sandboxMode,
          availability: unaddressed(),
          workers: ['chat'],
        });
        expect(check(setup, 'engine_sandbox')).to.deep.equal({
          id: 'engine_sandbox',
          state: 'action_needed',
          reasonCode: 'no_sandbox_broker',
          fix: {
            kind: 'doc_link',
            value: `${ADMIN_GUIDE_URL}#turning-the-harness-on`,
          },
        });
        for (const id of ['engine_runs', 'isolation', 'images'] as const) {
          expect(check(setup, id).reasonCode, id).to.equal(
            'needs_engine_sandbox',
          );
        }
        expect(setup.ready).to.equal(false);
      }
    });

    it('ES-34: an address that cannot be read, or a worker that runs engines all the same, stays unknown', async () => {
      const unread = await setupOf({
        availability: unaddressed(() =>
          Promise.reject(new Error('store unreadable')),
        ),
        workers: ['chat'],
      });
      const running = await setupOf({ availability: unaddressed() });
      for (const setup of [unread, running]) {
        expect(check(setup, 'engine_sandbox')).to.deep.equal({
          id: 'engine_sandbox',
          state: 'unknown',
        });
      }
    });

    it('ES-29: the whole view (picker, gVisor notices and setup) asks the broker nothing when SANDBOX_MODE leaves no sandbox', async () => {
      for (const sandboxMode of ['', 'e2b']) {
        const { availability, calls } = counting();
        const view = await service({ sandboxMode, availability }).view(
          'org-1',
          'u1',
          { setup: ADMIN, fresh: true },
        );
        expect(calls(), JSON.stringify(sandboxMode)).to.equal(0);
        expect(view.setup?.ready).to.equal(false);
      }
      const { availability, calls } = counting();
      await service({ sandboxMode: 'docker', availability }).view(
        'org-1',
        'u1',
        {
          setup: ADMIN,
        },
      );
      expect(calls(), 'docker still asks').to.be.greaterThan(0);
    });

    it('ES-30: with no engine sandbox no engine runs, so no weaker-isolation warning, whatever the dev override says', async () => {
      const options = (sandboxMode: string) =>
        new CodingEngineService({
          ceilings: new FakeEngineCeilings(),
          access: {
            engineRefusals: async (_o, kinds) =>
              new Map(kinds.map((k) => [k, null])),
            signInsCarried: async () => true,
          },
          preferences: new InMemoryCodingEnginePreferences(),
          transaction: testControlPlane(),
          availability: broker({ modes: ['docker'] }),
          engineWorkers: workers(ENGINES_LIVE),
          labs: async () => true,
          withoutGvisor: true,
          sandboxMode,
        });
      expect((await options('').view('org-1', 'u1')).withoutGvisor).to.equal(
        undefined,
      );
      expect(
        (await options('docker').view('org-1', 'u1')).withoutGvisor,
        'a docker install on runc still warns',
      ).to.equal(true);
    });

    it('ES-31: with no engine sandbox the picker greys every engine ENGINE_SANDBOX_MISSING and a save is refused with it, as admission refuses', async () => {
      const { availability, calls } = counting();
      // No worker has reported yet: without the gap check nothing would grey the engines.
      const engines = service({ sandboxMode: '', availability, workers: [] });
      const listed = await engines.engines('org-1');
      expect(listed.length).to.be.greaterThan(0);
      expect(
        listed.every(
          (e) => !e.available && e.reason?.code === 'ENGINE_SANDBOX_MISSING',
        ),
        JSON.stringify(listed),
      ).to.equal(true);
      let refused: unknown;
      await engines
        .assertUsable('org-1', NATIVE[0]!)
        .catch((error: unknown) => (refused = error));
      expect((refused as { code?: string } | undefined)?.code).to.equal(
        'ENGINE_SANDBOX_MISSING',
      );
      expect(calls(), 'still no broker question').to.equal(0);
    });

    it("ES-24: the CLI prints the installer's own sentence for each", () => {
      const lines = (sandboxGap: 'code_execution_off' | 'no_sandbox_broker') =>
        setupLines(
          deriveSetup(
            {
              sandboxMissing: null,
              sandboxGap,
              engineRuns: 'unknown',
              labs: true,
              engines: [
                {
                  kind: 'codex',
                  isolation: 'unknown',
                  images: 'unknown',
                  models: 'ok',
                },
              ],
            },
            ADMIN,
          ),
        ).join('\n');
      expect(lines('code_execution_off')).to.contain(
        'code execution is off on this install (SANDBOX_MODE is blank, or not a mode the app knows); coding engines need the sandbox broker',
      );
      expect(lines('no_sandbox_broker')).to.contain(
        'this install runs code without the sandbox broker; coding engines need it (set SANDBOX_MODE=broker in .env and re-run)',
      );
    });
  });

  describe('a broker that cannot be asked', () => {
    const recording = () => {
      const lines: Array<{
        level: string;
        message: string;
        meta?: Record<string, unknown>;
      }> = [];
      const at =
        (level: string) => (message: string, meta?: Record<string, unknown>) =>
          lines.push({
            level,
            message,
            ...(meta !== undefined ? { meta } : {}),
          });
      const logger: HarnessLogger = {
        debug: at('debug'),
        info: at('info'),
        warn: at('warn'),
        error: at('error'),
      };
      return { logger, lines };
    };
    const fetchFailing = (cause: unknown) =>
      sinon
        .stub()
        .rejects(Object.assign(new TypeError('fetch failed'), { cause }));
    const viaHttp = (fetchImpl: sinon.SinonStub, logger?: HarnessLogger) =>
      new HttpEngineAvailability(
        async () => 'http://sandbox-broker:8095',
        async () => 'worker-credential',
        fetchImpl as unknown as typeof fetch,
        {
          ttlMs: 0,
          reader: 'test',
          ...(logger !== undefined ? { logger } : {}),
        },
      );

    it('ES-25: no such host is broker_unreachable on the three broker checks; the rest read as before', async () => {
      const setup = await setupOf({
        availability: viaHttp(fetchFailing({ code: 'ENOTFOUND' })),
      });
      for (const id of ['engine_sandbox', 'isolation', 'images'] as const) {
        expect(check(setup, id).state, id).to.equal('unknown');
        expect(check(setup, id).reasonCode, id).to.equal('broker_unreachable');
      }
      expect(check(setup, 'engine_runs').reasonCode).to.equal(undefined);
    });

    it('ES-26: one warning per outage with the error code and no address; recovery says so once', async () => {
      const { logger, lines } = recording();
      const fetchImpl = fetchFailing({ code: 'ENOTFOUND' });
      const engines = service({ availability: viaHttp(fetchImpl, logger) });
      for (let i = 0; i < 3; i += 1) await engines.setup('org-1', ADMIN);
      const warned = lines.filter(
        (l) => l.message === 'engine.broker_unreachable',
      );
      expect(warned).to.have.length(1);
      expect(warned[0]?.level).to.equal('warn');
      expect(warned[0]?.meta).to.include({
        event: 'engine.broker_unreachable',
        reader: 'test',
        errorCode: 'ENOTFOUND',
        errorType: 'TypeError',
      });
      expect(JSON.stringify(lines)).to.not.contain('sandbox-broker:8095');
      fetchImpl.callsFake(
        async () =>
          new Response(
            JSON.stringify({
              ok: true,
              modes: ['docker', 'gvisor'],
              detail: {},
            }),
            { status: 200 },
          ),
      );
      await engines.setup('org-1', ADMIN);
      await engines.setup('org-1', ADMIN);
      expect(
        lines.filter((l) => l.message === 'engine.broker_reachable'),
      ).to.have.length(1);
      fetchImpl.rejects(
        Object.assign(new DOMException('timed out', 'TimeoutError')),
      );
      await engines.setup('org-1', ADMIN);
      const again = lines.filter(
        (l) => l.message === 'engine.broker_unreachable',
      );
      expect(again).to.have.length(2);
      expect(again[1]?.meta?.errorCode).to.equal('timeout');
    });

    it('ES-27: a missing credential, a malformed reply or an HTTP error is logged with its own code and never called unreachable', async () => {
      const cases: Array<
        [string, (logger: HarnessLogger) => HttpEngineAvailability]
      > = [
        [
          'credential_missing',
          (logger) =>
            new HttpEngineAvailability(
              async () => 'http://sandbox-broker:8095',
              async () => null,
              sinon.stub() as unknown as typeof fetch,
              { ttlMs: 0, logger },
            ),
        ],
        [
          'malformed',
          (logger) =>
            viaHttp(
              sinon
                .stub()
                .callsFake(async () => new Response('[]', { status: 200 })),
              logger,
            ),
        ],
        [
          'http_503',
          (logger) =>
            viaHttp(
              sinon
                .stub()
                .callsFake(async () => new Response('', { status: 503 })),
              logger,
            ),
        ],
      ];
      for (const [code, client] of cases) {
        const { logger, lines } = recording();
        const setup = valid(
          await service({ availability: client(logger) }).setup('org-1', ADMIN),
        );
        expect(check(setup, 'engine_sandbox').state, code).to.equal('unknown');
        expect(
          setup.checks.some((c) => c.reasonCode !== undefined),
          code,
        ).to.equal(false);
        const failed = lines.filter((l) => l.level === 'warn');
        expect(failed, code).to.have.length(1);
        expect(failed[0]?.message, code).to.equal('engine.broker_unreadable');
        expect(failed[0]?.meta?.errorCode, code).to.equal(code);
      }
    });

    it('ES-32: a question forget() superseded that settles late does not flip the outage log', async () => {
      const { logger, lines } = recording();
      let settleStale: (value: Response) => void = () => undefined;
      let markStarted: () => void = () => undefined;
      const started = new Promise<void>((resolve) => (markStarted = resolve));
      const fetchImpl = sinon.stub();
      fetchImpl.onFirstCall().callsFake(() => {
        markStarted();
        return new Promise<Response>((resolve) => (settleStale = resolve));
      });
      fetchImpl.rejects(
        Object.assign(new TypeError('fetch failed'), {
          cause: { code: 'ECONNREFUSED' },
        }),
      );
      const client = viaHttp(fetchImpl, logger);
      const stale = client.unavailable();
      await started;
      client.forget();
      await client.unavailable().catch(() => undefined);
      settleStale(
        new Response(
          JSON.stringify({ ok: true, modes: ['gvisor'], detail: {} }),
          {
            status: 200,
          },
        ),
      );
      await stale;
      expect(
        lines.map((l) => l.message),
        'the stale answer is not a recovery',
      ).to.deep.equal(['engine.broker_unreachable']);
      await client.unavailable().catch(() => undefined);
      expect(
        lines.map((l) => l.message),
        'the outage stays logged once',
      ).to.deep.equal(['engine.broker_unreachable']);
    });

    it('ES-28: a run-time reader (the picker, admission) logs the outage too, once; with no broker address nothing is logged', async () => {
      const { logger, lines } = recording();
      const fetchImpl = fetchFailing({ code: 'ECONNREFUSED' });
      const engines = service({ availability: viaHttp(fetchImpl, logger) });
      for (let i = 0; i < 3; i += 1) await engines.engines('org-1');
      expect(
        lines.filter((l) => l.message === 'engine.broker_unreachable'),
      ).to.have.length(1);
      expect(lines[0]?.meta?.errorCode).to.equal('ECONNREFUSED');

      const quiet = recording();
      let endpoint: string | null = 'http://sandbox-broker:8095';
      const fetchDown = fetchFailing({ code: 'ENOTFOUND' });
      const removed = new HttpEngineAvailability(
        async () => endpoint,
        async () => 'worker-credential',
        fetchDown as unknown as typeof fetch,
        { ttlMs: 0, logger: quiet.logger },
      );
      await removed.unavailable().catch(() => undefined);
      endpoint = null;
      expect(await removed.unavailable()).to.equal(null);
      expect(
        quiet.lines.map((l) => l.message),
        'no address configured is not a recovery',
      ).to.deep.equal(['engine.broker_unreachable']);
    });
  });
});
