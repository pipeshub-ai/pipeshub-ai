import { expect } from 'chai';
import { execFileSync } from 'child_process';
import path from 'path';
import { apiRecord } from '../../../../src/modules/enterprise_search/utils/internal-record-fields';
import {
  dateOnlyMs,
  isoDay,
} from '../../../../src/modules/enterprise_search/utils/date-only-fields';

/**
 * A stored date-only value (epoch ms at 00:00 UTC) is answered as its YYYY-MM-DD day, read in UTC, so a reader west
 * of UTC never sees the day before; the stored value itself is internal.
 */
describe('date-only fields', () => {
  const DEC_19 = 1_797_638_400_000; // 2026-12-19T00:00:00Z
  it('answers the stated day as its UTC day and hides the stored epoch', () => {
    const out = apiRecord({
      _key: 'r1',
      statedDocumentTimestamp: DEC_19,
      statedDocumentDateVia: 'user',
      statedDocumentDateBy: 'u1',
    }) as Record<string, unknown>;
    expect(out.statedDocumentDate).to.equal('2026-12-19');
    expect(out).to.not.have.property('statedDocumentTimestamp');
    expect(out).to.not.have.property('statedDocumentDateBy');
    expect(out.statedDocumentDateVia).to.equal('user');
  });

  it('keeps the day for a client at UTC-8, where new Date(ms) would read the 18th', () => {
    expect(
      new Date(DEC_19).toLocaleDateString('en-CA', {
        timeZone: 'America/Los_Angeles',
      }),
    ).to.equal('2026-12-18');
    expect(isoDay(DEC_19)).to.equal('2026-12-19');
  });

  it('formats the day in UTC in a process west of UTC, where a local-time formatter reads the day before', function () {
    // Its own process, started with TZ set: a zone changed inside a running test process does not hold in every runner.
    this.timeout(120_000);
    const apps = path.resolve(__dirname, '../../../..');
    const mod = path.join(
      apps,
      'src/modules/enterprise_search/utils/date-only-fields',
    );
    const script =
      `const m = require(${JSON.stringify(mod)}); process.stdout.write(JSON.stringify(` +
      `[new Date(${DEC_19}).getDate(), m.isoDay(${DEC_19}), m.isoDay(0), m.isoDay(-86400000)]))`;
    const out = execFileSync(
      process.execPath,
      ['-r', 'ts-node/register', '-e', script],
      {
        cwd: apps,
        encoding: 'utf8',
        env: {
          ...process.env,
          TZ: 'America/Los_Angeles',
          TS_NODE_PROJECT: path.join(apps, 'tsconfig.test.json'),
          TS_NODE_TRANSPILE_ONLY: 'true',
        },
      },
    );
    expect(JSON.parse(out)).to.deep.equal([
      18,
      '2026-12-19',
      '1970-01-01',
      '1969-12-31',
    ]);
  });

  it('answers days before 1970 and 1970-01-01 itself, the same as Python', () => {
    for (const [ms, day] of [
      [-2_208_988_800_000, '1900-01-01'],
      [-86_400_000, '1969-12-31'],
      [0, '1970-01-01'],
      [DEC_19, '2026-12-19'],
    ] as const) {
      expect(isoDay(ms)).to.equal(day);
      expect(dateOnlyMs(day)).to.equal(ms);
      expect(
        (apiRecord({ statedDocumentTimestamp: ms }) as Record<string, unknown>)
          .statedDocumentDate,
      ).to.equal(day);
    }
  });

  it('answers nothing for a value that is not a stored day', () => {
    for (const bad of [
      DEC_19 + 1,
      DEC_19 + 0.5,
      Number.NaN,
      Number.POSITIVE_INFINITY,
      -2_209_075_200_000,
      '2026-12-19',
      true,
      null,
    ]) {
      expect(isoDay(bad)).to.equal(undefined);
      expect(
        apiRecord({ statedDocumentTimestamp: bad }) as Record<string, unknown>,
      ).to.not.have.property('statedDocumentDate');
    }
  });

  it('converts a request day to the stored epoch and refuses what is no calendar day', () => {
    expect(dateOnlyMs('2026-12-19')).to.equal(DEC_19);
    for (const bad of ['2026-02-30', '19-12-2026', '', 5, null])
      expect(dateOnlyMs(bad)).to.equal(undefined);
  });
});
