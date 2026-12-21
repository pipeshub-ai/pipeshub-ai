/**
 * The harness flag guide says what this code does. Every agent-harness route it or the test plan's component map names
 * exists in the published spec, and the governed-memory default it states is the policy an unbound deployment runs under.
 */
import { expect } from 'chai';
import { readFileSync } from 'fs';
import yaml from 'js-yaml';
import path from 'path';
import { Container } from 'inversify';
import { MemoryService } from '../../../src/modules/agent-harness/application/memory-service';
import {
  AGENT_HARNESS_MEMORIES,
  AgentHarnessDependencies,
  bindAgentHarness,
} from '../../../src/modules/agent-harness/composition';
import { PERSONAL_MEMORY } from '../../../src/modules/agent-harness/domain/memory';

const ROOT = path.join(__dirname, '../../../../../..');
const FLAGS_MD = readFileSync(path.join(ROOT, 'docs/agent-harness-v2/FLAGS.md'), 'utf8');
const COMPONENTS = readFileSync(path.join(ROOT, 'docs/test-plan/data/components.json'), 'utf8');
const COMPONENT_MAP = readFileSync(path.join(ROOT, 'docs/test-plan/01-component-map.md'), 'utf8');
const MATRIX = JSON.parse(readFileSync(path.join(ROOT, 'contracts/harness/flags.json'), 'utf8')) as {
  flags: Array<{ name: string; changedBy: string }>;
  features: Array<{ name: string; requires: Array<{ flag?: string; reason: string }> }>;
};

/** A path with its parameters blanked, so `{id}` and `{publicationId}` compare equal. */
const shape = (route: string): string => route.replace(/\{[^}]+\}/g, '{}');

describe('the harness flag guide names only real agent-harness routes and the real memory default', () => {
  for (const [doc, text] of [['FLAGS.md', FLAGS_MD], ['components.json', COMPONENTS], ['01-component-map.md', COMPONENT_MAP]] as const) {
    it(`every /api/v1/agent-harness route ${doc} names is in pipeshub-openapi.yaml`, () => {
      const spec = yaml.load(
        readFileSync(path.join(__dirname, '../../../src/modules/api-docs/pipeshub-openapi.yaml'), 'utf8'),
      ) as { paths: Record<string, unknown> };
      const published = new Set(Object.keys(spec.paths).map(shape));
      // `/admin/x` on its own is short for `/api/v1/agent-harness/admin/x`.
      const full = text.replace(/(["`])(\/admin\/)/g, '$1/api/v1/agent-harness$2');
      const named = [...full.matchAll(/\/api\/v1(\/agent-harness\/[A-Za-z0-9_{}\-/]*[A-Za-z0-9_}])(\/\*)?/g)];
      expect(named).to.not.be.empty;
      // `…/internal/*` names a family of routes: some published path must start with it.
      const missing = named.filter(([, route, family]) =>
        family !== undefined ? ![...published].some((p) => p.startsWith(`${route!}/`)) : !published.has(shape(route!)),
      );
      expect(missing.map(([, route]) => route)).to.deep.equal([]);
    });
  }

  it('an unbound deployment runs every org under PERSONAL_MEMORY, as the guide and the matrix say', () => {
    const stated = `PERSONAL_MEMORY (${PERSONAL_MEMORY.mode}, ${PERSONAL_MEMORY.review})`;
    expect(FLAGS_MD).to.include(stated);
    const flag = MATRIX.flags.find((f) => f.name === '/services/agentHarness/memory')!;
    expect(flag.changedBy).to.include('PERSONAL_MEMORY');
    const need = MATRIX.features
      .find((f) => f.name === 'governed_memory')!
      .requires.find((r) => r.flag === '/services/agentHarness/memory')!;
    expect(need.reason).to.include('PERSONAL_MEMORY');
    expect(FLAGS_MD).to.not.match(/absent: off \(today's behaviour\)/);
  });

  it('the binding itself: with no policy source bound, the memory service runs PERSONAL_MEMORY', async () => {
    const container = new Container();
    bindAgentHarness(container, {
      sessions: {},
      conversations: {},
      history: {},
      agentAccess: {},
      rollout: {},
      authority: {},
      keyEncryptionKey: {},
      memory: { policies: { read: async () => ({ value: null, revision: null }) } },
    } as unknown as AgentHarnessDependencies);
    expect(await container.get<MemoryService>(AGENT_HARNESS_MEMORIES).policy('org-unbound')).to.deep.equal(
      PERSONAL_MEMORY,
    );
  });
});
