/**
 * An org's AI mode in its runs' pins and in its live layer (`aiMode.*`).
 * Admission folds the mode into the org layer; the live layer carries the
 * mode the org has now, which each attempt meets with its pin. An org that
 * stores no mode, on a deployment without a Private floor, gets no row at all:
 * its pins keep the bytes and digest they had before modes existed.
 */
import { expect } from 'chai';
import sinon from 'sinon';
import { configCipher } from '../../../src/libs/secrets/configCipher';
import * as cmConfig from '../../../src/modules/configuration_manager/config/config';
import { StoredAiModePolicy } from '../../../src/modules/agent-harness/adapters/configuration/platform-pin-sources';
import { singleStoreOrgSettings } from '../../../src/modules/agent-harness/adapters/configuration/single-store-org-settings';
import { policySnapshotLoader } from '../../../src/modules/agent-harness/adapters/control-plane/policy-snapshot-loader';
import { POLICY_DIMENSIONS } from '../../../src/modules/agent-harness/contracts/generated/core/policy-data';
import { aiModeSection, type AiModeSection } from '../../../src/modules/agent-harness/domain/ai-mode-pin';
import { releaseLayers } from '../../../src/modules/agent-harness/domain/pin-shadow';
import { DimensionRegistry, PolicyResolver, scoped, type ScopedLayer } from '../../../src/modules/agent-harness/domain/policy';
import { liveLayerOf, type PolicyLayer, type Snapshot } from '../../../src/modules/control-plane';
import { InMemoryHeadRevisions } from '../control-plane/support/head-revisions-contract';
import { aLayer } from '../control-plane/support/resolution-fixtures';

const ORG = 'org-a';
const LOCAL: AiModeSection = { locality: 'local_only', builtAgents: false };
const LOCAL_AGENTS: AiModeSection = { locality: 'local_only', builtAgents: true };
const CLOUD: AiModeSection = { locality: 'any', builtAgents: true };

const STORED: Record<string, PolicyLayer> = {
  deployment: aLayer('deployment', { approvals: { writes: 'ask' } }),
  [`org:${ORG}`]: aLayer('org', { budgets: { maxTurns: 10 } }, ORG),
};

const load = async (aiMode: AiModeSection | null | 'absent', stored = STORED): Promise<Snapshot> =>
  policySnapshotLoader({
    heads: new InMemoryHeadRevisions(),
    layers: async () => new Map(Object.entries(stored)),
    ...(aiMode !== 'absent' ? { aiMode: { read: async () => aiMode } } : {}),
  })(ORG, null, 'u1');

const resolve = (snapshot: Snapshot, resolver = new PolicyResolver()) =>
  resolver.resolve([
    { kind: 'release', values: releaseLayers()[0] } as ScopedLayer,
    ...[...snapshot.layers.values()].map(scoped),
  ]);

const BEFORE_MODES = DimensionRegistry.fromTable({
  ...POLICY_DIMENSIONS,
  dimensions: POLICY_DIMENSIONS.dimensions.filter((row) => !row.path.startsWith('aiMode.')),
});

describe('AI mode in the pin and the live layer', () => {
  describe('aiModeSection: the stored mode, with the deployment floor', () => {
    it('nothing stored and no floor: no section', () => {
      expect(aiModeSection(null, null)).to.equal(null);
      expect(aiModeSection({ llm: [] }, null)).to.equal(null);
    });

    it("a stored mode is the profile's locality and built agents", () => {
      expect(aiModeSection({ aiMode: { mode: 'cloud' } }, null)).to.deep.equal(CLOUD);
      expect(aiModeSection({ aiMode: { mode: 'cpu' } }, null)).to.deep.equal(LOCAL);
      expect(aiModeSection({ aiMode: { mode: 'gpu_small' } }, null)).to.deep.equal(LOCAL);
      expect(aiModeSection({ aiMode: { mode: 'gpu_large' } }, null)).to.deep.equal(LOCAL_AGENTS);
    });

    it('a floor beats a stored cloud mode and applies where nothing is stored; a stored Private mode is kept', () => {
      expect(aiModeSection({ aiMode: { mode: 'cloud' } }, 'cpu')).to.deep.equal(LOCAL);
      expect(aiModeSection(null, 'gpu_small')).to.deep.equal(LOCAL);
      expect(aiModeSection({ aiMode: { mode: 'gpu_large' } }, 'cpu')).to.deep.equal(LOCAL_AGENTS);
    });

    it('a stored mode this release cannot read pins the strictest Private mode, never cloud', () => {
      for (const raw of [{ mode: 'quantum' }, { mode: 7 }, 'cpu', {}]) {
        expect(aiModeSection({ aiMode: raw }, null), JSON.stringify(raw)).to.deep.equal(LOCAL);
      }
    });
  });

  describe('the snapshot a pin is resolved from', () => {
    it('no stored mode: the same layers, config and digest as a loader without the source and a table without the rows', async () => {
      const without = await load('absent');
      const none = await load(null);
      expect([...none.layers.entries()]).to.deep.equal([...without.layers.entries()]);
      const resolved = resolve(none);
      expect(resolved.refusal, JSON.stringify(resolved.refusal)).to.equal(null);
      expect(Object.keys(resolved.config?.dimensions ?? {}).filter((path) => path.startsWith('aiMode.'))).to.deep.equal([]);
      const before = resolve(without, new PolicyResolver(BEFORE_MODES));
      expect(resolved.config).to.deep.equal(before.config);
      expect(resolved.digest).to.equal(before.digest);
    });

    it("a stored mode is the org layer's aiMode section, and the pin holds its two rows", async () => {
      const snapshot = await load(LOCAL);
      expect(snapshot.layers.get(`org:${ORG}`)?.aiMode).to.deep.equal(LOCAL);
      expect(snapshot.layers.get(`org:${ORG}`)?.budgets).to.deep.equal({ maxTurns: 10 });
      const resolved = resolve(snapshot);
      expect(resolved.refusal, JSON.stringify(resolved.refusal)).to.equal(null);
      const dimensions = resolved.config?.dimensions ?? {};
      expect(dimensions['aiMode.locality']?.value).to.equal('local_only');
      expect(dimensions['aiMode.builtAgents']?.value).to.equal(false);
    });

    it('an org without a stored layer still gets its mode', async () => {
      const snapshot = await load(LOCAL, {});
      expect(snapshot.layers.get(`org:${ORG}`)).to.deep.equal({
        schemaVersion: 1,
        scope: { kind: 'org', id: ORG },
        aiMode: LOCAL,
      });
    });

    it('an aiMode section written into the stored org policy never stands in for the AI models document', async () => {
      const stored = { ...STORED, [`org:${ORG}`]: aLayer('org', { budgets: { maxTurns: 10 }, aiMode: CLOUD }, ORG) };
      expect((await load(LOCAL, stored)).layers.get(`org:${ORG}`)?.aiMode).to.deep.equal(LOCAL);
      expect((await load(null, stored)).layers.get(`org:${ORG}`)?.aiMode).to.equal(undefined);
    });
  });

  describe('the live layer', () => {
    const of = (aiMode?: AiModeSection | null) =>
      liveLayerOf({ orgId: ORG, revision: 3, layers: new Map(), killSwitch: false, ...(aiMode !== undefined ? { aiMode } : {}) });

    it('no mode: the same document as before modes existed', () => {
      expect(of(null)).to.deep.equal(of());
    });

    it("the org's current mode is a layer every run of the org reads", () => {
      expect(of(LOCAL).layers).to.deep.include({ layer: { schemaVersion: 1, scope: { kind: 'live' }, aiMode: LOCAL } });
    });
  });

  describe('StoredAiModePolicy: the AI models document as stored', () => {
    beforeEach(() => {
      sinon.stub(cmConfig, 'loadConfigurationManagerConfig').returns({ algorithm: 'aes-256-gcm', secretKey: 'a'.repeat(64) } as never);
    });
    afterEach(() => sinon.restore());

    // Stored as the settings page writes it: encrypted. Plain JSON under this key reads as unreadable, never as settings.
    const source = (stored: unknown, floor: 'cpu' | null = null) =>
      new StoredAiModePolicy(
        singleStoreOrgSettings({
          get: async () => (stored === null ? null : configCipher().encrypt(JSON.stringify(stored))),
        } as never),
        () => floor,
      );

    it('reads the stored mode, the floor, or nothing', async () => {
      expect(await source({ llm: [], aiMode: { mode: 'cpu' } }).read(ORG)).to.deep.equal(LOCAL);
      expect(await source(null).read(ORG)).to.equal(null);
      expect(await source(null, 'cpu').read(ORG)).to.deep.equal(LOCAL);
    });

    it('a store that cannot be read fails the read, never reads as no mode', async () => {
      const failing = new StoredAiModePolicy(
        singleStoreOrgSettings({ get: async () => { throw new Error('store down'); } } as never),
        () => null,
      );
      let failed = false;
      try {
        await failing.read(ORG);
      } catch {
        failed = true;
      }
      expect(failed).to.equal(true);
    });
  });
});
