/**
 * A durable child of a run that carries chosen records: when no live worker reads the field, the child is spawned
 * without it and the parent's stream says so beside the spawn (`x.pipeshub.run.notice`, code
 * `chosen_records_unavailable`), never silently. With a worker that reads it, the child carries the set and nothing
 * is said.
 */
import { expect } from 'chai';
import { InMemoryExecutionStore } from '../../../src/modules/agent-harness/adapters/in-memory-execution-store';
import { InMemoryPayloadStore } from '../../../src/modules/agent-harness/adapters/in-memory-journal-store';
import { childEngineAuthority, ChildRunService } from '../../../src/modules/agent-harness/application/child-run-service';
import { ExecutionService } from '../../../src/modules/agent-harness/application/execution-service';
import { silentHarnessLogger } from '../../../src/modules/agent-harness/application/harness-log';
import { JournalService } from '../../../src/modules/agent-harness/application/journal-service';
import { RunAdmissionService } from '../../../src/modules/agent-harness/application/run-admission-service';
import { runSpecSchema } from '../../../src/modules/agent-harness/contracts/generated/core/run-spec';
import { capabilitySnapshot, LEAST_CAPABILITIES } from '../../../src/modules/agent-harness/domain/capabilities';
import type { HarnessRun } from '../../../src/modules/agent-harness/domain/execution';
import { CHOSEN_RECORDS_FEATURE, profileExecutor, runSpecResolver } from '../../../src/modules/agent-harness/domain/run-spec';
import { agentDefinition, grantingAccess } from './support/agent-definition';
import { testCipher } from './support/data-protection';
import { testModelAccess } from './support/model-access';
import { HARNESS_ENABLED } from './support/rollout';
import { FakeEngineCeilings } from './support/org-policy-fakes';

const ORG = 'org-1';
const USER = 'user-1';
const V2 = { ...HARNESS_ENABLED, harnessMajor: 2 as const };
const DURABLE = capabilitySnapshot({ ...LEAST_CAPABILITIES, 'journal.durable': true }, 1);
const CHOSEN = ['rec-a', 'rec-b'];

describe('a durable child of a run with chosen records, when no live worker reads them', () => {
  let now: number;
  let store: InMemoryExecutionStore;
  let payloads: InMemoryPayloadStore;
  let settings: FakeEngineCeilings;

  const allLive = { live: async () => true, metrics: { withheld: () => undefined } } as never;

  const admit = async (): Promise<HarnessRun> => {
    const outcome = await new RunAdmissionService({
      store,
      rollout: { decide: async () => V2, decideForOrg: async () => ({ ...V2, harnessOn: true, resumeInFlightRuns: true }) },
      clock: { now: () => now },
      agentAccess: grantingAccess((agentKey) => agentDefinition({ agentKey, maxChildren: 2 })),
      logger: silentHarnessLogger,
      executors: profileExecutor,
      engineProfiles: settings,
      modelAccess: testModelAccess(),
      workerFeatures: allLive,
      chosenRecordIds: async () => CHOSEN,
    }).submit({
      orgId: ORG,
      actorId: USER,
      agentKey: 'agent-1',
      authorization: 'Bearer t',
      idempotencyKey: `k-${String(now)}`,
      deadlineMs: 60_000,
      input: {
        query: 'compare the two plans',
        recordIds: [],
        filters: {},
        attachments: [],
        model: { chatMode: 'auto', modelKey: 'model-1', modelName: 'gpt-x', modelProvider: 'openAI' },
      },
    });
    if (outcome.route !== 'durable') return expect.fail('expected a durable run');
    return outcome.admission.run;
  };

  const spawn = async (readsChosen: boolean) => {
    const run = await admit();
    const service = new ExecutionService({
      store,
      journal: store.journal,
      journals: new JournalService(payloads, testCipher()),
      capabilities: { current: () => DURABLE },
      resolveSpec: runSpecResolver(profileExecutor),
      chosenRecordIds: async () => CHOSEN,
    });
    const claimed = await service.claim({ orgId: ORG, runId: run.runId, workerId: 'w', attemptId: 'a-1', leaseDurationMs: 60_000 });
    const parentSpec = runSpecSchema.parse((await store.readClaimSubject(ORG, run.runId))?.pinned?.spec);
    const withheld: string[] = [];
    const spawned = await new ChildRunService({
      runs: store,
      children: store,
      journals: new JournalService(payloads, testCipher()),
      workspaces: null,
      logger: silentHarnessLogger,
      engineAuthority: childEngineAuthority(settings),
      sessionShared: () => Promise.resolve(false),
      workerFeatures: {
        live: async (feature: string) => readsChosen || feature !== CHOSEN_RECORDS_FEATURE,
        metrics: { withheld: (feature: string) => void withheld.push(feature) },
      } as never,
    }).spawn(
      { orgId: ORG, runId: run.runId, workerId: 'w', attemptId: 'a-1', fence: claimed.run.fence },
      { invocationId: 't1.0', goal: 'read the second plan', grants: {} },
    );
    const child = await store.readClaimSubject(ORG, spawned.childRunId);
    const notices = (await store.journal.readStream(ORG, run.sessionId, 0, 1_000))
      .filter((event) => event.runId === run.runId && event.type === 'x.pipeshub.run.notice')
      .map((event) => (event.data as { code?: string }).code);
    const extensions = (spec: unknown) =>
      ((spec as { extensions?: Record<string, Record<string, unknown>> }).extensions ?? {})['x.pipeshub'] ?? {};
    return { parent: extensions(parentSpec), child: extensions(runSpecSchema.parse(child?.pinned?.spec)), notices, withheld };
  };

  beforeEach(() => {
    now = 1_000;
    payloads = new InMemoryPayloadStore();
    store = new InMemoryExecutionStore({ now: () => now });
    settings = new FakeEngineCeilings();
  });

  it('spawns the child without the set and tells the person once, beside the spawn', async () => {
    const { parent, child, notices, withheld } = await spawn(false);
    expect(parent['chosenRecordIds']).to.deep.equal(CHOSEN);
    expect(child).to.not.have.property('chosenRecordIds');
    expect(notices).to.deep.equal(['chosen_records_unavailable']);
    expect(withheld).to.include(CHOSEN_RECORDS_FEATURE);
  });

  it('carries the set into the child and says nothing when a live worker reads it', async () => {
    const { child, notices } = await spawn(true);
    expect(child['chosenRecordIds']).to.deep.equal(CHOSEN);
    expect(notices).to.deep.equal([]);
  });
});
