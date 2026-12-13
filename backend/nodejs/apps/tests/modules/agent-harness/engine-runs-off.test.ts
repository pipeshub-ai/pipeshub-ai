/**
 * Two causes used to read as one "needs the sandbox add-on": the broker reporting no engine sandbox
 * (`engineSandbox: missing`, Helm today) is `ENGINE_SANDBOX_MISSING`; live workers that run no engines
 * (`HARNESS_ENGINE_RUNS` off, or no broker when they started) are `ENGINE_RUNS_OFF`, whose fix is the switch.
 * A Claude Code not installed names the release version to build it at. And (plan 0.2) the picker and admission
 * share one answer: an engine the picker shows available is never withheld by admission for the same broker and
 * worker state, and one it greys is withheld for the same reason.
 */
import { expect } from 'chai';
import { InMemoryCodingEnginePreferences } from '../../../src/modules/agent-harness/adapters/in-memory-coding-engine-preferences';
import { InMemoryExecutionStore } from '../../../src/modules/agent-harness/adapters/in-memory-execution-store';
import {
  CodingEngineService,
  ENGINE_NOT_INSTALLED_MESSAGE,
  ENGINE_RUNS_OFF_MESSAGE,
  ENGINE_SANDBOX_MISSING_MESSAGE,
} from '../../../src/modules/agent-harness/application/coding-engine-service';
import type { HarnessLogger } from '../../../src/modules/agent-harness/application/harness-log';
import { RunAdmissionService } from '../../../src/modules/agent-harness/application/run-admission-service';
import {
  engineRef,
  isAcpKind,
  RELEASE_ENGINE_PROFILES,
} from '../../../src/modules/agent-harness/domain/engine-profiles';
import { HarnessConflictError } from '../../../src/modules/agent-harness/domain/errors';
import type { EngineAvailability } from '../../../src/modules/agent-harness/ports/engine-availability';
import { ERROR_CODES } from '../../../src/modules/agent-harness/contracts/generated/ext/pipeshub/errors';
import { testControlPlane } from '../control-plane/support/in-memory';
import { agentDefinition, grantingAccess } from './support/agent-definition';
import { testModelAccess } from './support/model-access';
import { HARNESS_ENABLED } from './support/rollout';
import { FakeEngineCeilings } from './support/org-policy-fakes';

const LOOP_ONLY = new Set(['chat', 'code_task_tool']);
const WITH_ENGINES = new Set(['chat', 'code_task_tool', 'executor_engine']);

const workers = (live: ReadonlySet<string>) => ({
  live: async (feature: string) => live.has(feature),
  metrics: { withheld: () => undefined },
});

const release = (kind: string) => {
  const profile = RELEASE_ENGINE_PROFILES.find((p) => p.engine.kind === kind);
  if (profile === undefined) throw new Error(`no release profile for ${kind}`);
  return profile.engine;
};
const NATIVE = [
  ...new Set(RELEASE_ENGINE_PROFILES.map((p) => p.engine.kind)),
].filter((kind) => !isAcpKind(kind));

const broker = (state: {
  sandboxMissing?: boolean;
  missing?: string[];
  down?: boolean;
}): EngineAvailability => ({
  unavailable: async () => {
    if (state.down === true)
      throw new Error('getaddrinfo ENOTFOUND sandbox-broker');
    return new Set(
      (state.missing ?? []).map((kind) => engineRef(release(kind))),
    );
  },
  sandboxMissing: async () => {
    if (state.down === true)
      throw new Error('getaddrinfo ENOTFOUND sandbox-broker');
    return state.sandboxMissing === true;
  },
});

const picker = (
  availability: EngineAvailability,
  live: ReadonlySet<string>,
): CodingEngineService =>
  new CodingEngineService({
    ceilings: new FakeEngineCeilings(),
    access: {
      engineRefusals: async () => new Map(),
      signInsCarried: async () => true,
    },
    preferences: new InMemoryCodingEnginePreferences(),
    transaction: testControlPlane(),
    availability,
    engineWorkers: workers(live),
  });

let turn = 0;

/** The reason admission withheld `code_task` for an agent on `engine`, or null when it handed the engine the turn. */
async function withheldReason(
  engine: string,
  availability: EngineAvailability,
  live: ReadonlySet<string>,
): Promise<string | null> {
  const lines: unknown[][] = [];
  const logger: HarnessLogger = {
    debug: () => undefined,
    info: (...args) => void lines.push(args),
    warn: (...args) => void lines.push(args),
    error: (...args) => void lines.push(args),
  };
  const V2 = { ...HARNESS_ENABLED, harnessMajor: 2 as const };
  turn += 1;
  const outcome = await new RunAdmissionService({
    store: new InMemoryExecutionStore({ now: () => 1_000 }),
    rollout: {
      decide: async () => V2,
      decideForOrg: async () => ({
        ...V2,
        harnessOn: true,
        resumeInFlightRuns: true,
      }),
    },
    clock: { now: () => 1_000 },
    agentAccess: grantingAccess((agentKey) =>
      agentDefinition({ agentKey, engineProfile: { engines: [engine] } }),
    ),
    logger,
    engineProfiles: new FakeEngineCeilings(),
    modelAccess: testModelAccess(),
    engineAvailability: availability,
    workerFeatures: workers(live) as never,
  }).submit({
    orgId: 'org-1',
    actorId: 'user-1',
    agentKey: 'agent-1',
    authorization: 'Bearer t',
    idempotencyKey: `k-${turn}`,
    deadlineMs: 60_000,
    input: {
      query: 'q',
      recordIds: [],
      filters: {},
      attachments: [],
      model: { chatMode: 'auto' },
    },
  });
  if (outcome.route !== 'durable') return expect.fail('expected a durable run');
  const line = lines.find((entry) => entry[0] === 'run.code_task_withheld');
  if (line === undefined) return null;
  const reason = /"reason":"([a-z_]+)"/.exec(JSON.stringify(line))?.[1];
  return reason ?? expect.fail(`no reason on ${JSON.stringify(line)}`);
}

/** What admission withholds for each refusal the picker shows about this server's engines. */
const ADMISSION_REASON: Readonly<Record<string, string>> = {
  ENGINE_SANDBOX_MISSING: 'engine_sandbox_missing',
  ENGINE_RUNS_OFF: 'engine_runs_off',
  ENGINE_UNAVAILABLE: 'engine_unavailable',
};

describe('engine runs off is told apart from a missing engine sandbox', () => {
  it('RO-1: workers that run no engines grey every engine ENGINE_RUNS_OFF, and a save says to turn them on', async () => {
    const service = picker(broker({}), LOOP_ONLY);
    const view = await service.view('org-1', 'user-1');
    expect(view.engines.length).to.be.greaterThan(0);
    for (const engine of view.engines) {
      expect(engine).to.deep.equal({
        kind: engine.kind,
        available: false,
        reason: { code: 'ENGINE_RUNS_OFF' },
      });
    }
    const refused = await service
      .setChoice('org-1', 'user-1', 'opencode')
      .catch((error: unknown) => error);
    expect(refused).to.be.instanceOf(HarnessConflictError);
    expect((refused as HarnessConflictError).code).to.equal('ENGINE_RUNS_OFF');
    expect((refused as Error).message).to.equal(ENGINE_RUNS_OFF_MESSAGE);
    expect(ENGINE_RUNS_OFF_MESSAGE).to.equal(
      'Coding engines are turned off on this server. On Docker Compose, run ./install.sh --enable-engines. Otherwise, set HARNESS_ENGINE_RUNS=true in .env and restart the app',
    );
  });

  it('RO-2: the catalogue tells a person to ask their admin, and names the fix for the admin in its meaning', () => {
    const entry = ERROR_CODES.ENGINE_RUNS_OFF;
    expect(entry.status).to.equal(409);
    expect(entry.nextAction).to.deep.equal({
      kind: 'ask_admin',
      text: "Coding engines aren't set up on this server yet. Ask your admin.",
    });
    expect(entry.meaning).to.include('HARNESS_ENGINE_RUNS');
    expect(ERROR_CODES.ENGINE_SANDBOX_MISSING.meaning).to.include(
      'ENGINE_RUNS_OFF',
    );
  });

  it('RO-3: a broker reporting no engine sandbox stays ENGINE_SANDBOX_MISSING, also when no worker runs engines', async () => {
    for (const live of [LOOP_ONLY, WITH_ENGINES]) {
      const service = picker(broker({ sandboxMissing: true }), live);
      const view = await service.view('org-1', 'user-1');
      for (const engine of view.engines) {
        expect(engine.reason).to.deep.equal(
          { code: 'ENGINE_SANDBOX_MISSING' },
          [...live].join(','),
        );
      }
      const refused = await service
        .setChoice('org-1', 'user-1', 'opencode')
        .catch((error: unknown) => error);
      expect((refused as Error).message).to.equal(
        ENGINE_SANDBOX_MISSING_MESSAGE,
      );
      expect(
        await withheldReason(
          'opencode',
          broker({ sandboxMissing: true }),
          live,
        ),
      ).to.equal('engine_sandbox_missing');
    }
  });

  it('RO-4: an unreachable broker with workers that run no engines is engine runs off, not a missing sandbox', async () => {
    const view = await picker(broker({ down: true }), LOOP_ONLY).view(
      'org-1',
      'user-1',
    );
    expect(
      view.engines.every((engine) => engine.reason?.code === 'ENGINE_RUNS_OFF'),
    ).to.equal(true);
    expect(
      await withheldReason('opencode', broker({ down: true }), LOOP_ONLY),
    ).to.equal('engine_runs_off');
  });
});

describe('a Claude Code that is not installed names the version to build', () => {
  const { version } = release('claude_code');

  it('CC-1: the picker carries the release version of an engine not installed, and only of that one', async () => {
    const view = await picker(
      broker({ missing: ['claude_code'] }),
      WITH_ENGINES,
    ).view('org-1', 'user-1');
    const claude = view.engines.find((engine) => engine.kind === 'claude_code');
    expect(claude).to.deep.equal({
      kind: 'claude_code',
      available: false,
      reason: { code: 'ENGINE_UNAVAILABLE' },
      version,
    });
    for (const engine of view.engines.filter((e) => e.kind !== 'claude_code')) {
      expect(engine).to.not.have.property('version');
    }
  });

  it('CC-2: a save names the version and the build script; other engines keep the generic words', async () => {
    const service = picker(
      broker({ missing: ['claude_code', 'codex'] }),
      WITH_ENGINES,
    );
    const claude = await service
      .setChoice('org-1', 'user-1', 'claude_code')
      .catch((error: unknown) => error);
    expect((claude as HarnessConflictError).code).to.equal(
      'ENGINE_UNAVAILABLE',
    );
    expect((claude as Error).message).to.equal(
      `This coding engine isn't installed on this server. Needs Claude Code ${version}, built from your own claude binary — run ./install.sh --add-claude-code on the server (deployment/sandbox-images/claude-code/build.sh)`,
    );
    const codex = await service
      .setChoice('org-1', 'user-1', 'codex')
      .catch((error: unknown) => error);
    expect((codex as Error).message).to.equal(ENGINE_NOT_INSTALLED_MESSAGE);
  });
});

describe('plan 0.2: the picker and admission give one answer for the same broker and worker state', () => {
  const BROKERS: Record<string, EngineAvailability> = {
    ready: broker({}),
    'no engine sandbox': broker({ sandboxMissing: true }),
    'codex not installed': broker({ missing: ['codex'] }),
    'claude_code not installed': broker({ missing: ['claude_code'] }),
    unreachable: broker({ down: true }),
  };
  // Before any worker is seen admission waits for one (no_live_engine_worker) while the picker greys nothing
  // (ADR-CAP-01 D2): that is about workers starting, not the broker, so it is not a state compared here.
  const WORKERS: Record<string, ReadonlySet<string>> = {
    'engine workers': WITH_ENGINES,
    'loop workers only': LOOP_ONLY,
  };

  for (const [brokerName, availability] of Object.entries(BROKERS)) {
    for (const [workersName, live] of Object.entries(WORKERS)) {
      it(`P-1: ${brokerName}, ${workersName}`, async () => {
        const view = await picker(availability, live).view('org-1', 'user-1');
        for (const kind of NATIVE) {
          const shown = view.engines.find((engine) => engine.kind === kind);
          expect(shown, kind).to.not.equal(undefined);
          const withheld = await withheldReason(kind, availability, live);
          if (shown?.available === true) {
            expect(Object.values(ADMISSION_REASON), kind).to.not.include(
              withheld,
            );
            if (kind === 'opencode') expect(withheld, kind).to.equal(null);
          } else {
            const code = shown?.reason?.code ?? '';
            expect(ADMISSION_REASON, `${kind} ${code}`).to.have.property(code);
            expect(withheld, kind).to.equal(ADMISSION_REASON[code]);
          }
        }
      });
    }
  }
});
