/** MEM-V2-CIT-3: the verifier's write path gives up after a bounded number of writes that keep losing. */
import { expect } from 'chai';
import sinon from 'sinon';
import { Logger } from '../../../../src/libs/services/logger.service';
import {
  basisOf,
  unverified,
  type CheckedCitationResult,
  type CitationVerification,
  type CitationVerificationWriter,
} from '../../../../src/libs/repositories/citation-verification';
import {
  MAX_WRITE_ATTEMPTS,
  recordVerificationResults,
} from '../../../../src/modules/enterprise_search/services/citation-verifier.service';

const ORG = '65f0c0ffee0000000000abcd';

const result: CheckedCitationResult = {
  citationId: 'c1',
  status: 'changed',
  verifiedRevision: 'etag-2',
  checks: [{ step: 'quote', passed: false }],
  policy: { mode: 'on_event', maxAgeMs: null },
  basis: basisOf(unverified('c1', 'on_event')),
};

describe('CIT-3: recording the verifier results', () => {
  it('a write that keeps losing to failed attempts stops after MAX_WRITE_ATTEMPTS writes', async () => {
    let version = 0;
    let writes = 0;
    // Another check's failed read lands before each write: the version moves, the result it holds does not.
    const writer: CitationVerificationWriter = {
      listVerifications: async () => [],
      deleteVerifications: async () => 0,
      getVerifications: async () => new Map<string, CitationVerification>(),
      recordVerification: async () => {
        writes += 1;
        version += 1;
        return false;
      },
    };
    expect(await recordVerificationResults('o1', [result], writer)).to.deep.equal({ written: 0, dropped: 1, failed: 0 });
    expect(writes).to.equal(MAX_WRITE_ATTEMPTS);
    expect(version).to.equal(MAX_WRITE_ATTEMPTS);
  });

  it("a result that lost to another check's result of the same status and revision is dropped, not written over it", async () => {
    const row = (version: number, lastVerifiedAt: Date): CitationVerification => ({
      citationId: 'c1',
      status: 'verified',
      lastVerifiedAt,
      verifiedRevision: null,
      checks: [],
      policy: { mode: 'on_event', maxAgeMs: null },
      lastAttemptAt: lastVerifiedAt,
      lastAttemptStatus: 'verified',
      version,
    });
    // Read at version 1; another check then recorded verified/null again: only the result's time tells them apart.
    const reads = [row(1, new Date('2026-12-24T10:00:00.000Z')), row(2, new Date('2026-12-24T10:00:00.250Z'))];
    let writes = 0;
    const writer: CitationVerificationWriter = {
      listVerifications: async () => [],
      deleteVerifications: async () => 0,
      getVerifications: async () => new Map([['c1', reads.shift()!]]),
      recordVerification: async () => {
        writes += 1;
        return false;
      },
    };
    const slower = { ...result, verifiedRevision: null, basis: basisOf(reads.shift()!) };
    expect(await recordVerificationResults(ORG, [slower], writer)).to.deep.equal({ written: 0, dropped: 1, failed: 0 });
    expect(writes).to.equal(1);
  });

  it('of two decisions racing, the one whose check started from an older row never replaces the newer', async () => {
    // A store that writes only on the version it is given, as the Mongo and PostgreSQL writers do.
    let row = unverified('c1', 'on_event');
    const writer: CitationVerificationWriter = {
      listVerifications: async () => [],
      deleteVerifications: async () => 0,
      getVerifications: async () => new Map(row.version ? [['c1', row]] : []),
      recordVerification: async (_o, r, read) => {
        if (read.version !== row.version || read.verifiedRevision !== row.verifiedRevision) return false;
        row = { ...row, ...r, lastVerifiedAt: new Date(), lastAttemptAt: new Date(), lastAttemptStatus: r.status, version: row.version + 1 };
        return true;
      },
    };
    // Both checks read the empty row; the later one (the source now says it) answers first.
    const started = basisOf(row);
    const newer: CheckedCitationResult = { ...result, status: 'verified', verifiedRevision: 'etag-3', basis: started };
    const older: CheckedCitationResult = { ...result, status: 'changed', verifiedRevision: 'etag-2', basis: started };
    expect(await recordVerificationResults(ORG, [newer], writer)).to.deep.equal({ written: 1, dropped: 0, failed: 0 });
    expect(await recordVerificationResults(ORG, [older], writer)).to.deep.equal({ written: 0, dropped: 1, failed: 0 });
    expect([row.status, row.verifiedRevision, row.version]).to.deep.equal(['verified', 'etag-3', 1]);
  });

  it('a decisive result still lands when only a failed read moved the row since its check started', async () => {
    let row = unverified('c1', 'on_event');
    const writer: CitationVerificationWriter = {
      listVerifications: async () => [],
      deleteVerifications: async () => 0,
      getVerifications: async () => new Map(row.version ? [['c1', row]] : []),
      recordVerification: async (_o, r, read) => {
        if (read.version !== row.version) return false;
        row = { ...row, status: r.status, verifiedRevision: r.verifiedRevision, version: row.version + 1 };
        return true;
      },
    };
    const started = basisOf(row);
    // Another check's failed read: only the attempt fields and the version move.
    row = { ...row, lastAttemptStatus: 'unreachable', lastAttemptAt: new Date(), version: 1 };
    expect(await recordVerificationResults(ORG, [{ ...result, basis: started }], writer)).to.deep.equal({ written: 1, dropped: 0, failed: 0 });
    expect([row.status, row.version]).to.deep.equal(['changed', 2]);
  });

  it('a write the store refuses costs no other result its write; the failure is counted and logged once, without its text', async () => {
    const warn = sinon.stub(Logger.prototype, 'warn');
    try {
      const written: string[] = [];
      const writer: CitationVerificationWriter = {
        listVerifications: async () => [],
        deleteVerifications: async () => 0,
        getVerifications: async () => new Map<string, CitationVerification>(),
        recordVerification: async (_o, r) => {
          if (r.citationId === 'c2') throw new Error('driver said: host db-7 secret-value');
          written.push(r.citationId);
          return true;
        },
      };
      const batch = ['c1', 'c2', 'c3'].map((citationId) => ({ ...result, citationId }));
      expect(await recordVerificationResults(ORG, batch, writer)).to.deep.equal({ written: 2, dropped: 0, failed: 1 });
      expect(written).to.deep.equal(['c1', 'c3']);
      const lines = warn.getCalls().filter((c) => c.args[0] === 'citation_verify.write_failed');
      expect(lines).to.have.length(1);
      expect(lines[0]!.args[1]).to.deep.equal({ org_id: ORG, citation_id: 'c2', error_class: 'internal' });
      expect(JSON.stringify(lines[0]!.args)).to.not.include('secret-value');
    } finally {
      warn.restore();
    }
  });
});
