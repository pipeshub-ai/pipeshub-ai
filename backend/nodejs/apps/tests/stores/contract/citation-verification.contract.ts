/**
 * CIT-03 / CIT-10: what every citation verification store must do, on MongoDB and PostgreSQL. A citation with no row
 * reads as unverified and costs no write; the verifier's write lands only on the row as it read it, so a slower check
 * never overwrites a newer result.
 */
import { expect } from 'chai';
import type {
  CitationVerification,
  CitationVerificationWriter,
} from '../../../src/libs/repositories/citation-verification';

export interface CitationVerificationFixture {
  store: CitationVerificationWriter;
  /** A fresh org id in the store's shape. */
  newOrg(): string;
  /** How many verification rows the org holds. */
  countRows(orgId: string): Promise<number>;
}

export function describeCitationVerificationContract(
  fx: CitationVerificationFixture,
): void {
  const { store } = fx;
  const at = (s: number): Date => new Date(Date.UTC(2026, 11, 17, 0, 0, s));
  const result = (
    citationId: string,
    o: Partial<CitationVerification> = {},
  ): CitationVerification => ({
    citationId,
    status: 'verified',
    lastVerifiedAt: at(10),
    verifiedRevision: 'etag-"1"',
    checks: [
      { step: 'ready', passed: true },
      { step: 'exists', passed: true },
      { step: 'revision', passed: true },
    ],
    policy: { mode: 'on_event', maxAgeMs: null },
    ...o,
  });
  const read = async (orgId: string, id: string) =>
    (await store.getVerifications(orgId, [id])).get(id);

  let org: string;
  beforeEach(() => {
    org = fx.newOrg();
  });

  it('a citation never checked has no row: it reads as unverified, and reading writes nothing', async () => {
    const ids = Array.from({ length: 1000 }, (_, i) => `cit-${i}`);
    expect((await store.getVerifications(org, ids)).size).to.equal(0);
    expect((await store.getVerifications(org, [])).size).to.equal(0);
    expect(await fx.countRows(org)).to.equal(0);
  });

  it('the first result is stored and read back as written', async () => {
    const first = result('c1', {
      status: 'unreachable',
      verifiedRevision: null,
      checks: [{ step: 'exists', passed: false }],
      policy: { mode: 'ttl', maxAgeMs: 86_400_000 },
    });
    expect(await store.recordVerification(org, first, null)).to.equal(true);
    expect(await read(org, 'c1')).to.deep.equal(first);
    const second = result('c1', { lastVerifiedAt: at(20) });
    expect(await store.recordVerification(org, second, null)).to.equal(true);
    expect(await read(org, 'c1')).to.deep.equal(second);
    expect(await fx.countRows(org)).to.equal(1);
  });

  it('a write is conditional on the revision it read: a stale one is refused and changes nothing', async () => {
    const stored = result('c1');
    expect(await store.recordVerification(org, stored, null)).to.equal(true);
    // read before the stored result: no row yet
    expect(await store.recordVerification(org, result('c1', { status: 'changed', lastVerifiedAt: at(30) }), null)).to.equal(false);
    // read at a revision the row is not at
    expect(await store.recordVerification(org, result('c1', { status: 'changed', lastVerifiedAt: at(30) }), 'etag-"0"')).to.equal(false);
    expect(await read(org, 'c1')).to.deep.equal(stored);

    const moved = result('c1', { status: 'moved', verifiedRevision: 'etag-"2"', lastVerifiedAt: at(30) });
    expect(await store.recordVerification(org, moved, 'etag-"1"')).to.equal(true);
    expect(await read(org, 'c1')).to.deep.equal(moved);
  });

  it('a slow check that read its source before the stored result loses, even at the same revision', async () => {
    const newer = result('c1', { status: 'changed', lastVerifiedAt: at(40) });
    expect(await store.recordVerification(org, newer, null)).to.equal(true);
    expect(await store.recordVerification(org, result('c1', { lastVerifiedAt: at(20) }), 'etag-"1"')).to.equal(false);
    expect(await store.recordVerification(org, result('c1', { lastVerifiedAt: null }), 'etag-"1"')).to.equal(false);
    expect(await read(org, 'c1')).to.deep.equal(newer);
  });

  it('a write that expects a revision never creates the row', async () => {
    expect(await store.recordVerification(org, result('c1'), 'etag-"1"')).to.equal(false);
    expect(await read(org, 'c1')).to.equal(undefined);
    expect(await fx.countRows(org)).to.equal(0);
  });

  it('checks racing from the same read: exactly one result is stored', async () => {
    const racers = Array.from({ length: 6 }, (_, i) =>
      result('c1', { verifiedRevision: `etag-"r${i}"`, lastVerifiedAt: at(50) }),
    );
    const won = await Promise.all(racers.map((r) => store.recordVerification(org, r, null)));
    expect(won.filter(Boolean)).to.have.length(1);
    expect(await read(org, 'c1')).to.deep.equal(racers[won.indexOf(true)]);
  });

  it("an org reads and writes only its own rows", async () => {
    const other = fx.newOrg();
    const mine = result('c1');
    expect(await store.recordVerification(org, mine, null)).to.equal(true);
    expect(await read(other, 'c1')).to.equal(undefined);
    expect(await store.recordVerification(other, result('c1', { status: 'source_gone' }), 'etag-"1"')).to.equal(false);
    expect(await store.recordVerification(other, result('c1', { status: 'source_gone' }), null)).to.equal(true);
    expect(await read(org, 'c1')).to.deep.equal(mine);
    expect((await read(other, 'c1'))?.status).to.equal('source_gone');
  });
}
