/**
 * CC-VERSIONS: Claude Code is supplied by the customer's admin (`supply: admin`, D29), so the allowlist lists every
 * tested version it accepts, each pinned by its own binary digest and image. Which one is built depends on the
 * admin's own binary: a new chat starts on the first listed version the broker has, a chat keeps the version it
 * started on (C14.01), and with none built the picker names the newest and every other accepted one. A release
 * engine's later versions stay opt-in (ADR-OPS-01 D7): they never move ahead because the default is not built.
 */
import { expect } from 'chai';
import { InMemoryCodingEnginePreferences } from '../../../src/modules/agent-harness/adapters/in-memory-coding-engine-preferences';
import { InMemoryExecutionStore } from '../../../src/modules/agent-harness/adapters/in-memory-execution-store';
import { InMemoryPayloadStore } from '../../../src/modules/agent-harness/adapters/in-memory-journal-store';
import {
  CodingEngineService,
  engineNotInstalledMessage,
} from '../../../src/modules/agent-harness/application/coding-engine-service';
import { ExecutionService } from '../../../src/modules/agent-harness/application/execution-service';
import type { HarnessLogger } from '../../../src/modules/agent-harness/application/harness-log';
import { JournalService } from '../../../src/modules/agent-harness/application/journal-service';
import { RunAdmissionService } from '../../../src/modules/agent-harness/application/run-admission-service';
import { RELEASE_ADMIN_SUPPLIED } from '../../../src/modules/agent-harness/contracts/generated/core/policy-data';
import {
  engineRef,
  installedFirst,
  PinnedEngineProfile,
  RELEASE_ENGINE_PROFILES,
} from '../../../src/modules/agent-harness/domain/engine-profiles';
import { capabilitySnapshot, LEAST_CAPABILITIES } from '../../../src/modules/agent-harness/domain/capabilities';
import { HarnessConflictError } from '../../../src/modules/agent-harness/domain/errors';
import { principalRefFor, profileExecutor, runSpecResolver } from '../../../src/modules/agent-harness/domain/run-spec';
import type { EngineAvailability } from '../../../src/modules/agent-harness/ports/engine-availability';
import { testControlPlane } from '../control-plane/support/in-memory';
import { agentDefinition, grantingAccess } from './support/agent-definition';
import { testCipher } from './support/data-protection';
import { testModelAccess } from './support/model-access';
import { HARNESS_ENABLED } from './support/rollout';
import { FakeEngineCeilings } from './support/org-policy-fakes';

const ORG = 'org-1';
const USER = 'user-1';
const V2 = { ...HARNESS_ENABLED, harnessMajor: 2 as const };
const WITH_ENGINES = new Set(['chat', 'code_task_tool', 'executor_engine']);
const DURABLE = capabilitySnapshot({ ...LEAST_CAPABILITIES, 'journal.durable': true }, 1);

const listed = (kind: string): PinnedEngineProfile => {
  const found = RELEASE_ENGINE_PROFILES.find((p) => p.engine.kind === kind);
  if (found === undefined) throw new Error(`no ${kind} in the release`);
  return found;
};
const at = (profile: PinnedEngineProfile, version: string, digit: string): PinnedEngineProfile => ({
  ...profile,
  engine: { ...profile.engine, version, binaryDigest: `sha256:${digit.repeat(64)}` },
});

const CLAUDE = listed('claude_code');
const NEW = CLAUDE.engine.version;
const OLD = '2.1.300';
const OPENCODE = listed('opencode');
const OPENCODE_OLD = at(OPENCODE, '1.0.0', 'e');
/** The release with an older tested Claude Code beside the packaged one, and an opt-in older opencode. */
const RANGE: readonly PinnedEngineProfile[] = RELEASE_ENGINE_PROFILES.flatMap((p) =>
  p.engine.kind === 'claude_code'
    ? [p, at(p, OLD, 'd')]
    : p.engine.kind === 'opencode'
      ? [p, OPENCODE_OLD]
      : [p],
);
const ref = (kind: string, version: string) => `${kind}@${version}`;

const broker = (missing: () => ReadonlySet<string>): EngineAvailability => ({
  unavailable: async () => missing(),
  sandboxMissing: async () => false,
});

describe('CC-VERSIONS: installedFirst', () => {
  it('the release marks Claude Code, and only it, as admin-supplied', () => {
    expect([...RELEASE_ADMIN_SUPPLIED]).to.deep.equal(['claude_code']);
  });

  it('moves a built admin-supplied version ahead of an unbuilt one, each kind keeping its places', () => {
    const ordered = installedFirst(RANGE, new Set([ref('claude_code', NEW)]));
    expect(ordered.map((p) => p.engine.kind)).to.deep.equal(RANGE.map((p) => p.engine.kind));
    const claude = ordered.filter((p) => p.engine.kind === 'claude_code').map((p) => p.engine.version);
    expect(claude).to.deep.equal([OLD, NEW]);
  });

  it('leaves a release engine as listed: its later versions stay opt-in', () => {
    const ordered = installedFirst(RANGE, new Set([engineRef(OPENCODE.engine)]));
    expect(ordered).to.equal(RANGE);
  });

  it('returns the release itself when nothing moves: none missing, the broker silent, or nothing built', () => {
    expect(installedFirst(RANGE, null)).to.equal(RANGE);
    expect(installedFirst(RANGE, new Set())).to.equal(RANGE);
    expect(
      installedFirst(RANGE, new Set([ref('claude_code', NEW), ref('claude_code', OLD)])),
      'nothing built: the newest stays first',
    ).to.equal(RANGE);
    expect(installedFirst(RANGE, new Set([ref('claude_code', OLD)])), 'the newest built').to.equal(RANGE);
  });
});

describe('CC-VERSIONS: the version a chat runs on', () => {
  let now: number;
  let missing: Set<string>;
  let store: InMemoryExecutionStore;
  let execution: ExecutionService;
  let preferences: InMemoryCodingEnginePreferences;
  let ceilings: FakeEngineCeilings;
  let lines: Array<[string, Record<string, unknown> | undefined]>;

  const logger: HarnessLogger = {
    debug: () => undefined,
    info: (event, meta) => void lines.push([event, meta]),
    warn: (event, meta) => void lines.push([event, meta]),
    error: (event, meta) => void lines.push([event, meta]),
  };

  const engines = () =>
    new CodingEngineService({
      ceilings,
      access: { engineRefusals: async () => new Map(), signInsCarried: async () => true },
      preferences,
      transaction: testControlPlane(),
      availability: broker(() => missing),
      engineWorkers: { live: async (feature: string) => WITH_ENGINES.has(feature) },
      releases: RANGE,
    });

  /** Admits an agent turn whose profile lists `engines`; the run's pinned engine and the layer it pinned. */
  const admit = async (
    engineList: string[],
    sessionId?: string,
  ): Promise<{ engine: string | null; layer: unknown; sessionId: string; withheld: string | null }> => {
    now += 1;
    const outcome = await new RunAdmissionService({
      store,
      rollout: {
        decide: async () => V2,
        decideForOrg: async () => ({ ...V2, harnessOn: true, resumeInFlightRuns: true }),
      },
      clock: { now: () => now },
      agentAccess: grantingAccess((agentKey) => agentDefinition({ agentKey, engineProfile: { engines: engineList } })),
      engineProfiles: new FakeEngineCeilings(),
      modelAccess: testModelAccess(),
      engineAvailability: broker(() => missing),
      roles: { roleOf: async () => 'owner' } as never,
      codingEngine: engines(),
      engineReleases: RANGE,
      logger,
      workerFeatures: { live: async () => true, metrics: { withheld: () => undefined } } as never,
    }).submit({
      orgId: ORG,
      actorId: USER,
      agentKey: 'agent-1',
      ...(sessionId !== undefined ? { sessionId } : {}),
      authorization: 'Bearer t',
      idempotencyKey: `k-${String(now)}`,
      deadlineMs: 60_000,
      input: { query: 'q', recordIds: [], filters: {}, attachments: [], model: { chatMode: 'auto' } },
    });
    if (outcome.route !== 'durable') return expect.fail('expected a durable run');
    const run = outcome.admission.run;
    const subject = await store.readClaimSubject(ORG, run.runId);
    const engine = subject?.engineProfile?.engine;
    const withheld = lines.find(([event]) => event === 'run.code_task_withheld')?.[1]?.['reason'];
    lines = [];
    // The turn ends, so the chat takes its next one.
    await execution.control({
      orgId: ORG,
      runId: run.runId,
      expectedRevision: (await store.get(ORG, run.runId))!.revision,
      action: 'cancel',
      by: principalRefFor(USER),
      commandId: `end-${run.runId}`,
      dispatchCommandId: `end-${run.runId}:dispatch`,
    });
    return {
      engine: engine === undefined ? null : ref(engine.kind, engine.version),
      layer: subject?.agentDefinition?.engineProfile,
      sessionId: run.sessionId,
      withheld: typeof withheld === 'string' ? withheld : null,
    };
  };

  beforeEach(() => {
    now = 1_000;
    lines = [];
    missing = new Set();
    store = new InMemoryExecutionStore({ now: () => now });
    preferences = new InMemoryCodingEnginePreferences();
    ceilings = new FakeEngineCeilings();
    execution = new ExecutionService({
      store,
      journal: store.journal,
      journals: new JournalService(new InMemoryPayloadStore(), testCipher()),
      capabilities: { current: () => DURABLE },
      resolveSpec: runSpecResolver(profileExecutor),
    });
  });

  it('CCV-1: with only an older tested version built, a new chat starts on it and its engine child is held to it', async () => {
    missing = new Set([ref('claude_code', NEW)]);
    const first = await admit(['claude_code']);
    expect(first.engine).to.equal(ref('claude_code', OLD));
    expect(first.layer, 'the pinned layer names the version, so an engine child resolves the same one').to.deep.equal({
      engines: [ref('claude_code', OLD)],
    });
  });

  it('CCV-2: with the newest built, a new chat starts on it and the layer is the agent\'s own', async () => {
    const first = await admit(['claude_code']);
    expect(first.engine).to.equal(ref('claude_code', NEW));
    expect(first.layer).to.deep.equal({ engines: ['claude_code'] });
  });

  it('CCV-3: a chat keeps the version it started on after the admin builds the newer one; a new chat takes the newer', async () => {
    missing = new Set([ref('claude_code', NEW)]);
    const first = await admit(['claude_code']);
    expect(first.engine).to.equal(ref('claude_code', OLD));
    expect(await preferences.readSessionPin(ORG, first.sessionId)).to.equal(ref('claude_code', OLD));
    missing = new Set();
    expect((await admit(['claude_code'], first.sessionId)).engine, 'the chat stays').to.equal(ref('claude_code', OLD));
    expect((await admit(['claude_code'])).engine, 'a new chat').to.equal(ref('claude_code', NEW));
  });

  it('CCV-4: with no accepted version built the turn is withheld engine_unavailable', async () => {
    missing = new Set([ref('claude_code', NEW), ref('claude_code', OLD)]);
    const turn = await admit(['claude_code']);
    expect(turn.engine).to.equal(null);
    expect(turn.withheld).to.equal('engine_unavailable');
  });

  it('CCV-5: a release engine whose default is not built is not moved to its opt-in older version', async () => {
    missing = new Set([engineRef(OPENCODE.engine)]);
    const turn = await admit(['opencode']);
    expect(turn.engine).to.equal(null);
    expect(turn.withheld).to.equal('engine_unavailable');
  });

  it('CCV-6: the picker shows Claude Code available while any accepted version is built', async () => {
    missing = new Set([ref('claude_code', NEW)]);
    const view = await engines().view(ORG, USER);
    expect(view.engines.find((e) => e.kind === 'claude_code')).to.deep.equal({ kind: 'claude_code', available: true });
    await engines().assertUsable(ORG, 'claude_code');
  });

  it('CCV-7: with none built the picker names the newest version, and a save names every accepted one and the installer step', async () => {
    missing = new Set([ref('claude_code', NEW), ref('claude_code', OLD)]);
    const view = await engines().view(ORG, USER);
    expect(view.engines.find((e) => e.kind === 'claude_code')).to.deep.equal({
      kind: 'claude_code',
      available: false,
      reason: { code: 'ENGINE_UNAVAILABLE' },
      version: NEW,
    });
    const refused = await engines()
      .setChoice(ORG, USER, 'claude_code')
      .catch((error: unknown) => error);
    expect((refused as HarnessConflictError).code).to.equal('ENGINE_UNAVAILABLE');
    expect((refused as Error).message).to.equal(
      `This coding engine isn't installed on this server. Needs Claude Code ${NEW} (or ${OLD}), built from your own claude binary — run ./install.sh --add-claude-code on the server (deployment/sandbox-images/claude-code/build.sh)`,
    );
    expect((refused as Error).message).to.equal(engineNotInstalledMessage(CLAUDE.engine, RANGE));
  });

  it('CCV-8: a ceiling that admits only the newest version names no other one to build', async () => {
    missing = new Set([ref('claude_code', NEW), ref('claude_code', OLD)]);
    const service = engines();
    await ceilings.write(ORG, { engines: [`claude_code@${NEW}`] });
    const refused = await service.setChoice(ORG, USER, 'claude_code').catch((error: unknown) => error);
    expect((refused as HarnessConflictError).code).to.equal('ENGINE_UNAVAILABLE');
    expect((refused as Error).message).to.include(`Needs Claude Code ${NEW},`);
    expect((refused as Error).message).not.to.include(OLD);
    const view = await service.view(ORG, USER);
    expect(view.engines.find((e) => e.kind === 'claude_code')?.version).to.equal(NEW);
  });
  it("CCV-9: a chat choice for an agent that names a version is checked against that version, not an older built one", async () => {
    missing = new Set([ref('claude_code', NEW)]);
    const service = engines();
    await service.assertSessionChoice(ORG, 'claude_code', ['claude_code']);
    const refused = await service
      .assertSessionChoice(ORG, 'claude_code', [`claude_code@${NEW}`])
      .catch((error: unknown) => error);
    expect((refused as HarnessConflictError).code).to.equal('ENGINE_UNAVAILABLE');
    expect((refused as Error).message).to.include(`Needs Claude Code ${NEW},`);
    expect((refused as Error).message, 'the built older version cannot run this agent').not.to.include(OLD);
    await service.assertSessionChoice(ORG, 'claude_code', [`claude_code@${OLD}`]);
  });

  it('CCV-10: with none built, a bare-kind agent is offered every admitted version and a version-naming one only its own', async () => {
    missing = new Set([ref('claude_code', NEW), ref('claude_code', OLD)]);
    const service = engines();
    const message = async (listed: string[]) =>
      ((await service.assertSessionChoice(ORG, 'claude_code', listed).catch((error: unknown) => error)) as Error).message;
    expect(await message(['claude_code'])).to.include(`Needs Claude Code ${NEW} (or ${OLD}),`);
    expect(await message([`claude_code@${OLD}`])).to.include(`Needs Claude Code ${OLD},`);
    expect(await message([`claude_code@${OLD}`])).not.to.include(NEW);
  });
});
