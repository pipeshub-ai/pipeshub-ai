import { expect } from 'chai';
import { readFileSync } from 'fs';
import { join } from 'path';
import {
  FOLDED_ONLY_SECTIONS,
  assertStorableLayer,
  readPolicyLayer,
  unstorableSection,
} from '../../../src/modules/control-plane/domain/policy-layer';
import { InvalidObject } from '../../../src/modules/control-plane/domain/store-errors';
import type { PolicyLayer } from '../../../src/modules/control-plane/domain/policy-alias';

// The AI mode is folded into a run's pin from the AI models page and the deployment's floor; a stored copy would be
// dropped on every read, so every policy store refuses to write one. The Mongo and PostgreSQL stores run the shared
// PolicyStore contract (PS-14) in their real-store tests; this pins the check they share.

const withMode = { schemaVersion: 1, scope: { kind: 'org', id: 'o1' }, aiMode: { locality: 'local_only', builtAgents: false } } as unknown as PolicyLayer;
const plain = { schemaVersion: 1, scope: { kind: 'org', id: 'o1' }, budgets: { maxUsd: 5 } } as unknown as PolicyLayer;

describe('policy layers: sections that are folded in, never stored', () => {
  it('names aiMode as folded only', () => {
    expect(FOLDED_ONLY_SECTIONS).to.deep.equal(['aiMode']);
  });

  it('refuses a layer that sets aiMode, even one the schema accepts', () => {
    expect(readPolicyLayer(withMode), 'the schema holds the section for pins').to.not.equal(null);
    expect(unstorableSection(withMode)).to.equal('aiMode');
    expect(() => assertStorableLayer('org:o1', withMode)).to.throw(InvalidObject, /aiMode/);
  });

  it('refuses aiMode set to anything, null included', () => {
    expect(() => assertStorableLayer('deployment', { ...plain, aiMode: null } as unknown as PolicyLayer)).to.throw(InvalidObject);
  });

  it('lets every other layer and a delete through', () => {
    expect(() => assertStorableLayer('org:o1', plain)).to.not.throw();
    expect(() => assertStorableLayer('org:o1', null)).to.not.throw();
  });

  it('is checked by both real policy stores on write', () => {
    for (const store of ['mongo.ts', 'pg.ts']) {
      const source = readFileSync(join(__dirname, '..', '..', '..', 'src', 'libs', 'repositories', 'control-plane', 'policy', store), 'utf8');
      expect(source, store).to.match(/async write\([\s\S]*?assertStorableLayer\(scope, layer\);/);
    }
  });
});
