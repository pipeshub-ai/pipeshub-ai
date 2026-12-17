/** MEM-V2-CIT-3: the verifier's write path gives up after a bounded number of writes that keep losing. */
import { expect } from 'chai';
import type {
  CitationVerification,
  CitationVerificationResult,
  CitationVerificationWriter,
} from '../../../../src/libs/repositories/citation-verification';
import {
  MAX_WRITE_ATTEMPTS,
  recordVerificationResults,
} from '../../../../src/modules/enterprise_search/services/citation-verifier.service';

const result: CitationVerificationResult = {
  citationId: 'c1',
  status: 'changed',
  verifiedRevision: 'etag-2',
  checks: [{ step: 'quote', passed: false }],
  policy: { mode: 'on_event', maxAgeMs: null },
};

describe('CIT-3: recording the verifier results', () => {
  it('a write that keeps losing to failed attempts stops after MAX_WRITE_ATTEMPTS writes', async () => {
    let version = 0;
    let writes = 0;
    // Another check's failed read lands before each write: the version moves, the result it holds does not.
    const writer: CitationVerificationWriter = {
      getVerifications: async () => new Map<string, CitationVerification>(),
      recordVerification: async () => {
        writes += 1;
        version += 1;
        return false;
      },
    };
    expect(await recordVerificationResults('o1', [result], writer)).to.deep.equal({ written: 0, dropped: 1 });
    expect(writes).to.equal(MAX_WRITE_ATTEMPTS);
    expect(version).to.equal(MAX_WRITE_ATTEMPTS);
  });
});
