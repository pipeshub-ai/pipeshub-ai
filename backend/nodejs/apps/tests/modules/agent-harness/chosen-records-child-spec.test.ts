/**
 * The records chosen for a conversation ride the run's spec (`x.pipeshub.chosenRecordIds`): derived on the server by
 * the configured source (this build supplies none), pinned on a root run that requires the worker feature
 * `chosen_records`, and copied unchanged into every durable child run's spec the way `inheritedGrants` is. The field is
 * optional and additive: with no set, or no live worker that reads it, every spec is what it was without the field.
 */
import { expect } from 'chai';
import { readFileSync } from 'fs';
import { join } from 'path';
import { ChosenRecordsStep } from '../../../src/modules/agent-harness/application/admission/policy-steps';
import { policyContext } from '../../../src/modules/agent-harness/application/admission/context';
import { readChosenRecords } from '../../../src/modules/agent-harness/application/chosen-records';
import { silentHarnessLogger } from '../../../src/modules/agent-harness/application/harness-log';
import { pipeshubRunSpecExtensionSchema } from '../../../src/modules/agent-harness/contracts/generated/ext/pipeshub/run-spec';
import { RunSpec } from '../../../src/modules/agent-harness/contracts/generated/core/run-spec';
import { optionalChosenRecordIds } from '../../../src/modules/agent-harness/binders/admission';
import {
  classifyChosenRecordIds,
  MAX_CHOSEN_RECORDS,
  pinnableChosenRecordIds,
} from '../../../src/modules/agent-harness/domain/chosen-records';
import {
  childFeatures,
  childGrants,
  childRunSpec,
  parentsChosenRecordIds,
  parentsChosenRecordsUnavailable,
} from '../../../src/modules/agent-harness/domain/child-runs';
import { rootRunRequirements } from '../../../src/modules/agent-harness/domain/admission';
import type { AdmitRunCommand } from '../../../src/modules/agent-harness/domain/admission';
import type { HarnessRun } from '../../../src/modules/agent-harness/domain/execution';
import { capabilitySnapshot, LEAST_CAPABILITIES } from '../../../src/modules/agent-harness/domain/capabilities';
import { pinRunSpec, PinnedRunSpec } from '../../../src/modules/agent-harness/domain/run-spec';
import {
  CHOSEN_RECORDS_FEATURE,
  KNOWN_WORKER_FEATURES,
  LEGACY_RUN_FEATURES,
} from '../../../src/modules/agent-harness/domain/worker-compat';
import { noopHarnessEdition } from '../../../src/modules/agent-harness/edition';
import { spawnChildRunSchema } from '../../../src/modules/agent-harness/transport/schemas';
import { admittedJournalAppend } from '../../../src/modules/agent-harness/domain/execution';
import type { JournalEvent } from '../../../src/modules/agent-harness/domain/journal';
import { foldTimeline } from '../../../src/modules/agent-harness/projection/timeline';
import { buildParts } from '../../../src/modules/agent-harness/projection/transcript';
import { goldenSpecSubject } from './support/golden-run-spec';

const table = JSON.parse(
  readFileSync(join(__dirname, '../../../../../../contracts/harness/vectors/child-grants.json'), 'utf8'),
) as { parentSpec: RunSpec };

const DURABLE = capabilitySnapshot({ ...LEAST_CAPABILITIES, 'journal.durable': true }, 1);
const IDS = ['rec-b', 'rec-a', 'rec-c'];
const SORTED = ['rec-a', 'rec-b', 'rec-c'];
const parentSpec: RunSpec = { ...table.parentSpec, executor: { kind: 'loop' } };
const pinnedOf = (spec: RunSpec): PinnedRunSpec => ({
  spec,
  specDigest: `sha256:${'0'.repeat(64)}`,
  capabilities: {} as PinnedRunSpec['capabilities'],
  capabilitiesDigest: `sha256:${'0'.repeat(64)}`,
});
const pipeshub = (spec: RunSpec) => (spec.extensions as Record<string, Record<string, unknown>>)['x.pipeshub'];
const withChosen = (parent: RunSpec, ids: string[]): RunSpec => ({
  ...parent,
  extensions: { ...parent.extensions, 'x.pipeshub': { ...pipeshub(parent), chosenRecordIds: ids } },
});
const withUnavailable = (parent: RunSpec): RunSpec => ({
  ...parent,
  extensions: { ...parent.extensions, 'x.pipeshub': { ...pipeshub(parent), chosenRecordsUnavailable: true } },
});
const childOf = (parent: RunSpec, depth: number, chosen?: readonly string[], unavailable?: boolean) =>
  childRunSpec(
    pinnedOf(parent), childGrants(parent, {}, depth).grants!, undefined, undefined, undefined, undefined, undefined,
    undefined, undefined, undefined, undefined, undefined, undefined, undefined, chosen as string[] | undefined,
    unavailable,
  );

describe('the records chosen for a conversation reach a durable child run (spec field chosenRecordIds)', () => {
  describe('a child spec carries the set the way inheritedGrants is carried', () => {
    it('copies the parent set into the child and needs a worker that reads it', () => {
      const parent = withChosen(parentSpec, SORTED);
      const pinned = childOf(parent, 1, parentsChosenRecordIds(parent));
      expect(pipeshub(pinned.spec)?.['chosenRecordIds']).to.deep.equal(SORTED);
      expect(childFeatures(pinned)).to.include(CHOSEN_RECORDS_FEATURE);
      expect(KNOWN_WORKER_FEATURES).to.include(CHOSEN_RECORDS_FEATURE);
    });

    it('is a copy: changing the parent set later never changes the child', () => {
      const ids = [...SORTED];
      const pinned = childOf(withChosen(parentSpec, ids), 1, ids);
      ids.push('rec-z');
      expect(pipeshub(pinned.spec)?.['chosenRecordIds']).to.deep.equal(SORTED);
    });

    it('a grandchild carries the set its own parent carries', () => {
      const parent = withChosen(parentSpec, SORTED);
      const child = childOf(parent, 1, parentsChosenRecordIds(parent)).spec;
      const grandchild = childOf(child, 2, parentsChosenRecordIds(child));
      expect(pipeshub(grandchild.spec)?.['chosenRecordIds']).to.deep.equal(SORTED);
    });

    it('is omitted when the set is empty, and the child spec is byte-identical to one built without the field', () => {
      const plain = JSON.stringify(childOf(parentSpec, 1).spec);
      for (const none of [undefined, [] as string[]]) {
        const pinned = childOf(parentSpec, 1, none);
        expect(JSON.stringify(pinned.spec)).to.equal(plain);
        expect(pipeshub(pinned.spec)).to.not.have.property('chosenRecordIds');
        expect(childFeatures(pinned)).to.not.include(CHOSEN_RECORDS_FEATURE);
      }
    });

    it('is omitted when the worker lacks the feature (the service passes none), even if the parent spec holds the set', () => {
      const parent = withChosen(parentSpec, SORTED);
      const pinned = childOf(parent, 1, undefined);
      expect(pipeshub(pinned.spec)).to.not.have.property('chosenRecordIds');
      expect(JSON.stringify(pinned.spec)).to.equal(JSON.stringify(childOf(parentSpec, 1).spec));
      expect(childFeatures(pinned)).to.not.include(CHOSEN_RECORDS_FEATURE);
    });
  });

  describe('a child spec carries the marker that the set could not be derived, as it carries the set', () => {
    it('copies the parent marker into the child and into a grandchild, and needs a worker that reads it', () => {
      const parent = withUnavailable(parentSpec);
      expect(parentsChosenRecordsUnavailable(parent)).to.equal(true);
      const child = childOf(parent, 1, undefined, parentsChosenRecordsUnavailable(parent));
      expect(pipeshub(child.spec)?.['chosenRecordsUnavailable']).to.equal(true);
      expect(pipeshub(child.spec)).to.not.have.property('chosenRecordIds');
      expect(childFeatures(child)).to.include(CHOSEN_RECORDS_FEATURE);
      expect(pipeshubRunSpecExtensionSchema.safeParse(pipeshub(child.spec)).success).to.equal(true);
      const grandchild = childOf(child.spec, 2, undefined, parentsChosenRecordsUnavailable(child.spec));
      expect(pipeshub(grandchild.spec)?.['chosenRecordsUnavailable']).to.equal(true);
    });

    it('is not carried when the worker lacks the feature (the service passes false): the child spec is the default one', () => {
      const pinned = childOf(withUnavailable(parentSpec), 1, undefined, false);
      expect(pipeshub(pinned.spec)).to.not.have.property('chosenRecordsUnavailable');
      expect(JSON.stringify(pinned.spec)).to.equal(JSON.stringify(childOf(parentSpec, 1).spec));
      expect(childFeatures(pinned)).to.not.include(CHOSEN_RECORDS_FEATURE);
    });

    it('a parent without the marker gives a child byte-identical to one built without the field', () => {
      expect(parentsChosenRecordsUnavailable(parentSpec)).to.equal(false);
      expect(JSON.stringify(childOf(parentSpec, 1, undefined, false).spec)).to.equal(JSON.stringify(childOf(parentSpec, 1).spec));
    });

    it('a set wins over the marker, so a spec never carries both', () => {
      const pinned = childOf(withUnavailable(withChosen(parentSpec, SORTED)), 1, SORTED, true);
      expect(pipeshub(pinned.spec)?.['chosenRecordIds']).to.deep.equal(SORTED);
      expect(pipeshub(pinned.spec)).to.not.have.property('chosenRecordsUnavailable');
    });
  });

  describe('the set is never taken from a request', () => {
    it("a child admission body that names the set is refused, so a worker's own value is never read", () => {
      const base = { attemptId: 'a', fence: 1, invocationId: 'i', goal: 'g' };
      expect(spawnChildRunSchema.shape.body.safeParse(base).success).to.equal(true);
      expect(spawnChildRunSchema.shape.body.safeParse({ ...base, chosenRecordIds: ['rec-x'] }).success).to.equal(false);
      expect(spawnChildRunSchema.shape.body.safeParse({ ...base, chosenRecordsUnavailable: true }).success).to.equal(false);
    });

    it('the parent spec the server pinned is the only source a child reads', () => {
      expect(parentsChosenRecordIds(parentSpec)).to.equal(undefined);
      expect(parentsChosenRecordIds(withChosen(parentSpec, SORTED))).to.deep.equal(SORTED);
    });

    it("a root spec is pinned from the configured set only, never from a field a request's input carries", () => {
      const subject = goldenSpecSubject();
      const hostile = { ...subject.run.input!, chosenRecordIds: ['rec-evil'] } as unknown as NonNullable<HarnessRun['input']>;
      const run = { ...subject.run, input: hostile, requires: { foldVersion: 1, features: [CHOSEN_RECORDS_FEATURE] } };
      const none = pinRunSpec({ ...subject, run } as never, DURABLE);
      expect(pipeshub(none.spec)).to.not.have.property('chosenRecordIds');
      const set = pinRunSpec({ ...subject, run, chosenRecordIds: IDS } as never, DURABLE);
      expect(pipeshub(set.spec)?.['chosenRecordIds']).to.deep.equal(SORTED);
    });

    it("a request cannot set the marker that the set could not be derived: a field its input carries is ignored", () => {
      const subject = goldenSpecSubject();
      const hostile = { ...subject.run.input!, chosenRecordsUnavailable: true } as unknown as NonNullable<HarnessRun['input']>;
      const run = { ...subject.run, input: hostile, requires: { foldVersion: 1, features: [CHOSEN_RECORDS_FEATURE] } };
      const pinned = pinRunSpec({ ...subject, run } as never, DURABLE);
      expect(pipeshub(pinned.spec)).to.not.have.property('chosenRecordsUnavailable');
      expect(JSON.stringify(pinned.spec)).to.equal(JSON.stringify(pinRunSpec({ ...subject, run: { ...subject.run, requires: run.requires } } as never, DURABLE).spec));
    });
  });

  describe('the root spec', () => {
    const run = (features: string[]) => ({ ...goldenSpecSubject().run, requires: { foldVersion: 1, features } });
    const pin = (features: string[], chosenRecordIds?: readonly string[] | null) =>
      pinRunSpec({ ...goldenSpecSubject(), run: run(features), chosenRecordIds } as never, DURABLE);

    it('carries the set, sorted and unique, on a run that requires the feature', () => {
      const pinned = pin([CHOSEN_RECORDS_FEATURE], ['rec-b', 'rec-a', 'rec-b', 'rec-c']);
      expect(pipeshub(pinned.spec)?.['chosenRecordIds']).to.deep.equal(SORTED);
      expect(pipeshubRunSpecExtensionSchema.safeParse(pipeshub(pinned.spec)).success).to.equal(true);
    });

    it('without the requirement, or without a set, the spec is byte-identical to the default', () => {
      const plain = JSON.stringify(pin([]).spec);
      expect(JSON.stringify(pin([], IDS).spec)).to.equal(plain);
      for (const none of [undefined, null, [] as string[]]) {
        expect(JSON.stringify(pin([CHOSEN_RECORDS_FEATURE], none).spec)).to.equal(plain);
      }
    });

    it('a set the contract would refuse is no set at all, and the spec says it could not be derived', () => {
      for (const refused of [['rec-a', 'has space'], ['rec-a', ''], Array.from({ length: MAX_CHOSEN_RECORDS + 1 }, (_, i) => `r${i}`)]) {
        const pinned = pin([CHOSEN_RECORDS_FEATURE], refused);
        expect(pipeshub(pinned.spec)).to.not.have.property('chosenRecordIds');
        expect(pipeshub(pinned.spec)?.['chosenRecordsUnavailable']).to.equal(true);
        expect(pipeshubRunSpecExtensionSchema.safeParse(pipeshub(pinned.spec)).success).to.equal(true);
      }
    });

    it('the marker the source reported is pinned on a run that requires the feature, and nowhere else', () => {
      const unavailable = (features: string[], chosenRecordIds?: readonly string[] | null) =>
        pinRunSpec(
          { ...goldenSpecSubject(), run: run(features), chosenRecordIds, chosenRecordsUnavailable: true } as never,
          DURABLE,
        );
      expect(pipeshub(unavailable([CHOSEN_RECORDS_FEATURE]).spec)?.['chosenRecordsUnavailable']).to.equal(true);
      // Without the requirement the spec is byte-identical to the default.
      expect(JSON.stringify(unavailable([]).spec)).to.equal(JSON.stringify(pin([]).spec));
      // A usable set wins: a spec never carries both.
      const both = pipeshub(unavailable([CHOSEN_RECORDS_FEATURE], IDS).spec);
      expect(both?.['chosenRecordIds']).to.deep.equal(SORTED);
      expect(both).to.not.have.property('chosenRecordsUnavailable');
    });

    it('a run requires the feature only when admitted to carry it, and no run admitted before it does', () => {
      const command = (chosenRecords?: boolean): AdmitRunCommand => ({ chosenRecords }) as never;
      const root = (c: AdmitRunCommand) =>
        rootRunRequirements({ ...goldenSpecSubject().run, harnessMajor: 2 } as never, c, [], null, null)!.features;
      expect(root(command(true))).to.include(CHOSEN_RECORDS_FEATURE);
      expect(root(command(false))).to.not.include(CHOSEN_RECORDS_FEATURE);
      expect(root(command())).to.not.include(CHOSEN_RECORDS_FEATURE);
      expect(LEGACY_RUN_FEATURES).to.not.include(CHOSEN_RECORDS_FEATURE);
    });
  });

  describe('the contract', () => {
    const base = pipeshub(parentSpec) as Record<string, unknown>;
    const parses = (chosenRecordIds: unknown) =>
      pipeshubRunSpecExtensionSchema.safeParse({ ...base, chosenRecordIds }).success;

    it('round-trips the field and refuses a set it must not hold', () => {
      const parsed = pipeshubRunSpecExtensionSchema.parse({ ...base, chosenRecordIds: SORTED });
      expect(parsed.chosenRecordIds).to.deep.equal(SORTED);
      expect(pipeshubRunSpecExtensionSchema.safeParse(base).success).to.equal(true);
      expect(parses([])).to.equal(false);
      expect(parses(['rec-a', 'rec-a'])).to.equal(false);
      expect(parses(['has space'])).to.equal(false);
      expect(parses(Array.from({ length: MAX_CHOSEN_RECORDS + 1 }, (_, i) => `r${i}`))).to.equal(false);
      expect(parses(Array.from({ length: MAX_CHOSEN_RECORDS }, (_, i) => `r${i}`))).to.equal(true);
    });

    it('round-trips the marker, which only ever says true', () => {
      const parsed = pipeshubRunSpecExtensionSchema.parse({ ...base, chosenRecordsUnavailable: true });
      expect(parsed.chosenRecordsUnavailable).to.equal(true);
      for (const refused of [false, 'true', 1, null]) {
        expect(pipeshubRunSpecExtensionSchema.safeParse({ ...base, chosenRecordsUnavailable: refused }).success, String(refused)).to.equal(false);
      }
    });

    it('classifyChosenRecordIds tells none, a usable set and an answer that cannot be used apart', () => {
      for (const none of [undefined, null, []]) {
        expect(classifyChosenRecordIds(none), JSON.stringify(none)).to.deep.equal({ kind: 'none' });
      }
      expect(classifyChosenRecordIds(IDS)).to.deep.equal({ kind: 'ids', ids: SORTED });
      for (const refused of ['rec-a', 7, {}, [1], ['ok', 7], ['ok', 'no good'], Array.from({ length: MAX_CHOSEN_RECORDS + 1 }, (_, i) => `r${i}`)]) {
        expect(classifyChosenRecordIds(refused), JSON.stringify(refused)).to.deep.equal({ kind: 'unavailable' });
      }
    });

    it('pinnableChosenRecordIds answers what the contract accepts or nothing', () => {
      expect(pinnableChosenRecordIds(IDS)).to.deep.equal(SORTED);
      expect(pinnableChosenRecordIds(['a', 'a'])).to.deep.equal(['a']);
      for (const none of [undefined, null, [], 'rec-a', [1], ['ok', 7], ['ok', 'no good']]) {
        expect(pinnableChosenRecordIds(none as never), JSON.stringify(none)).to.equal(undefined);
      }
    });
  });

  describe('the source hook and the admission step', () => {
    const request = { orgId: 'o', actorId: 'a', sessionId: 's', idempotencyKey: 'k', deadlineMs: 1, input: goldenSpecSubject().run.input! };
    const features = (live: boolean, withheld: string[] = []) => ({
      live: async (feature: string) => (feature === CHOSEN_RECORDS_FEATURE ? live : feature === 'chat'),
      metrics: { withheld: (feature: string) => withheld.push(feature) } as never,
    });
    const decide = async (source: ConstructorParameters<typeof ChosenRecordsStep>[1], live = true, withheld: string[] = []) => {
      const context = policyContext(request, {});
      await new ChosenRecordsStep(silentHarnessLogger, source, features(live, withheld)).run(context);
      return context.chosenRecords;
    };

    it('the default build supplies no source, so nothing is read and no run requires the feature', async () => {
      expect(noopHarnessEdition.chosenRecordIds).to.equal(null);
      expect(optionalChosenRecordIds(noopHarnessEdition.chosenRecordIds)).to.deep.equal({});
      expect(await decide(undefined)).to.equal(undefined);
    });

    it('a source that names records, with a live worker that reads them, makes the run require the feature and keeps the set it read', async () => {
      const seen: unknown[] = [];
      expect(
        await decide(async (scope) => {
          seen.push(scope);
          return IDS;
        }),
      ).to.deep.equal({ kind: 'ids', ids: ['rec-a', 'rec-b', 'rec-c'] });
      // The scope is the verified admission's own, with nothing a client could add.
      expect(seen).to.deep.equal([{ orgId: 'o', actorId: 'a', sessionId: 's' }]);
    });

    const noticesOf = async (source: ConstructorParameters<typeof ChosenRecordsStep>[1], live: boolean) => {
      const context = policyContext(request, {});
      await new ChosenRecordsStep(silentHarnessLogger, source, features(live)).run(context);
      return context.notices;
    };

    it('the notice is journaled with run.admitted by Node, and the saved answer shows it once however often it is journaled', () => {
      const append = admittedJournalAppend(
        { orgId: 'o', sessionId: 's', runId: 'r', actorId: 'a' },
        'session',
        undefined,
        'interactive',
        ['chosen_records_unavailable'],
      );
      expect(append.events.map((event) => event.type)).to.deep.equal(['run.admitted', 'x.pipeshub.run.notice']);
      expect(append.events[1]!.data).to.deep.equal({ code: 'chosen_records_unavailable' });
      let seq = 0;
      const event = (type: string, data: Record<string, unknown>): JournalEvent =>
        ({
          orgId: 'o', sessionId: 's', streamId: 's', seq: (seq += 1), runId: 'r', type, schemaVersion: 1,
          critical: !type.startsWith('x.'), ts: '2026-10-15T12:00:00.000Z', writer: 'node', visibility: 'owner', data,
        }) as JournalEvent;
      const notice = () => event('x.pipeshub.run.notice', { code: 'chosen_records_unavailable' });
      const parts = buildParts(foldTimeline([event('run.admitted', { runKind: 'interactive' }), notice(), notice()], 'r'));
      expect(parts).to.deep.equal([{ type: 'notice', code: 'chosen_records_unavailable', runId: 'r' }]);
    });

    it('is withheld, counted, and told to the person, when no live worker reads the field', async () => {
      const withheld: string[] = [];
      expect(await decide(async () => IDS, false, withheld)).to.equal(undefined);
      expect(withheld).to.deep.equal([CHOSEN_RECORDS_FEATURE]);
      expect(await noticesOf(async () => IDS, false)).to.deep.equal(['chosen_records_unavailable']);
    });

    it('no notice when a live worker reads the set, when no set was chosen, or when there is no source', async () => {
      expect(await noticesOf(async () => IDS, true)).to.equal(undefined);
      expect(await noticesOf(async () => ['not valid!'], true)).to.equal(undefined);
      for (const none of [async () => [], async () => null, async () => undefined]) {
        expect(await noticesOf(none, false)).to.equal(undefined);
      }
      expect(await noticesOf(undefined, false)).to.equal(undefined);
    });

    it('the notice is never added twice, and keeps what other steps already said', async () => {
      const context = policyContext(request, {});
      context.notices = ['resumed'];
      const step = new ChosenRecordsStep(silentHarnessLogger, async () => IDS, features(false));
      await step.run(context);
      await step.run(context);
      expect(context.notices).to.deep.equal(['resumed', 'chosen_records_unavailable']);
    });

    it('an empty set, or no worker availability wired, leaves the run as before', async () => {
      expect(await decide(async () => [])).to.equal(undefined);
      expect(await decide(async () => null)).to.equal(undefined);
      expect(await decide(async () => undefined)).to.equal(undefined);
      const context = policyContext(request, {});
      await new ChosenRecordsStep(silentHarnessLogger, async () => IDS, undefined).run(context);
      expect(context.chosenRecords).to.equal(undefined);
    });

    it('a source that fails or answers something refused is not "none": the run requires the feature to carry the marker', async () => {
      const marker = { kind: 'unavailable' };
      expect(await decide(async () => ['not valid!'])).to.deep.equal(marker);
      expect(
        await decide(async () => {
          throw new Error('store down');
        }),
      ).to.deep.equal(marker);
      expect(await decide(async () => 'rec-a' as never)).to.deep.equal(marker);
    });

    it('a failed source with no live worker that reads the field is withheld, counted and told, like a set', async () => {
      const withheld: string[] = [];
      const failing = async () => {
        throw new Error('store down');
      };
      expect(await decide(failing, false, withheld)).to.equal(undefined);
      expect(withheld).to.deep.equal([CHOSEN_RECORDS_FEATURE]);
      expect(await noticesOf(failing, false)).to.deep.equal(['chosen_records_unavailable']);
    });

    it('a source that does not answer in time reads as unavailable, and a late answer is ignored', async () => {
      const lines: unknown[] = [];
      const logger = { ...silentHarnessLogger, warn: (message: string, meta?: Record<string, unknown>) => lines.push({ message, meta }) };
      const scope = { orgId: 'o', actorId: 'a', sessionId: 's' };
      const never = () => new Promise<readonly string[]>(() => undefined);
      // A source that never answers: this resolves at all only because the read stops waiting.
      expect(await readChosenRecords(never, scope, logger, 'run.x', 20)).to.deep.equal({ kind: 'unavailable' });
      const late = () => new Promise<readonly string[]>((resolve) => setTimeout(() => resolve(['rec-a']), 60));
      expect(await readChosenRecords(late, scope, logger, 'run.x', 20)).to.deep.equal({ kind: 'unavailable' });
      expect(lines).to.have.length(2);
      const quick = async () => ['rec-a'];
      expect(await readChosenRecords(quick, scope, logger, 'run.x', 20)).to.deep.equal({ kind: 'ids', ids: ['rec-a'] });
      expect(lines).to.have.length(2);
    });

    it('a source that fails reads as unavailable and logs no ids; none and a set log nothing', async () => {
      const lines: unknown[] = [];
      const logger = { ...silentHarnessLogger, warn: (message: string, meta?: Record<string, unknown>) => lines.push({ message, meta }) };
      const scope = { orgId: 'o', actorId: 'a', sessionId: 's' };
      const failing = async () => {
        throw new Error('secret-record-id-7 could not be read');
      };
      expect(await readChosenRecords(failing, scope, logger, 'run.x')).to.deep.equal({ kind: 'unavailable' });
      expect(await readChosenRecords(async () => ['secret-record-id-8', 'has space'], scope, logger, 'run.x')).to.deep.equal({ kind: 'unavailable' });
      expect(JSON.stringify(lines)).to.not.include('secret-record-id-7');
      expect(JSON.stringify(lines)).to.not.include('secret-record-id-8');
      expect(lines).to.have.length(2);
      lines.length = 0;
      expect(await readChosenRecords(undefined, scope, logger, 'run.x')).to.deep.equal({ kind: 'none' });
      expect(await readChosenRecords(async () => [], scope, logger, 'run.x')).to.deep.equal({ kind: 'none' });
      expect(await readChosenRecords(async () => ['rec-b', 'rec-a'], scope, logger, 'run.x')).to.deep.equal({ kind: 'ids', ids: ['rec-a', 'rec-b'] });
      expect(lines).to.have.length(0);
    });
  });
});
