/** QA-CIT3-1: which citations name a graph record, from the vectors the Python verifier reads too. */
import { expect } from 'chai';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { namesGraphRecord } from '../../../src/libs/repositories/conversation/record-redaction';
import { verifierChecks } from '../../../src/modules/enterprise_search/services/citation-verification-triggers';

interface Case {
  name: string;
  citationType?: string;
  metadata: Record<string, unknown>;
  namesGraphRecord: boolean;
  verifierChecks: boolean;
}

const VECTORS = join(__dirname, '../../../../../../contracts/harness/vectors/citation-graph-record.json');
const { cases } = JSON.parse(readFileSync(VECTORS, 'utf8')) as { cases: Case[] };

describe('CIT-3: the citations that name a graph record (shared vectors)', () => {
  it('has cases', () => expect(cases.length).to.be.greaterThan(5));
  for (const c of cases) {
    it(c.name, () => {
      expect(namesGraphRecord(c.citationType, c.metadata)).to.equal(c.namesGraphRecord);
      // MEM-V2-CIT-3b: the on-view budget counts only what the Python verifier answers.
      const citation = { citationId: 'c', ...c.metadata, ...(c.citationType !== undefined ? { citationType: c.citationType } : {}) };
      expect(verifierChecks(citation)).to.equal(c.verifierChecks);
    });
  }
});
