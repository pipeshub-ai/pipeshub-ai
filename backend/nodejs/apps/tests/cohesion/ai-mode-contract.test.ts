import { expect } from 'chai';
import { readFileSync } from 'fs';
import { join } from 'path';
import {
  AI_MODES,
  CONTRACT_VERSION,
  OVERRIDES,
  PRIVATE_MODES,
  applicableOverrides,
  flattenPolicy,
  livenessOf,
  policyFor,
  validateOverrides,
} from '../../src/modules/ai_mode/contract';
import { diffHash, docDigest } from '../../src/modules/ai_mode/preview';
import { canonicalJson } from '../../src/libs/utils/canonical-json';
import { schemaErrors, spec } from '../modules/ai_mode/support/spec-schemas';

// The AI-mode contract is one file that Python and Node each ship a copy of. These checks keep the Node copy equal
// to the source, read the way the module reads it, and the digests computed the way Python computes them.

const REPO = join(__dirname, '..', '..', '..', '..', '..');
const SOURCE = join(REPO, 'contracts', 'ai-mode', 'profiles.json');
const NODE_COPY = join(REPO, 'backend', 'nodejs', 'apps', 'src', 'modules', 'ai_mode', 'profiles.json');
const read = (path: string) => readFileSync(path);
const contract = JSON.parse(read(SOURCE).toString('utf8'));

const PRIVATE_ONLY_READS: Array<[string, unknown]> = [
  ['webSearch', true],
  ['promptProfile', 'standard'],
  ['rerankTopN', 8],
  ['keepMax', 5],
];

describe('AI mode contract (Node half)', () => {
  it('ships a copy byte-identical to contracts/ai-mode/profiles.json', () => {
    expect(read(NODE_COPY).equals(read(SOURCE)), 'copy contracts/ai-mode/profiles.json over the Node copy').to.equal(true);
  });

  it('is imported by the module, so the build puts it in dist', () => {
    const source = readFileSync(join(REPO, 'backend', 'nodejs', 'apps', 'src', 'modules', 'ai_mode', 'contract.ts'), 'utf8');
    expect(source).to.match(/^import profiles from '\.\/profiles\.json';$/m);
    const tsconfig = readFileSync(join(REPO, 'backend', 'nodejs', 'apps', 'tsconfig.json'), 'utf8');
    expect(tsconfig).to.match(/"resolveJsonModule":\s*true/);
    expect(CONTRACT_VERSION).to.equal(contract.contractVersion);
  });

  it('lists cloud and every Private mode, in the contract order', () => {
    expect(AI_MODES).to.deep.equal(['cloud', ...contract.order]);
    expect(PRIVATE_MODES).to.deep.equal(contract.order);
    for (const mode of contract.order) expect(contract.modes[mode].private, mode).to.equal(true);
    expect(contract.modes.cloud.private).to.equal(false);
  });

  for (const mode of ['cloud', 'cpu', 'gpu_small', 'gpu_large']) {
    it(`reads the ${mode} policy as the contract states it, field by field`, () => {
      expect(flattenPolicy(policyFor(mode as never))).to.deep.equal(flattenPolicy(contract.modes[mode].policy));
    });
  }

  it('reads cloud as today: any locality, agents and every side call on, admin choices kept', () => {
    const cloud = policyFor('cloud');
    expect(cloud.locality).to.equal('any');
    expect(cloud.builtAgents).to.equal(true);
    expect(cloud.agentChatMode).to.equal('agent');
    expect(cloud.webSearchDefault).to.equal(true);
    expect(cloud.sideCalls).to.deep.equal(contract.vocabulary.sideCalls);
    expect(Object.values(cloud.indexing).every(Boolean)).to.equal(true);
    expect([cloud.rerankerClass, cloud.ocrClass, cloud.reasoning]).to.deep.equal(['admin', 'admin', 'admin']);
  });

  it('holds no token, slot or thread budget', () => {
    expect(JSON.stringify({ modes: contract.modes, overrides: contract.overrides })).to.not.match(/token|slot|thread/i);
  });

  it('applies an override at its policy path, and drops one it cannot apply', () => {
    expect(policyFor('cpu', { webSearch: true, rerankTopN: 40 }).webSearchDefault).to.equal(true);
    expect(policyFor('cpu', { rerankTopN: 40 }).retrieval.rerankTopN).to.equal(40);
    expect(policyFor('cpu', { 'indexing.classify': true }).indexing.classify).to.equal(true);
    // A stored value from a newer release, or out of range, reads as absent.
    expect(applicableOverrides('cpu', { rerankTopN: 999, fromTheFuture: 1, webSearch: true })).to.deep.equal({ webSearch: true });
    expect(applicableOverrides('cloud', { agentChatMode: 'quick' })).to.deep.equal({});
  });

  it('refuses unknown keys, wrong types, out-of-range values and Private-only keys in cloud', () => {
    expect(validateOverrides('cpu', {})).to.deep.equal([]);
    expect(validateOverrides('cpu', { nope: true })).to.have.length(1);
    expect(validateOverrides('cpu', { webSearch: 'yes' })).to.have.length(1);
    expect(validateOverrides('cpu', { keepMax: 0 })).to.have.length(1);
    expect(validateOverrides('cpu', { keepMax: 1.5 })).to.have.length(1);
    expect(validateOverrides('cpu', { promptProfile: 'huge' })).to.have.length(1);
    expect(validateOverrides('cloud', { agentChatMode: 'quick' })).to.have.length(1);
    // Read only in Private modes, so a cloud org cannot set them.
    for (const [key, value] of PRIVATE_ONLY_READS) {
      expect(validateOverrides('cloud', { [key]: value }), key).to.deep.equal([`${key} can only be set in a private mode`]);
      expect(validateOverrides('cpu', { [key]: value }), key).to.deep.equal([]);
    }
    expect(validateOverrides('cpu', [])).to.have.length(1);
  });

  it('publishes request schemas that take exactly the overrides the contract allows, by mode', () => {
    const published = (o: { type: string; min?: number; max?: number; values?: string[] }) =>
      o.type === 'bool'
        ? { type: 'boolean' }
        : o.type === 'int'
          ? { type: 'integer', minimum: o.min, maximum: o.max }
          : { type: 'string', enum: o.values };
    const expected = (forCloud: boolean) =>
      Object.fromEntries(
        Object.entries(OVERRIDES)
          .filter(([, s]) => !forCloud || s.modes !== 'private')
          .map(([key, s]) => [key, published(s as never)]),
      );
    const schemas = spec.components.schemas;
    expect(schemas.AiModePrivateOverrides.properties).to.deep.equal(expected(false));
    expect(schemas.AiModeCloudOverrides.properties).to.deep.equal(expected(true));
    // The request schemas refuse what the route refuses, and take what it takes.
    const samples: Record<string, unknown>[] = [
      {},
      { webSearch: false },
      { rerankTopN: 200 },
      { rerankTopN: 201 },
      { keepMax: 0 },
      { keepMax: 1.5 },
      { reasoning: 'on' },
      { promptProfile: 'huge' },
      { 'indexing.ner': false },
      { 'indexing.ner': 'no' },
      { nope: true },
    ];
    for (const mode of AI_MODES) {
      for (const overrides of samples) {
        const body = { mode, overrides, contractVersion: CONTRACT_VERSION };
        const accepted = validateOverrides(mode, overrides).length === 0;
        expect(schemaErrors('AiModeRequest', body) === null, JSON.stringify(body)).to.equal(accepted);
        expect(schemaErrors('AiModeUpdateRequest', { ...body, confirmDiffHash: 'sha256:x' }) === null, JSON.stringify(body)).to.equal(accepted);
      }
    }
  });

  it('gives each override the liveness the contract declares', () => {
    for (const spec of Object.values(OVERRIDES)) expect(livenessOf(spec.policy)).to.equal(spec.liveness);
    expect(livenessOf('locality')).to.equal('live');
  });

  describe('digests, as contracts/ai-mode/digest-cases.json computes them', () => {
    const cases = JSON.parse(readFileSync(join(REPO, 'contracts', 'ai-mode', 'digest-cases.json'), 'utf8')).cases as Array<{
      name: string;
      ciphertext: string | null;
      contractVersion: number;
      diff: unknown;
      target: { mode: never; overrides: Record<string, boolean | number | string> };
      docDigest: string;
      canonicalDiff: string;
      diffHash: string;
    }>;
    it('has cases', () => expect(cases.length).to.be.greaterThan(2));
    for (const c of cases) {
      it(c.name, () => {
        expect(docDigest(c.ciphertext)).to.equal(c.docDigest);
        expect(canonicalJson(c.diff)).to.equal(c.canonicalDiff);
        expect(diffHash(c.diff as never, c.docDigest, c.target, c.contractVersion)).to.equal(c.diffHash);
      });
    }
  });
});
