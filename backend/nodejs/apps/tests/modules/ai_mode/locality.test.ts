import { expect } from 'chai';
import { readFileSync } from 'fs';
import { join } from 'path';
import {
  LOCAL_NAME_SUFFIXES,
  LOCAL_NETWORKS,
  METADATA_ADDRESSES,
  METADATA_LABELS,
  isLocalEndpoint,
} from '../../../src/modules/ai_mode/locality';

// The shared table Python's classifier runs too (backend/python/app/ai_mode/locality.py).
const FIXTURE = JSON.parse(
  readFileSync(
    join(__dirname, '..', '..', '..', '..', '..', '..', 'contracts', 'ai-mode', 'locality-cases.json'),
    'utf8',
  ),
) as {
  metadataAddresses: string[];
  metadataLabels: string[];
  localNetworks: string[];
  localNameSuffixes: string[];
  cases: Array<{ input: string; local: boolean; why?: string }>;
};

describe('AI mode locality: which endpoints may be declared local', () => {
  it('uses the same lists as the shared table', () => {
    expect([...METADATA_ADDRESSES].sort()).to.deep.equal([...FIXTURE.metadataAddresses].sort());
    expect([...METADATA_LABELS].sort()).to.deep.equal([...FIXTURE.metadataLabels].sort());
    expect([...LOCAL_NETWORKS].sort()).to.deep.equal([...FIXTURE.localNetworks].sort());
    expect([...LOCAL_NAME_SUFFIXES].sort()).to.deep.equal([...FIXTURE.localNameSuffixes].sort());
  });

  it('has cases on both sides', () => {
    expect(FIXTURE.cases.filter((c) => c.local).length).to.be.greaterThan(10);
    expect(FIXTURE.cases.filter((c) => !c.local).length).to.be.greaterThan(10);
  });

  for (const row of FIXTURE.cases) {
    it(`${JSON.stringify(row.input)} -> ${row.local ? 'local' : `not local (${row.why})`}`, () => {
      expect(isLocalEndpoint(row.input)).to.equal(row.local);
    });
  }

  it('reads anything that is not a string as not local', () => {
    for (const value of [undefined, null, 1, {}, ['http://localhost']]) {
      expect(isLocalEndpoint(value as unknown)).to.equal(false);
    }
  });
});
