/**
 * CIT-03 / CIT-10: what every citation verification store must do, on MongoDB and PostgreSQL. A citation with no row
 * reads as unverified and costs no write; the verifier's write lands only on the row as it read it (its store-set
 * version and revision), so a slower check never overwrites a newer result; a failed read changes nothing but the
 * attempt.
 */
import { expect } from 'chai';
import {
  basisOf,
  unverified,
  type CheckedCitationResult,
  type CitationVerification,
  type CitationVerificationResult,
  type CitationVerificationWriter,
} from '../../../src/libs/repositories/citation-verification';
import { recordVerificationResults } from '../../../src/modules/enterprise_search/services/citation-verifier.service';

export interface CitationVerificationFixture {
  store: CitationVerificationWriter;
  /** A fresh org id in the store's shape. */
  newOrg(): string;
  /** How many verification rows the org holds. */
  countRows(orgId: string): Promise<number>;
  /** Writes a row of another org's id shape behind the repository's back (a stored row the read must not return). */
  plantRow?(orgId: string, citationId: string, asOrg: string): Promise<void>;
}

export function describeCitationVerificationContract(
  fx: CitationVerificationFixture,
): void {
  const { store } = fx;
  const result = (
    citationId: string,
    o: Partial<CitationVerificationResult> = {},
  ): CitationVerificationResult => ({
    citationId,
    status: 'verified',
    verifiedRevision: 'etag-"1"',
    checks: [
      { step: 'ready', passed: true },
      { step: 'exists', passed: true },
      { step: 'revision', passed: true },
    ],
    policy: { mode: 'on_event', maxAgeMs: null },
    ...o,
  });
  const read = async (orgId: string, id: string): Promise<CitationVerification | undefined> =>
    (await store.getVerifications(orgId, [id])).get(id);
  const none = (id: string): CitationVerification => unverified(id, 'on_event');
  /** The result's fields as the row holds them. */
  const resultOf = (row: CitationVerification | undefined) =>
    row && { citationId: row.citationId, status: row.status, verifiedRevision: row.verifiedRevision, checks: row.checks, policy: row.policy };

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

  it('the first result is stored as written, at version 1, with the store clock for its times', async () => {
    const before = Date.now() - 5_000;
    const first = result('c1', { status: 'moved', checks: [{ step: 'quote', passed: true }], policy: { mode: 'ttl', maxAgeMs: 86_400_000 } });
    expect(await store.recordVerification(org, first, none('c1'))).to.equal(true);
    const row = await read(org, 'c1');
    expect(resultOf(row)).to.deep.equal(first);
    expect(row!.version).to.equal(1);
    expect(row!.lastAttemptStatus).to.equal('moved');
    expect(row!.lastVerifiedAt!.getTime()).to.be.within(before, Date.now() + 5_000);
    // MongoDB reads its clock once per $currentDate field, so the two times of one write can be a millisecond apart.
    expect(row!.lastAttemptAt!.getTime()).to.be.closeTo(row!.lastVerifiedAt!.getTime(), 1_000);
    expect(await fx.countRows(org)).to.equal(1);
  });

  it('a write is conditional on the row it read: a stale version or revision is refused and changes nothing', async () => {
    expect(await store.recordVerification(org, result('c1'), none('c1'))).to.equal(true);
    const stored = (await read(org, 'c1'))!;
    // read before the stored result: no row yet
    expect(await store.recordVerification(org, result('c1', { status: 'changed' }), none('c1'))).to.equal(false);
    // the right version, another revision
    expect(await store.recordVerification(org, result('c1', { status: 'changed' }), { version: stored.version, verifiedRevision: 'etag-"0"' })).to.equal(false);
    expect(await read(org, 'c1')).to.deep.equal(stored);

    const moved = result('c1', { status: 'moved', verifiedRevision: 'etag-"2"' });
    expect(await store.recordVerification(org, moved, stored)).to.equal(true);
    const after = (await read(org, 'c1'))!;
    expect(resultOf(after)).to.deep.equal(moved);
    expect(after.version).to.equal(2);
    // a slow check that read version 1 at the same revision loses, whatever its host clock says
    expect(await store.recordVerification(org, result('c1', { verifiedRevision: 'etag-"2"' }), { ...stored, verifiedRevision: 'etag-"2"' })).to.equal(false);
    expect(await read(org, 'c1')).to.deep.equal(after);
  });

  it('a failed read (unreachable) changes nothing but the attempt: the row still reads verified with its revision', async () => {
    expect(await store.recordVerification(org, result('c1'), none('c1'))).to.equal(true);
    const verified = (await read(org, 'c1'))!;
    expect(await store.recordVerification(org, result('c1', { status: 'unreachable', verifiedRevision: null, checks: [{ step: 'exists', passed: false }] }), verified)).to.equal(true);
    const row = (await read(org, 'c1'))!;
    expect(resultOf(row)).to.deep.equal(resultOf(verified));
    expect(row.lastVerifiedAt).to.deep.equal(verified.lastVerifiedAt);
    expect(row.lastAttemptStatus).to.equal('unreachable');
    expect(row.lastAttemptAt!.getTime()).to.be.at.least(verified.lastAttemptAt!.getTime());
    expect(row.version).to.equal(2);
    // the next successful check clears the failed attempt
    expect(await store.recordVerification(org, result('c1'), row)).to.equal(true);
    expect((await read(org, 'c1'))!.lastAttemptStatus).to.equal('verified');
  });

  it('a first check that cannot read the source leaves the citation unverified, with the attempt recorded', async () => {
    expect(await store.recordVerification(org, result('c1', { status: 'unreachable', verifiedRevision: 'etag-"9"' }), none('c1'))).to.equal(true);
    const row = (await read(org, 'c1'))!;
    expect(row.status).to.equal('unverified');
    expect(row.verifiedRevision).to.equal(null);
    expect(row.lastVerifiedAt).to.equal(null);
    expect(row.checks).to.deep.equal([]);
    expect(row.lastAttemptStatus).to.equal('unreachable');
  });

  it('failed reads racing from one read: exactly one lands; a stale one after a same-revision re-check is refused', async () => {
    expect(await store.recordVerification(org, result('c1'), none('c1'))).to.equal(true);
    const v1 = (await read(org, 'c1'))!;
    const won = await Promise.all(Array.from({ length: 6 }, () => store.recordVerification(org, result('c1', { status: 'unreachable' }), v1)));
    expect(won.filter(Boolean)).to.have.length(1);
    const failed = (await read(org, 'c1'))!;
    expect(await store.recordVerification(org, result('c1'), failed)).to.equal(true);
    // read before the re-check, at the same revision: only the version tells it is stale
    expect(await store.recordVerification(org, result('c1', { status: 'unreachable' }), failed)).to.equal(false);
    expect((await read(org, 'c1'))!.lastAttemptStatus).to.equal('verified');
  });

  it('a write that expects a row never creates one', async () => {
    expect(await store.recordVerification(org, result('c1'), { version: 1, verifiedRevision: 'etag-"1"' })).to.equal(false);
    expect(await read(org, 'c1')).to.equal(undefined);
    expect(await fx.countRows(org)).to.equal(0);
  });

  it('checks racing from the same read: exactly one result is stored', async () => {
    for (const from of ['none', 'row'] as const) {
      const id = `race-${from}`;
      if (from === 'row') expect(await store.recordVerification(org, result(id), none(id))).to.equal(true);
      const seen = from === 'row' ? (await read(org, id))! : none(id);
      const racers = Array.from({ length: 6 }, (_, i) => result(id, { verifiedRevision: `etag-"r${i}"` }));
      const won = await Promise.all(racers.map((r) => store.recordVerification(org, r, seen)));
      expect(won.filter(Boolean), from).to.have.length(1);
      expect(resultOf(await read(org, id)), from).to.deep.equal(racers[won.indexOf(true)]);
    }
  });

  it('a status, check step, policy or max age outside the set is refused on every store', async () => {
    for (const bad of [
      result('c1', { status: 'stale' as never }),
      result('c2', { policy: { mode: 'weekly' as never, maxAgeMs: null } }),
      result('c3', { checks: [{ step: 'bogus' as never, passed: true }] }),
      result('c4', { status: 'unverified' as never }),
      result('c5', { policy: { mode: 'ttl', maxAgeMs: -1 } }),
    ]) {
      const refused = await store.recordVerification(org, bad, none(bad.citationId)).then(() => false, () => true);
      expect(refused, bad.citationId).to.equal(true);
    }
    expect(await fx.countRows(org)).to.equal(0);
  });

  /** The store, with `before` run once just before the verifier's first write: another check landing in between. */
  const interleaved = (before: () => Promise<unknown>): CitationVerificationWriter => {
    let pending: (() => Promise<unknown>) | undefined = before;
    return {
      getVerifications: (o, ids) => store.getVerifications(o, ids),
      listVerifications: (o, page) => store.listVerifications(o, page),
      deleteVerifications: (o, ids) => store.deleteVerifications(o, ids),
      recordVerification: async (o, r, readRow) => {
        const run = pending;
        pending = undefined;
        if (run) await run();
        return store.recordVerification(o, r, readRow);
      },
    };
  };
  const failedAttempt = (id: string) => result(id, { status: 'unreachable', verifiedRevision: null, checks: [] });
  /** `r` as the verifier answers it, checked against the row as it is now. */
  const checked = async (r: CitationVerificationResult): Promise<CheckedCitationResult> => ({
    ...r,
    basis: basisOf((await read(org, r.citationId)) ?? none(r.citationId)),
  });

  it("CIT-3: a decisive result that lost to another check's failed read is read again and written", async () => {
    // with a row, and with none (the other check's first attempt creates it)
    expect(await store.recordVerification(org, result('c1'), none('c1'))).to.equal(true);
    for (const id of ['c1', 'c2']) {
      const changed = result(id, { status: 'changed', verifiedRevision: 'etag-"3"' });
      const writer = interleaved(async () => {
        const row = (await read(org, id)) ?? none(id);
        expect(await store.recordVerification(org, failedAttempt(id), row)).to.equal(true);
      });
      expect(await recordVerificationResults(org, [await checked(changed)], writer)).to.deep.equal({ written: 1, dropped: 0, failed: 0 });
      const row = (await read(org, id))!;
      expect(resultOf(row)).to.deep.equal(changed);
      expect(row.lastAttemptStatus).to.equal('changed');
    }
  });

  it("CIT-3: a result that lost to another check's result is dropped; theirs stands", async () => {
    expect(await store.recordVerification(org, result('c1'), none('c1'))).to.equal(true);
    const theirs = result('c1', { status: 'moved', verifiedRevision: 'etag-"4"' });
    const writer = interleaved(async () => store.recordVerification(org, theirs, (await read(org, 'c1'))!));
    const mine = result('c1', { status: 'changed', verifiedRevision: 'etag-"3"' });
    expect(await recordVerificationResults(org, [await checked(mine)], writer)).to.deep.equal({ written: 0, dropped: 1, failed: 0 });
    expect(resultOf(await read(org, 'c1'))).to.deep.equal(theirs);
  });

  it("CIT-3: a result that lost to another check's result of the same status at another revision is dropped", async () => {
    expect(await store.recordVerification(org, result('c1', { status: 'changed', verifiedRevision: 'etag-"1"' }), none('c1'))).to.equal(true);
    const theirs = result('c1', { status: 'changed', verifiedRevision: 'etag-"9"' });
    const writer = interleaved(async () => store.recordVerification(org, theirs, (await read(org, 'c1'))!));
    const mine = result('c1', { status: 'changed', verifiedRevision: 'etag-"1"' });
    expect(await recordVerificationResults(org, [await checked(mine)], writer)).to.deep.equal({ written: 0, dropped: 1, failed: 0 });
    expect(resultOf(await read(org, 'c1'))).to.deep.equal(theirs);
  });

  it("CIT-3: a result that lost to another check's result of the same status and revision is dropped; theirs stands", async () => {
    const tokenless = result('c1', { verifiedRevision: null });
    expect(await store.recordVerification(org, tokenless, none('c1'))).to.equal(true);
    // The stores keep times to the millisecond; let the other check's result land in a later one.
    await new Promise((r) => setTimeout(r, 5));
    const theirs = result('c1', { verifiedRevision: null, checks: [{ step: 'quote', passed: true }] });
    const writer = interleaved(async () => store.recordVerification(org, theirs, (await read(org, 'c1'))!));
    const mine = result('c1', { status: 'changed', verifiedRevision: null });
    expect(await recordVerificationResults(org, [await checked(mine)], writer)).to.deep.equal({ written: 0, dropped: 1, failed: 0 });
    expect(resultOf(await read(org, 'c1'))).to.deep.equal(theirs);
  });

  it("CIT-3: a result whose check started before another check's result landed is dropped, even when it arrives after", async () => {
    expect(await store.recordVerification(org, result('c1'), none('c1'))).to.equal(true);
    const mine = await checked(result('c1', { status: 'changed', verifiedRevision: 'etag-"3"' }));
    // Another check started later, answered first, and recorded its result before mine reached the recorder.
    const theirs = result('c1', { status: 'moved', verifiedRevision: 'etag-"4"' });
    expect(await store.recordVerification(org, theirs, (await read(org, 'c1'))!)).to.equal(true);
    expect(await recordVerificationResults(org, [mine], store)).to.deep.equal({ written: 0, dropped: 1, failed: 0 });
    expect(resultOf(await read(org, 'c1'))).to.deep.equal(theirs);
  });

  it('CIT-3: a failed read that lost is not written again', async () => {
    expect(await store.recordVerification(org, result('c1'), none('c1'))).to.equal(true);
    const writer = interleaved(async () => store.recordVerification(org, failedAttempt('c1'), (await read(org, 'c1'))!));
    expect(await recordVerificationResults(org, [await checked(failedAttempt('c1'))], writer)).to.deep.equal({ written: 0, dropped: 1, failed: 0 });
    expect((await read(org, 'c1'))!.version).to.equal(2);
  });

  it('CIT-3b: listVerifications pages the org\'s rows in citation-id order, resumable from the last id; another org\'s never', async () => {
    const ids = ['c-04', 'c-01', 'c-03', 'c-02', 'c-05'];
    for (const id of ids) expect(await store.recordVerification(org, result(id), none(id))).to.equal(true);
    const other = fx.newOrg();
    expect(await store.recordVerification(other, result('c-00'), none('c-00'))).to.equal(true);
    const seen: string[] = [];
    let after: string | undefined;
    for (let pages = 0; pages < 10; pages += 1) {
      const page = await store.listVerifications(org, { limit: 2, ...(after !== undefined ? { after } : {}) });
      if (page.length === 0) break;
      expect(page.length).to.be.at.most(2);
      seen.push(...page.map((row) => row.citationId));
      after = page[page.length - 1]!.citationId;
    }
    expect(seen).to.deep.equal([...ids].sort());
    expect((await store.listVerifications(org, { limit: 10 }))[0]).to.include({ citationId: 'c-01', status: 'verified', version: 1 });
    expect(await store.listVerifications(org, { limit: 0 })).to.deep.equal([]);
  });

  it('CIT-3b: deleteVerifications deletes only the org\'s rows of those citations and counts them', async () => {
    for (const id of ['d1', 'd2', 'd3']) expect(await store.recordVerification(org, result(id), none(id))).to.equal(true);
    const other = fx.newOrg();
    expect(await store.recordVerification(other, result('d1'), none('d1'))).to.equal(true);
    expect(await store.deleteVerifications(org, ['d1', 'd3', 'never'])).to.equal(2);
    expect(await store.deleteVerifications(org, [])).to.equal(0);
    expect([...(await store.getVerifications(org, ['d1', 'd2', 'd3'])).keys()]).to.deep.equal(['d2']);
    expect((await store.getVerifications(other, ['d1'])).size).to.equal(1);
  });

  it('an org reads and writes only its own rows', async () => {
    const other = fx.newOrg();
    expect(await store.recordVerification(org, result('c1'), none('c1'))).to.equal(true);
    const mine = (await read(org, 'c1'))!;
    expect(await read(other, 'c1')).to.equal(undefined);
    expect(await store.recordVerification(other, result('c1', { status: 'source_gone' }), mine)).to.equal(false);
    expect(await store.recordVerification(other, result('c1', { status: 'source_gone' }), none('c1'))).to.equal(true);
    expect(await read(org, 'c1')).to.deep.equal(mine);
    expect((await read(other, 'c1'))?.status).to.equal('source_gone');
  });

  if (fx.plantRow)
    it("a stored row keyed under this org's id but holding another org is never read (the org filter, not only the key)", async () => {
      const other = fx.newOrg();
      await fx.plantRow!(org, 'c1', other);
      expect(await read(org, 'c1')).to.equal(undefined);
    });
}
