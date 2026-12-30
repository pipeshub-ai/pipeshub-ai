/**
 * An ended run as a store keeps it, with a name or a path a person chose in every field that can hold one, and what must be
 * left of it once its conversation is erased. One fixture for the domain rule and both stores.
 */
import { expect } from 'chai';
import { canonicalJson } from '../../../../src/modules/agent-harness/contracts/canonical-json';
import { pipeshubRunSpecExtensionSchema } from '../../../../src/modules/agent-harness/contracts/generated/ext/pipeshub/run-spec';
import { effectivePolicyOf } from '../../../../src/modules/agent-harness/domain/effective-policy';
import { listedEngine } from '../../../../src/modules/agent-harness/domain/run-lists';
import { PinnedRunSpec, pinRunSpec, readPinnedSpec } from '../../../../src/modules/agent-harness/domain/run-spec';
import { RELEASE_ENGINE_PROFILES } from '../../../../src/modules/agent-harness/domain/engine-profiles';
import { capabilitySnapshot, LEAST_CAPABILITIES } from '../../../../src/modules/agent-harness/domain/capabilities';
import { goldenSpecSubject } from './golden-run-spec';

/** Every chosen name carries it, so one search of the stored row finds any that is left. */
export const NAME = 'CHOSEN-name';

const SHA = `sha256:${'a'.repeat(64)}` as const;

/** The pin of an engine run, with the fields a conversation can put names in. */
export function namedPin(): PinnedRunSpec {
  const { spec } = pinRunSpec(
    goldenSpecSubject(),
    capabilitySnapshot({ ...LEAST_CAPABILITIES, 'journal.durable': true }, 1),
  );
  const extension = spec.extensions!['x.pipeshub'] as Record<string, unknown>;
  const profile = { ...RELEASE_ENGINE_PROFILES[0]!, skills: [NAME] };
  return {
    spec: {
      ...spec,
      executor: { kind: 'engine', engine: { ...profile.engine, profileDigest: SHA, profile } },
      gates: { verify: { checks: [{ kind: 'file', path: `${NAME}.docx` }], onFail: 'flag' } },
      extensions: {
        'x.pipeshub': {
          ...extension,
          skills: [{ name: NAME, version: 1, bundleDigest: SHA }],
          subAgent: { role: NAME, toolNames: [NAME] },
          deliverable: { name: `${NAME}.docx` },
          repository: { url: `https://example.com/${NAME}.git` },
          environment: { setup: NAME },
          resolved: { skills: [NAME] },
        },
      },
    } as unknown as PinnedRunSpec['spec'],
    specDigest: SHA,
    capabilities: { 'journal.durable': true } as unknown as PinnedRunSpec['capabilities'],
    capabilitiesDigest: SHA,
  };
}

/** The run's row (the PostgreSQL `doc`, the MongoDB document). */
export const namedRun = (orgId: string, sessionId: string, runId: string): Record<string, unknown> => ({
  orgId,
  runId,
  sessionId,
  actorId: 'ana',
  userMessageKey: 'm',
  idempotencyKey: `hk1:${'0'.repeat(64)}`,
  payloadHash: 'h',
  harnessMajor: 2,
  profile: 'dispatched',
  status: 'completed',
  revision: 3,
  fence: 1,
  absoluteDeadlineAt: 1,
  createdAt: 1,
  updatedAt: 1,
  input: { query: NAME },
  agentDefinition: null,
  followups: [],
  engineProfile: { ...RELEASE_ENGINE_PROFILES[0]!, skills: [NAME] },
  trigger: { scheduleId: 'sch-1', firingId: 'f-1', slotKey: 'k', maxCostUsd: 2, scheduleName: NAME },
  repository: { url: `https://example.com/${NAME}.git` },
  gates: { verify: { checks: [{ kind: 'file', path: NAME }], onFail: 'flag' } },
  turnRows: { answer: { title: NAME } },
  resolved: canonicalJson({ skills: [NAME] }),
  pinned: canonicalJson(namedPin()),
});

/** The pin holds no name and still answers its readers after the run's end: the budget, the lists, the policy view. */
export function expectErasedPin(stored: string): void {
  const before = namedPin();
  expect(stored).to.not.include(NAME);
  const pin = JSON.parse(stored) as PinnedRunSpec;
  expect(pin).to.deep.include({
    specDigest: before.specDigest,
    capabilities: before.capabilities,
    capabilitiesDigest: before.capabilitiesDigest,
  });
  const spec = readPinnedSpec(pin.spec);
  expect(spec.budgets).to.deep.equal(before.spec.budgets);
  expect(spec.model).to.deep.equal(before.spec.model);
  expect(listedEngine(null, spec)).to.equal(listedEngine(null, before.spec));
  expect(effectivePolicyOf(spec)).to.deep.equal(effectivePolicyOf(before.spec));
  const extension = pipeshubRunSpecExtensionSchema.safeParse(spec.extensions!['x.pipeshub']);
  expect(extension.success, JSON.stringify(extension.error?.issues)).to.equal(true);
}

/** The whole row: no name, and still the run of its schedule, with its ids. */
export function expectErasedRun(row: Record<string, unknown>): void {
  expect(JSON.stringify(row)).to.not.include(NAME);
  expect(row).to.deep.include({
    status: 'completed',
    input: null,
    trigger: { scheduleId: 'sch-1', firingId: 'f-1', slotKey: 'k', maxCostUsd: 2 },
  });
  expect((row['engineProfile'] as { engine: unknown; skills: unknown })).to.deep.include({
    engine: RELEASE_ENGINE_PROFILES[0]!.engine,
    skills: [],
  });
  for (const field of ['repository', 'gates', 'turnRows', 'resolved', 'label']) expect(row).to.not.have.property(field);
  expectErasedPin(row['pinned'] as string);
}
