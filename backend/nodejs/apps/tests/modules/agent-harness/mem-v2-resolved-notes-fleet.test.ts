/**
 * MEM-V2 V1.5: a claim names `resolved_notes` (the worker may journal `context.noted`) only while every
 * live worker can fold the event. A session holding one note would otherwise strand its runs on a worker that cannot
 * read it; while the fleet is mixed, or nothing is known, runs take the tail path, which journals nothing.
 */
import { expect } from 'chai';
import { InMemoryWorkerFeatureSightings } from '../../../src/modules/agent-harness/adapters/in-memory-worker-feature-sightings';
import { ExecutionService } from '../../../src/modules/agent-harness/application/execution-service';
import {
  AVAILABILITY_CACHE_MS,
  SIGHTING_WRITE_INTERVAL_MS,
  WORKER_FEATURE_WINDOW_MS,
  WorkerFeatureAvailability,
} from '../../../src/modules/agent-harness/application/worker-feature-availability';
import {
  claimCapabilities,
  NODE_CAPABILITIES,
  RESOLVED_NOTES_NODE_FEATURE,
} from '../../../src/modules/agent-harness/domain/node-capabilities';
import {
  LEGACY_RUN_FEATURES,
  RESOLVED_NOTES_FEATURE,
  sightedFeatures,
  WITHOUT_RESOLVED_NOTES_SIGHTING,
  WorkerFeature,
} from '../../../src/modules/agent-harness/domain/worker-compat';

const NEW_WORKER: WorkerFeature[] = ['chat', RESOLVED_NOTES_FEATURE];
const OLD_WORKER: WorkerFeature[] = ['chat'];

const fleet = () => {
  let now = 1_000;
  const clock = { now: () => now };
  const availability = new WorkerFeatureAvailability({
    sightings: new InMemoryWorkerFeatureSightings(clock),
    clock,
  });
  const safe = () =>
    ExecutionService.prototype.resolvedNotesSafe.call({
      workerFeatures: availability,
    } as unknown as ExecutionService);
  return {
    availability,
    safe,
    // A claim poll or a renewal, as `ExecutionService` records it.
    seen: (features: WorkerFeature[]) =>
      availability.observe(sightedFeatures(features)),
    advance: (ms: number) => {
      now += ms;
    },
  };
};

describe('MEM-V2 V1.5: claims name resolved notes only while every live worker folds them', () => {
  it('a worker without the feature is recorded as such; one with it is not', () => {
    expect(sightedFeatures(OLD_WORKER)).to.deep.equal([
      'chat',
      WITHOUT_RESOLVED_NOTES_SIGHTING,
    ]);
    expect(sightedFeatures(NEW_WORKER)).to.deep.equal(NEW_WORKER);
    expect(sightedFeatures([])).to.deep.equal([
      WITHOUT_RESOLVED_NOTES_SIGHTING,
    ]);
  });

  it('nobody seen, or no store bound: no', async () => {
    expect(await fleet().safe()).to.equal(false);
    expect(
      await ExecutionService.prototype.resolvedNotesSafe.call({
        workerFeatures: null,
      } as unknown as ExecutionService),
    ).to.equal(false);
  });

  it('only upgraded workers live: yes; one older worker in the window: no, until it has been gone a window', async () => {
    const f = fleet();
    await f.seen(NEW_WORKER);
    expect(await f.safe()).to.equal(true);
    f.advance(Math.max(SIGHTING_WRITE_INTERVAL_MS, AVAILABILITY_CACHE_MS));
    await f.seen(OLD_WORKER);
    await f.seen(NEW_WORKER);
    expect(await f.safe()).to.equal(false);
    f.advance(WORKER_FEATURE_WINDOW_MS + 1);
    await f.seen(NEW_WORKER);
    expect(await f.safe()).to.equal(true);
  });

  it('an older worker is seen at once, whatever an earlier answer cached', async () => {
    const f = fleet();
    await f.seen(NEW_WORKER);
    expect(await f.safe()).to.equal(true);
    await f.seen(OLD_WORKER);
    expect(await f.safe()).to.equal(false);
  });

  it('a store that cannot be read for the older-worker sighting is not safe, even with resolved_notes cached live', async () => {
    let failReads = false;
    let now = 1_000;
    const clock = { now: () => now };
    const inner = new InMemoryWorkerFeatureSightings(clock);
    const availability = new WorkerFeatureAvailability({
      sightings: {
        saw: (features) => inner.saw(features),
        sighting: async (feature) => {
          if (failReads) throw new Error('store down');
          return inner.sighting(feature);
        },
      },
      clock,
    });
    const safe = () =>
      ExecutionService.prototype.resolvedNotesSafe.call({
        workerFeatures: availability,
      } as unknown as ExecutionService);
    await availability.observe(sightedFeatures(NEW_WORKER));
    expect(await safe()).to.equal(true);
    failReads = true;
    now += 1;
    expect(await safe()).to.equal(false);
  });

  it('a claim adds the name only when safe; this Node never names it on its own', () => {
    expect(NODE_CAPABILITIES.features).not.to.include(
      RESOLVED_NOTES_NODE_FEATURE,
    );
    expect(claimCapabilities(NODE_CAPABILITIES, false)).to.equal(
      NODE_CAPABILITIES,
    );
    expect(claimCapabilities(NODE_CAPABILITIES, true).features).to.deep.equal([
      ...NODE_CAPABILITIES.features,
      RESOLVED_NOTES_NODE_FEATURE,
    ]);
  });

  it('a worker fact, not a run shape: a legacy run does not require it', () => {
    expect(LEGACY_RUN_FEATURES).not.to.include(RESOLVED_NOTES_FEATURE);
  });
});
