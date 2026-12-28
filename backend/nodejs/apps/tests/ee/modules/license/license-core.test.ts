// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

import { expect } from 'chai';
import { generateKeyPairSync, sign, type KeyObject } from 'crypto';
import {
  licenseAddressProblem,
  PUBLIC_URL_ENV,
} from '../../../../src/ee/modules/license/license-binding';
import {
  checkLicense,
  LicenseError,
  licenseSigningInput,
} from '../../../../src/ee/modules/license/license-codec';
import {
  LICENSE_PUBLIC_KEY_ENV,
  resolveLicenseKeys,
  useLicenseKeysForTesting,
} from '../../../../src/ee/modules/license/license-keys';
import {
  CLOCK_ROLLBACK_TOLERANCE_MS,
  DEFAULT_GRACE_DAYS,
  MAX_GRACE_DAYS,
} from '../../../../src/ee/modules/license/license-policy';
import {
  evaluateLicenses,
  licenseTime,
  neverInForce,
} from '../../../../src/ee/modules/license/license-state';
import {
  LICENSE_FORMAT,
  type LicensePayload,
  type SignedLicense,
} from '../../../../src/ee/modules/license/license.types';

const DAY_MS = 24 * 60 * 60 * 1000;
const NOW = new Date('2026-11-20T12:00:00.000Z');
const ADDRESS = 'https://pipeshub.license.test';
const iso = (offsetMs: number): string =>
  new Date(NOW.getTime() + offsetMs).toISOString();

const payload = (overrides: Partial<LicensePayload> = {}): LicensePayload => ({
  version: 1,
  licenseId: 'lic_core_test',
  licensee: 'Example Org',
  type: 'pro',
  seats: 100,
  startDate: iso(-DAY_MS),
  endDate: iso(30 * DAY_MS),
  issuedAt: iso(-DAY_MS),
  url: ADDRESS,
  ...overrides,
});

const reasonOf = (run: () => unknown): string => {
  try {
    run();
  } catch (error) {
    if (error instanceof LicenseError) return error.reason;
    throw error;
  }
  return 'accepted';
};

describe('license core', () => {
  // Keys are made for this run: no real key is ever in a test.
  let privateKey: KeyObject;
  let restoreKeys: () => void;

  const signed = (
    license: LicensePayload,
    key: KeyObject = privateKey,
  ): SignedLicense => ({
    format: LICENSE_FORMAT,
    keyId: 'test-key',
    license,
    signature: sign(null, licenseSigningInput(license), key).toString(
      'base64url',
    ),
  });

  before(() => {
    const pair = generateKeyPairSync('ed25519');
    privateKey = pair.privateKey;
    restoreKeys = useLicenseKeysForTesting([
      pair.publicKey.export({ format: 'pem', type: 'spki' }),
    ]);
  });

  after(() => {
    restoreKeys();
  });

  it('accepts a file signed with a trusted key and gives it the default grace', () => {
    const verified = checkLicense(signed(payload()), NOW);
    expect(verified.licenseId).to.equal('lic_core_test');
    expect(verified.graceDays).to.equal(DEFAULT_GRACE_DAYS);
    expect(verified.graceEndsAt.getTime()).to.equal(
      verified.endDate.getTime() + DEFAULT_GRACE_DAYS * DAY_MS,
    );
  });

  it('refuses a date or time that is not on the calendar, and keeps real ones', () => {
    for (const endDate of [
      '2027-02-30T12:00:00Z',
      '2025-02-29T12:00:00Z',
      '2027-04-31T12:00:00Z',
      '2027-13-01T12:00:00Z',
      '2027-01-00T12:00:00Z',
      '2027-01-01T24:00:00Z',
      '2027-01-01T12:60:00Z',
      '2027-01-01T12:00:60Z',
      '2027-01-01T12:00:00+24:00',
      '2027-01-01T12:00:00+05:60',
    ]) {
      expect(
        reasonOf(() => checkLicense(signed(payload({ endDate })), NOW)),
        endDate,
      ).to.equal('MALFORMED');
    }
    for (const endDate of [
      '2028-02-29T12:00:00Z',
      '2027-12-31T23:59:59.999Z',
      '2027-01-31T00:00:00+05:30',
      '2027-06-30T18:00:00-07:00',
    ]) {
      expect(
        reasonOf(() => checkLicense(signed(payload({ endDate })), NOW)),
        endDate,
      ).to.equal('accepted');
    }
  });

  it('breaks a tie on issuedAt by license id code units, whatever the locale', () => {
    const issuedAt = iso(-DAY_MS);
    const upper = checkLicense(
      signed(payload({ licenseId: 'lic_A', seats: 10, issuedAt })),
      NOW,
    );
    const lower = checkLicense(
      signed(payload({ licenseId: 'lic_a', seats: 20, issuedAt })),
      NOW,
    );
    // 'lic_a' > 'lic_A' by code unit, so it wins in either order; localeCompare would differ by LANG.
    for (const order of [
      [upper, lower],
      [lower, upper],
    ]) {
      expect(evaluateLicenses(order, NOW).effective?.licenseId).to.equal(
        'lic_a',
      );
    }
  });

  it('never falls back to a free key from before the first purchase', () => {
    const key = (over: Partial<LicensePayload>) =>
      checkLicense(signed(payload(over)), NOW, { purpose: 'stored' });
    const at = (days: number) => new Date(NOW.getTime() + days * DAY_MS);
    const development = key({
      licenseId: 'lic_dev',
      type: 'development',
      seats: 10,
      notForProduction: true,
      endDate: iso(180 * DAY_MS),
      issuedAt: iso(-DAY_MS),
    });
    const bought = key({
      licenseId: 'lic_bought',
      startDate: iso(0),
      issuedAt: iso(0),
      endDate: iso(30 * DAY_MS),
    });
    const both = [development, bought];
    expect(evaluateLicenses(both, at(-0.5)).effective).to.equal(development);
    expect(evaluateLicenses(both, at(1)).effective).to.equal(bought);
    // The renewal was not paid: the bought key is in its grace, then ended.
    const grace = evaluateLicenses(both, at(31));
    expect([grace.status, grace.effective]).to.deep.equal(['grace', bought]);
    const ended = evaluateLicenses(both, at(60));
    expect([ended.status, ended.latest]).to.deep.equal(['expired', bought]);
    // A trial given later, to win the customer back, counts.
    const trial = key({
      licenseId: 'lic_back',
      type: 'trial',
      startDate: iso(50 * DAY_MS),
      issuedAt: iso(0.001 * DAY_MS),
      endDate: iso(64 * DAY_MS),
    });
    expect(evaluateLicenses([...both, trial], at(60)).effective).to.equal(
      trial,
    );
  });

  it('tells a license never in force from another record with the same id', () => {
    const older = checkLicense(
      signed(
        payload({
          licenseId: 'lic_dup',
          seats: 10,
          issuedAt: iso(-2 * DAY_MS),
        }),
      ),
      NOW,
    );
    const newer = checkLicense(
      signed(
        payload({ licenseId: 'lic_dup', seats: 20, issuedAt: iso(-DAY_MS) }),
      ),
      NOW,
    );
    // The newer record wins every moment of the same term, so the older one is never in force.
    expect(neverInForce(older, [newer], NOW)).to.equal(true);
    expect(neverInForce(newer, [older], NOW)).to.equal(false);
  });

  it('refuses a file signed with a key this build does not trust', () => {
    const stranger = generateKeyPairSync('ed25519').privateKey;
    expect(
      reasonOf(() => checkLicense(signed(payload(), stranger), NOW)),
    ).to.equal('BAD_SIGNATURE');
  });

  it('refuses a file whose content changed after it was signed', () => {
    const file = signed(payload());
    const tampered = { ...file, license: { ...file.license, seats: 5000 } };
    expect(reasonOf(() => checkLicense(tampered, NOW))).to.equal(
      'BAD_SIGNATURE',
    );
  });

  it('verifies with Ed25519 only, whatever key it is handed', () => {
    // Node's verify with no algorithm would accept RSA, ECDSA and Ed448 signatures under their own keys.
    const pairs = {
      // 1024 bits: a longer RSA signature is refused for its length before it is checked.
      rsa: generateKeyPairSync('rsa', { modulusLength: 1024 }),
      ec: generateKeyPairSync('ec', { namedCurve: 'P-256' }),
      ed448: generateKeyPairSync('ed448'),
    };
    for (const [type, pair] of Object.entries(pairs)) {
      const restore = useLicenseKeysForTesting([
        pair.publicKey.export({ format: 'pem', type: 'spki' }),
      ]);
      try {
        expect(
          reasonOf(() => checkLicense(signed(payload(), pair.privateKey), NOW)),
          type,
        ).to.equal('BAD_SIGNATURE');
      } finally {
        restore();
      }
    }
  });

  it('trusts no key that is not Ed25519, built in or from env', () => {
    const rsa = generateKeyPairSync('rsa', {
      modulusLength: 2048,
    }).publicKey.export({ format: 'pem', type: 'spki' }) as string;
    const builtIn = resolveLicenseKeys({}, [rsa], false);
    expect(builtIn.keys).to.have.length(0);
    expect(builtIn.problems.join(' ')).to.include('not an Ed25519 public key');
    expect(
      resolveLicenseKeys({ [LICENSE_PUBLIC_KEY_ENV]: rsa }, [], true).keys,
    ).to.have.length(0);
  });

  it('takes no algorithm from the file itself', () => {
    const file = signed(payload());
    for (const extra of [{ alg: 'none' }, { algorithm: 'RS256' }]) {
      expect(reasonOf(() => checkLicense({ ...file, ...extra }, NOW))).to.equal(
        'MALFORMED',
      );
    }
  });

  it('refuses every file when no key is trusted', () => {
    const file = signed(payload());
    const restore = useLicenseKeysForTesting([]);
    try {
      expect(reasonOf(() => checkLicense(file, NOW))).to.equal(
        'NO_TRUSTED_KEY',
      );
    } finally {
      restore();
    }
  });

  it('refuses to install an ended license but still reads a stored one', () => {
    const ended = signed(
      payload({ startDate: iso(-60 * DAY_MS), endDate: iso(-10 * DAY_MS) }),
    );
    expect(reasonOf(() => checkLicense(ended, NOW))).to.equal('EXPIRED');
    expect(checkLicense(ended, NOW, { purpose: 'stored' }).licenseId).to.equal(
      'lic_core_test',
    );
  });

  it('keeps a license in force through its grace days and ends it after them', () => {
    const verified = checkLicense(signed(payload({ graceDays: 2 })), NOW);
    const afterEnd = (days: number): Date =>
      new Date(verified.endDate.getTime() + days * DAY_MS);

    const inGrace = evaluateLicenses([verified], afterEnd(1));
    expect(inGrace.status).to.equal('grace');
    expect(inGrace.effective?.licenseId).to.equal('lic_core_test');

    const pastGrace = evaluateLicenses([verified], afterEnd(3));
    expect(pastGrace.status).to.equal('expired');
    expect(pastGrace.effective).to.equal(null);
    expect(pastGrace.latest?.licenseId).to.equal('lic_core_test');
  });

  it('accepts 90 grace days, keeping the license in force through day 90 after its end, and refuses 91', () => {
    expect(MAX_GRACE_DAYS).to.be.at.least(90);
    const verified = checkLicense(signed(payload({ graceDays: 90 })), NOW);
    expect(verified.graceDays).to.equal(90);
    const afterEnd = (days: number): Date =>
      new Date(verified.endDate.getTime() + days * DAY_MS);
    expect(evaluateLicenses([verified], afterEnd(89)).status).to.equal('grace');
    expect(evaluateLicenses([verified], afterEnd(90.5)).status).to.equal(
      'expired',
    );
    expect(
      reasonOf(() =>
        checkLicense(signed(payload({ graceDays: MAX_GRACE_DAYS + 1 })), NOW),
      ),
    ).to.equal('MALFORMED');
  });

  it('does not let a clock set back move license time back', () => {
    const lastCheck = { at: NOW, clock: NOW };
    const setBack = new Date(NOW.getTime() - 2 * CLOCK_ROLLBACK_TOLERANCE_MS);
    expect(licenseTime(setBack, lastCheck, []).getTime()).to.equal(
      NOW.getTime(),
    );
    // Time the process measured since the last check still counts.
    expect(licenseTime(setBack, lastCheck, [], 5 * 60_000).getTime()).to.equal(
      NOW.getTime() + 5 * 60_000,
    );
  });

  it('counts on by measured time alone once the clock is set back, when the process measured it', () => {
    const HOUR_MS = 60 * 60 * 1000;
    const mark = { at: new Date(NOW.getTime() + 48 * HOUR_MS), clock: NOW };
    const wall = new Date(NOW.getTime() + 46 * HOUR_MS);
    expect(licenseTime(wall, mark, [], 1000).getTime()).to.equal(
      NOW.getTime() + 48 * HOUR_MS + 1000,
    );
    // After a restart nothing was measured: the wall clock's lead over the mark's reading is all there is.
    expect(licenseTime(wall, mark, [], null).getTime()).to.equal(
      NOW.getTime() + 94 * HOUR_MS,
    );
  });

  it('runs a license only at the web address it names', () => {
    const license = payload();
    expect(
      licenseAddressProblem(license, { [PUBLIC_URL_ENV]: ADDRESS }),
    ).to.equal(null);
    expect(
      licenseAddressProblem(license, {
        [PUBLIC_URL_ENV]: 'https://elsewhere.test',
      })?.reason,
    ).to.equal('WRONG_ADDRESS');
    expect(
      licenseAddressProblem(
        { type: 'pro', url: undefined },
        { [PUBLIC_URL_ENV]: ADDRESS },
      )?.reason,
    ).to.equal('ADDRESS_REQUIRED');
  });

  it('keeps a field it does not know, and the signature covers it', () => {
    const file = signed(payload({ addedLater: ['some-value'] }));
    expect(checkLicense(file, NOW).payload.addedLater).to.deep.equal([
      'some-value',
    ]);
    const withoutIt = { ...file.license };
    delete withoutIt.addedLater;
    expect(
      reasonOf(() => checkLicense({ ...file, license: withoutIt }, NOW)),
    ).to.equal('BAD_SIGNATURE');
  });

  it('refuses a file carrying a `__proto__` field the signature does not cover', () => {
    const text = JSON.stringify(signed(payload())).replace(
      '"license":{',
      '"license":{"__proto__":{"x":1},',
    );
    expect(text).to.include('__proto__');
    expect(reasonOf(() => checkLicense(JSON.parse(text), NOW))).to.equal(
      'MALFORMED',
    );
  });

  it('hands back exactly the value the signature was checked over', () => {
    const file = signed(payload({ addedLater: { nested: [1, 'two'] } }));
    const verified = checkLicense(JSON.parse(JSON.stringify(file)), NOW);
    expect(verified.payload).to.deep.equal(file.license);
    expect(Object.getPrototypeOf(verified.payload)).to.equal(Object.prototype);
    expect(
      sign(null, licenseSigningInput(verified.payload), privateKey).toString(
        'base64url',
      ),
    ).to.equal(file.signature);
  });

  it('trusts only the built-in keys when the build has any, whatever env says', () => {
    const pem = (): string =>
      generateKeyPairSync('ed25519').publicKey.export({
        format: 'pem',
        type: 'spki',
      });
    const env = { [LICENSE_PUBLIC_KEY_ENV]: pem() };

    const fromEnv = resolveLicenseKeys(env, [], true);
    expect(fromEnv.source).to.equal('env');
    expect(fromEnv.keys).to.have.length(1);

    const builtIn = resolveLicenseKeys(env, [pem()], true);
    expect(builtIn.source).to.equal('built-in');
    expect(builtIn.keys).to.have.length(1);
    expect(builtIn.problems.join(' ')).to.include('is ignored');

    expect(resolveLicenseKeys(env, [], false).keys).to.have.length(0);
  });
});
