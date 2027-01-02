// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

import 'reflect-metadata';
import { expect } from 'chai';
import { generateKeyPairSync, sign, type KeyObject } from 'crypto';
import express from 'express';
import { readFileSync } from 'fs';
import { Container } from 'inversify';
import type { AddressInfo } from 'net';
import { join } from 'path';
import sinon from 'sinon';
import { PUBLIC_URL_ENV } from '../../../../src/ee/modules/license/license-binding';
import {
  createLicenseRouter,
  defaultStore,
  encryptedLicenseStore,
  setLicenseStore,
} from '../../../../src/ee/modules/license/license-boot';
import {
  checkLicense,
  LicenseError,
  licenseSigningInput,
} from '../../../../src/ee/modules/license/license-codec';
import { useLicenseKeysForTesting } from '../../../../src/ee/modules/license/license-keys';
import {
  DEFAULT_GRACE_DAYS,
  DEVELOPMENT_SEATS,
  grantedFeatures,
  licenseGrants,
  SSO_FEATURE,
  PERMISSION_SYNC_FEATURE,
  SEAT_WARNING_DAYS,
  UPGRADE_GRACE_DAYS,
} from '../../../../src/ee/modules/license/license-policy';
import {
  AFFECTED_REPORT_SKEW_MS,
  byServerClock,
  CLOCK_KEY,
  featureLicensed,
  INSTALL_AFFECTED_KEY,
  installId,
  installLicense,
  LICENSE_FILES_KEY,
  licenseClockLead,
  licenseNow,
  licenseStatus,
  PERMISSION_SYNC_LICENCE_KEY,
  publishPermissionSync,
  SEAT_LIMIT_KEY,
  setInstallId,
  useRunningClockForTesting,
  UPGRADE_KEY,
  type LicenseStore,
  type UpgradeRecord,
  type PermissionSyncAnswer,
} from '../../../../src/ee/modules/license/license.service';
import { checkSeats } from '../../../../src/ee/modules/license/license-seats';
import {
  LICENSE_FORMAT,
  type LicensePayload,
  type SignedLicense,
} from '../../../../src/ee/modules/license/license.types';
import { EncryptionService } from '../../../../src/libs/encryptor/encryptor';
import { BaseError } from '../../../../src/libs/errors/base.error';
import { setIdentityPort } from '../../../../src/libs/repositories/identity';
import { xssSanitizationMiddleware } from '../../../../src/libs/middlewares/xss-sanitization.middleware';
import * as userAdminService from '../../../../src/modules/user_management/services/user-admin.service';

const DAY_MS = 24 * 60 * 60 * 1000;
const NOW = new Date('2026-11-20T12:00:00.000Z');
const END = new Date(NOW.getTime() + 30 * DAY_MS);
const GRACE_END = new Date(END.getTime() + DEFAULT_GRACE_DAYS * DAY_MS);
const ADDRESS = 'https://pipeshub.license.test';
const at = (date: Date, offsetMs = 0): Date =>
  new Date(date.getTime() + offsetMs);

const payload = (overrides: Partial<LicensePayload> = {}): LicensePayload => ({
  version: 1,
  licenseId: 'lic_check_test',
  licensee: 'Example Org',
  type: 'pro',
  seats: 100,
  startDate: at(NOW, -DAY_MS).toISOString(),
  endDate: END.toISOString(),
  issuedAt: at(NOW, -DAY_MS).toISOString(),
  url: ADDRESS,
  ...overrides,
});

/** A configuration store in memory that keeps values as JSON text, like the real one. */
class MemoryStore implements LicenseStore {
  data = new Map<string, string>();
  writes: string[] = [];
  async read(key: string): Promise<unknown> {
    const value = this.data.get(key);
    return value === undefined ? null : JSON.parse(value);
  }
  async write(key: string, value: unknown): Promise<void> {
    this.writes.push(key);
    this.data.set(key, JSON.stringify(value));
  }
  answer(): unknown {
    return this.data.has(PERMISSION_SYNC_LICENCE_KEY)
      ? JSON.parse(this.data.get(PERMISSION_SYNC_LICENCE_KEY)!)
      : undefined;
  }
}

/** An install that used no paid features at the upgrade: the licenses alone decide. */
const noUpgradeGrace = (store: MemoryStore): void => {
  store.data.set(
    UPGRADE_KEY,
    JSON.stringify({ upgradedAt: at(NOW, -DAY_MS).toISOString(), affected: false }),
  );
};

const reasonOf = async (run: () => Promise<unknown>): Promise<string> => {
  try {
    await run();
  } catch (error) {
    if (error instanceof LicenseError) return error.reason;
    return (error as Error).constructor.name;
  }
  return 'accepted';
};

/** A key-value store in memory with the compare-and-set the licence store needs. */
const memoryKv = (kv: Map<string, string>) => ({
  get: async <T>(key: string) => (kv.get(key) ?? null) as T | null,
  set: async (key: string, value: unknown) => {
    kv.set(key, value as string);
  },
  compareAndSet: async <T>(key: string, expected: T | null, next: T) => {
    if ((kv.get(key) ?? null) !== expected) return false;
    kv.set(key, next as string);
    return true;
  },
});

const reasonOfSync = (run: () => unknown): string => {
  try {
    run();
  } catch (error) {
    if (error instanceof LicenseError) return error.reason;
    throw error;
  }
  return 'accepted';
};

// Four parameters, or Express does not treat it as the error handler.
// eslint-disable-next-line @typescript-eslint/no-unused-vars
const sendError: express.ErrorRequestHandler = (err, _req, res, _next) => {
  res
    .status(err instanceof BaseError ? err.statusCode : 500)
    .json({ code: (err as BaseError).code, error: (err as Error).message });
};

describe('license check: features, install and the permission sync answer', () => {
  // Keys are made for this run: no real key is ever in a test.
  let privateKey: KeyObject;
  let restoreKeys: () => void;
  let previousAddress: string | undefined;
  let store: MemoryStore;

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

  const publishAt = (when: Date) => publishPermissionSync(store, () => when);

  before(() => {
    const pair = generateKeyPairSync('ed25519');
    privateKey = pair.privateKey;
    restoreKeys = useLicenseKeysForTesting([
      pair.publicKey.export({ format: 'pem', type: 'spki' }),
    ]);
    previousAddress = process.env[PUBLIC_URL_ENV];
    process.env[PUBLIC_URL_ENV] = ADDRESS;
  });

  after(() => {
    restoreKeys();
    if (previousAddress === undefined) delete process.env[PUBLIC_URL_ENV];
    else process.env[PUBLIC_URL_ENV] = previousAddress;
  });

  // Outside 'the clock mark', time passes as each check's wall clock says (the real running clock would add the
  // milliseconds a test takes to licence time); 'the clock mark' moves its own running clock.
  let restoreRunningClock: () => void;

  beforeEach(() => {
    store = new MemoryStore();
    noUpgradeGrace(store);
    restoreRunningClock = useRunningClockForTesting((wall) => wall.getTime());
  });

  afterEach(() => restoreRunningClock());

  describe('features (K2)', () => {
    it('keeps a features list under the signature', () => {
      const verified = checkLicense(
        signed(payload({ features: ['permissionSync', 'laterFeature'] })),
        NOW,
      );
      expect(verified.payload.features).to.deep.equal([
        'permissionSync',
        'laterFeature',
      ]);
      const file = signed(payload({ features: ['laterFeature'] }));
      const widened = {
        ...file,
        license: { ...file.license, features: ['permissionSync'] },
      };
      expect(() => checkLicense(widened, NOW)).to.throw(LicenseError);
    });

    it('still accepts a license issued before the field existed', () => {
      expect(checkLicense(signed(payload()), NOW).payload.features).to.equal(
        undefined,
      );
    });

    it('refuses a features value that is not a list of names', () => {
      for (const features of ['permissionSync', [''], ['two words'], [1]]) {
        const file = signed(payload({ features: features as never }));
        expect(() => checkLicense(file, NOW)).to.throw(LicenseError);
      }
    });

    it("grants the plan's features to a key without a list, and exactly its list otherwise", () => {
      for (const type of ['trial', 'pro', 'development']) {
        // The plan decides for a key that names nothing, SSO among its features.
        expect(licenseGrants({ type }, PERMISSION_SYNC_FEATURE)).to.equal(true);
        expect(licenseGrants({ type }, SSO_FEATURE)).to.equal(true);
      }
      // A special deal names its own: it can add a feature or leave one out.
      expect(licenseGrants({ type: 'pro', features: ['permissionSync'] }, SSO_FEATURE)).to.equal(false);
      expect(licenseGrants({ type: 'pro', features: [] }, PERMISSION_SYNC_FEATURE)).to.equal(false);
      expect(licenseGrants({ type: 'pro' }, 'laterFeature')).to.equal(false);
      expect(
        licenseGrants({ type: 'pro', features: ['sso', 'laterFeature'] }, 'laterFeature'),
      ).to.equal(true);
      expect(grantedFeatures({ type: 'pro' })).to.deep.equal([PERMISSION_SYNC_FEATURE, SSO_FEATURE, 'liveUpdates', 'dashboardSharing']);
      expect(licenseGrants({ type: 'other' }, PERMISSION_SYNC_FEATURE)).to.equal(false);
    });
  });

  describe('the permission sync answer (C1, C3)', () => {
    it('denies sync when no key was ever installed, and says nothing before the first check', async () => {
      expect((await licenseStatus(new MemoryStore(), NOW)).permissionSync).to.equal(null);
      const denied = { allowed: false, until: null, status: 'none' };
      expect(await publishAt(NOW)).to.deep.equal(denied);
      expect(store.answer()).to.deep.equal(denied);
      const status = await licenseStatus(store, NOW);
      expect(status).to.deep.include({
        status: 'none',
        license: null,
        permissionSync: denied,
        hadDevelopmentKey: false,
        hadPurchasedKey: false,
      });
    });

    it('remembers a development key once installed: not yet started, or ended behind a later purchase', async () => {
      const development = (overrides: Partial<LicensePayload>) =>
        signed(payload({ licenseId: 'lic_dev', type: 'development', seats: 10, ...overrides }));
      await installLicense(
        store,
        development({ startDate: at(NOW, DAY_MS).toISOString() }),
        NOW,
      );
      expect(await licenseStatus(store, NOW)).to.deep.include({
        license: null,
        hadDevelopmentKey: true,
      });

      const later = new MemoryStore();
      const bought = at(END, 40 * DAY_MS);
      await installLicense(later, development({}), NOW);
      await installLicense(
        later,
        signed(
          payload({
            licenseId: 'lic_pro',
            startDate: at(bought, -DAY_MS).toISOString(),
            endDate: at(bought, 30 * DAY_MS).toISOString(),
          }),
        ),
        bought,
      );
      const lapsed = await licenseStatus(later, at(bought, 200 * DAY_MS));
      expect(lapsed.status).to.equal('expired');
      expect(lapsed.license?.type).to.equal('pro');
      expect(lapsed.hadDevelopmentKey).to.equal(true);
      expect(lapsed.hadPurchasedKey).to.equal(true);

      const purchaseOnly = new MemoryStore();
      await installLicense(purchaseOnly, signed(payload()), NOW);
      expect(await licenseStatus(purchaseOnly, NOW)).to.deep.include({
        hadDevelopmentKey: false,
        hadPurchasedKey: true,
      });
    });

    it('denies sync until a key that has not started yet starts', async () => {
      await installLicense(
        store,
        signed(
          payload({
            startDate: at(NOW, DAY_MS).toISOString(),
            endDate: at(NOW, 40 * DAY_MS).toISOString(),
          }),
        ),
        NOW,
      );
      expect(store.answer()).to.deep.include({ allowed: false });
      expect((await licenseStatus(store, NOW)).status).to.equal('pending');
      // Once it starts, it decides.
      expect(await publishAt(at(NOW, DAY_MS))).to.deep.include({
        allowed: true,
      });
    });

    it('denies sync once the license in force stops verifying, though a renewal dated ahead still does', async () => {
      await installLicense(store, signed(payload()), NOW);
      expect(store.answer()).to.deep.include({ allowed: true });
      const otherAddress = 'https://other.license.test';
      process.env[PUBLIC_URL_ENV] = otherAddress;
      try {
        // The renewal names the new address, so the license in force no longer verifies here.
        await installLicense(
          store,
          signed(
            payload({
              licenseId: 'lic_renewal',
              url: otherAddress,
              startDate: at(NOW, DAY_MS).toISOString(),
              endDate: at(NOW, 40 * DAY_MS).toISOString(),
            }),
          ),
          NOW,
        );
        expect((await licenseStatus(store, NOW)).status).to.equal('pending');
        expect(await publishAt(NOW)).to.deep.equal({
          allowed: false,
          until: null,
          status: 'pending',
        });
      } finally {
        process.env[PUBLIC_URL_ENV] = ADDRESS;
      }
    });

    it('denies sync when the license that stopped verifying is replaced, under its id, by one dated ahead', async () => {
      await installLicense(store, signed(payload()), NOW);
      expect(store.answer()).to.deep.include({ allowed: true });
      const otherAddress = 'https://other.license.test';
      process.env[PUBLIC_URL_ENV] = otherAddress;
      try {
        await installLicense(
          store,
          signed(
            payload({
              url: otherAddress,
              startDate: at(NOW, DAY_MS).toISOString(),
              endDate: at(NOW, 40 * DAY_MS).toISOString(),
            }),
          ),
          NOW,
        );
        const denied = { allowed: false, until: null, status: 'pending' };
        expect(store.answer()).to.deep.equal(denied);
        expect((await licenseStatus(store, NOW)).permissionSync).to.deep.equal(
          denied,
        );
      } finally {
        process.env[PUBLIC_URL_ENV] = ADDRESS;
      }
    });

    it('allows sync with a valid key, through grace, and stops at the end of grace', async () => {
      const result = await installLicense(store, signed(payload()), NOW);
      expect(result).to.deep.include({
        installed: true,
        alreadyInstalled: false,
      });
      const allowed = {
        allowed: true,
        until: GRACE_END.toISOString(),
      };
      // Exactly the fields the connectors read, and nothing secret.
      expect(store.answer()).to.deep.equal({ ...allowed, status: 'active' });

      expect(await publishAt(at(END, -1))).to.deep.equal({
        ...allowed,
        status: 'expiring',
      });
      expect(await publishAt(END)).to.deep.equal({
        ...allowed,
        status: 'grace',
      });
      const inGrace = await licenseStatus(store, at(END, DAY_MS));
      expect(inGrace.status).to.equal('grace');
      expect(inGrace.license?.graceEndsAt).to.equal(GRACE_END.toISOString());
      expect(await publishAt(at(GRACE_END, -1))).to.deep.equal({
        ...allowed,
        status: 'grace',
      });

      const lapsed = { allowed: false, until: null, status: 'expired' };
      expect(await publishAt(GRACE_END)).to.deep.equal(lapsed);
      expect(store.answer()).to.deep.equal(lapsed);
      expect(
        (await licenseStatus(store, GRACE_END)).license?.licenseId,
      ).to.equal('lic_check_test');
    });

    it('allows sync again when a new key is entered after a lapse', async () => {
      await installLicense(store, signed(payload()), NOW);
      const lapse = at(GRACE_END, DAY_MS);
      expect(await publishAt(lapse)).to.deep.include({ allowed: false });
      const renewal = payload({
        licenseId: 'lic_check_renewal',
        startDate: lapse.toISOString(),
        endDate: at(lapse, 365 * DAY_MS).toISOString(),
        issuedAt: lapse.toISOString(),
      });
      await installLicense(store, signed(renewal), lapse);
      expect(store.answer()).to.deep.include({
        allowed: true,
        status: 'active',
      });
    });

    it('does not allow sync under a license whose features leave it out', async () => {
      await installLicense(store, signed(payload({ features: [] })), NOW);
      expect(store.answer()).to.deep.equal({
        allowed: false,
        until: null,
        status: 'active',
      });
    });

    it('stops allowing sync when the installed file no longer verifies here', async () => {
      await installLicense(store, signed(payload()), NOW);
      const restore = useLicenseKeysForTesting([
        generateKeyPairSync('ed25519').publicKey.export({
          format: 'pem',
          type: 'spki',
        }),
      ]);
      try {
        expect(await publishAt(NOW)).to.deep.include({ allowed: false });
        expect((await licenseStatus(store, NOW)).ignored).to.equal(1);
      } finally {
        restore();
      }
    });

    it('writes the answer only when it changes', async () => {
      await installLicense(store, signed(payload()), NOW);
      // The clock mark moves on every pass; the answer must not be rewritten.
      const answerWrites = () =>
        store.writes.filter((key) => key === PERMISSION_SYNC_LICENCE_KEY)
          .length;
      const before = answerWrites();
      await publishAt(at(NOW, 1000));
      await publishAt(at(NOW, 2000));
      expect(answerWrites()).to.equal(before);
    });
  });

  describe('installing a key', () => {
    it('keeps both of two installs started at the same moment', async () => {
      // A store that yields between each read and write, so the two installs interleave.
      const slow = new MemoryStore();
      const read = slow.read.bind(slow);
      slow.read = async (key: string) => {
        const value = await read(key);
        await new Promise((resolve) => setTimeout(resolve, 5));
        return value;
      };
      const renewal = signed(
        payload({
          licenseId: 'lic_check_renewal',
          issuedAt: NOW.toISOString(),
          startDate: END.toISOString(),
          endDate: at(END, 30 * DAY_MS).toISOString(),
        }),
      );
      await Promise.all([
        installLicense(slow, signed(payload()), NOW),
        installLicense(slow, renewal, NOW),
      ]);
      const stored = (await slow.read(LICENSE_FILES_KEY)) as {
        licenses: SignedLicense[];
      };
      expect(
        stored.licenses.map((file) => file.license.licenseId),
      ).to.have.members([payload().licenseId, 'lic_check_renewal']);
    });

    it('reports a file installed twice as already installed', async () => {
      const file = signed(payload());
      await installLicense(store, file, NOW);
      expect(await installLicense(store, file, NOW)).to.deep.include({
        installed: false,
        alreadyInstalled: true,
      });
    });

    it('replaces the license in force with a newer one', async () => {
      await installLicense(store, signed(payload({ seats: 10 })), NOW);
      await installLicense(
        store,
        signed(
          payload({
            licenseId: 'lic_check_upgrade',
            seats: 50,
            issuedAt: NOW.toISOString(),
          }),
        ),
        NOW,
      );
      const status = await licenseStatus(store, NOW);
      expect(status.license).to.deep.include({
        licenseId: 'lic_check_upgrade',
        seats: 50,
      });
    });

    it('refuses a bad file, a different file under an installed ID, an ended one and one for another address', async () => {
      await installLicense(store, signed(payload()), NOW);
      expect(
        await reasonOf(() => installLicense(store, { nope: 1 }, NOW)),
      ).to.equal('MALFORMED');
      expect(
        await reasonOf(() =>
          installLicense(store, signed(payload({ seats: 7 })), NOW),
        ),
      ).to.equal('ConflictError');
      expect(
        await reasonOf(() =>
          installLicense(
            store,
            signed(
              payload({
                licenseId: 'lic_check_ended',
                endDate: at(NOW, -1).toISOString(),
                startDate: at(NOW, -2 * DAY_MS).toISOString(),
                issuedAt: at(NOW, -2 * DAY_MS).toISOString(),
              }),
            ),
            NOW,
          ),
        ),
      ).to.equal('EXPIRED');
      expect(
        await reasonOf(() =>
          installLicense(
            store,
            signed(
              payload({ licenseId: 'lic_other', url: 'https://other.test' }),
            ),
            NOW,
          ),
        ),
      ).to.equal('WRONG_ADDRESS');
      const tampered = signed(payload({ licenseId: 'lic_tampered' }));
      tampered.license = { ...tampered.license, seats: 5000 };
      expect(
        await reasonOf(() => installLicense(store, tampered, NOW)),
      ).to.equal('BAD_SIGNATURE');
      // Nothing refused was stored.
      const files = (await store.read(LICENSE_FILES_KEY)) as {
        licenses: SignedLicense[];
      };
      expect(
        files.licenses.map((file) => file.license.licenseId),
      ).to.deep.equal(['lic_check_test']);
    });
  });

  describe('the install ID (billing-issued keys)', () => {
    const HERE = '0b6f3a52-6c1e-4d8a-9f2b-3e7c1d5a4b90';
    const ELSEWHERE = '7d2e9c14-1a3b-4c5d-8e6f-a0b1c2d3e4f5';
    const bound = (id: string, overrides: Partial<LicensePayload> = {}) => {
      const license = payload({ licenseId: 'lic_bound', installId: id, ...overrides });
      if (license.url === undefined) delete license.url;
      return signed(license);
    };

    it('stores the install ID and refuses anything that is not a lowercase UUID', async () => {
      expect(await installId(store)).to.equal(null);
      await setInstallId(store, HERE);
      expect(await installId(store)).to.equal(HERE);
      for (const bad of [HERE.toUpperCase(), 'install-1', '']) {
        expect(
          await reasonOf(() => setInstallId(store, bad)),
        ).to.equal('TypeError');
      }
      expect(await installId(store)).to.equal(HERE);
    });

    it('refuses a key whose installId is not a lowercase UUID', () => {
      expect(
        reasonOfSync(() => checkLicense(bound(HERE.toUpperCase()), NOW)),
      ).to.equal('MALFORMED');
    });

    it('runs a bound key only on the install it names, whatever its address', async () => {
      // No address at all, and one that is not this server's: neither is checked for a bound key.
      const noUrl = bound(HERE, { url: undefined });
      expect(
        await reasonOf(() => installLicense(store, noUrl, NOW)),
      ).to.equal('WRONG_INSTALL');
      await setInstallId(store, ELSEWHERE);
      expect(
        await reasonOf(() => installLicense(store, noUrl, NOW)),
      ).to.equal('WRONG_INSTALL');

      await setInstallId(store, HERE);
      expect(await reasonOf(() => installLicense(store, noUrl, NOW))).to.equal(
        'accepted',
      );
      expect(
        await reasonOf(() =>
          installLicense(
            store,
            bound(HERE, { licenseId: 'lic_bound_2', url: 'https://other.test' }),
            NOW,
          ),
        ),
      ).to.equal('accepted');
      expect((await licenseStatus(store, NOW)).status).to.equal('active');

      // Moved to another install, the stored keys stop counting.
      await setInstallId(store, ELSEWHERE);
      const moved = await licenseStatus(store, NOW);
      expect(moved.status).to.equal('none');
      expect(moved.ignored).to.equal(2);
    });

    it('keeps the address rule for a key without an installId', async () => {
      await setInstallId(store, HERE);
      const unbound = payload({ licenseId: 'lic_unbound' });
      delete unbound.url;
      expect(
        await reasonOf(() => installLicense(store, signed(unbound), NOW)),
      ).to.equal('ADDRESS_REQUIRED');
      expect(
        await reasonOf(() =>
          installLicense(
            store,
            signed(payload({ licenseId: 'lic_unbound', url: 'https://other.test' })),
            NOW,
          ),
        ),
      ).to.equal('WRONG_ADDRESS');
    });
  });

  describe('the clock mark', () => {
    const HOUR_MS = 60 * 60 * 1000;
    // The process's running clock, which setting the system clock does not move.
    let running = 0;
    let restoreRunning: () => void;
    const restart = () => {
      restoreRunning();
      restoreRunning = useRunningClockForTesting(() => running);
    };

    beforeEach(() => {
      running = 0;
      restoreRunning = useRunningClockForTesting(() => running);
    });

    // The key is installed at NOW with the running clock at 0: this process has really run from then until `when`.
    const runUntil = (when: Date) => {
      running = when.getTime() - NOW.getTime();
    };

    afterEach(() => restoreRunning());

    it('keeps a key that ended an hour ago ended when the clock is set back a month', async () => {
      await installLicense(store, signed(payload()), NOW);
      runUntil(at(GRACE_END, HOUR_MS));
      expect(await publishAt(at(GRACE_END, HOUR_MS))).to.deep.include({
        allowed: false,
      });
      running += 5 * 60 * 1000;
      const setBack = at(GRACE_END, HOUR_MS - 30 * DAY_MS);
      expect(await publishAt(setBack)).to.deep.include({ allowed: false });
      expect(await featureLicensed(store, SSO_FEATURE, setBack)).to.equal(
        false,
      );
      expect((await licenseStatus(store, setBack)).status).to.equal('expired');
    });

    for (const [how, offsetMs] of [
      ['reset to the same time before every check', 0],
      ['held back two hours', -2 * HOUR_MS],
    ] as const) {
      it(`moves time on while the clock is ${how}, so a live key ends on schedule`, async () => {
        await installLicense(store, signed(payload()), NOW);
        expect(await publishAt(NOW)).to.deep.include({ allowed: true });
        const heldBack = at(NOW, offsetMs);
        for (let day = 1; day <= 45; day += 1) {
          running = day * DAY_MS;
          await publishAt(heldBack);
          if (day === 32) {
            expect((await licenseStatus(store, heldBack)).status).to.equal(
              'grace',
            );
          }
        }
        expect(await publishAt(heldBack)).to.deep.include({ allowed: false });
        expect((await licenseStatus(store, heldBack)).status).to.equal(
          'expired',
        );
      });
    }

    it('counts only measured time once the clock is set back, never the wall clock moving forward again', async () => {
      // The mark ends up { at: T, clock: T - 48 h }: a check, then the clock set back two days before the next.
      const T = at(END, -DAY_MS);
      await installLicense(store, signed(payload()), NOW);
      runUntil(T);
      await publishAt(T);
      await publishAt(at(T, -48 * HOUR_MS));
      // The wall clock moves 46 h forward again, and one second really passed: the key still has a day to run.
      running += 1000;
      const view = await licenseStatus(store, at(T, -2 * HOUR_MS));
      expect(view.status).to.equal('expiring');
    });

    it('never moves licence time back within a process, though the clock read ahead first', async () => {
      await installLicense(store, signed(payload()), NOW);
      runUntil(at(END, -30 * 60 * 1000));
      await publishAt(at(END, -30 * 60 * 1000));
      expect((await licenseStatus(store, at(END, 30 * 60 * 1000))).status).to.equal(
        'grace',
      );
      // 70 minutes behind the mark: counted on from the mark, but never before the time already given out.
      expect(
        (await licenseStatus(store, at(END, -100 * 60 * 1000))).status,
      ).to.equal('grace');
    });

    it("keeps an ended key ended when another replica saves a mark from a clock set back within tolerance", async () => {
      await installLicense(store, signed(payload()), NOW);
      // This process saves a mark half an hour before grace ends, then measures two hours more: past grace.
      runUntil(at(GRACE_END, -30 * 60 * 1000));
      await publishAt(at(GRACE_END, -30 * 60 * 1000));
      running += 2 * HOUR_MS;
      const setBack = at(GRACE_END, -10 * 60 * 1000);
      expect((await licenseStatus(store, setBack)).status).to.equal('expired');
      // A replica started after the host clock was set back saves its wall time, ahead of the old mark.
      await store.write(CLOCK_KEY, {
        at: setBack.toISOString(),
        clock: setBack.toISOString(),
      });
      expect((await licenseStatus(store, setBack)).status).to.equal('expired');
      expect(await publishAt(setBack)).to.deep.include({ allowed: false });
      expect((await licenseStatus(store, setBack)).status).to.equal('expired');
    });

    it('counts the time spent saving the mark towards the next check', async () => {
      await installLicense(store, signed(payload()), NOW);
      const slow: LicenseStore = {
        read: (key) => store.read(key),
        write: (key, value) => store.write(key, value),
        async update(key, next) {
          if (key === CLOCK_KEY) running += 2 * 60 * 1000;
          const value = next(await store.read(key));
          if (value !== undefined) await store.write(key, value);
        },
      };
      const T = at(NOW, DAY_MS);
      runUntil(T);
      await publishPermissionSync(slow, () => T);
      running += 60 * 1000;
      // The clock set back past the tolerance: only measured time counts, and all three minutes of it.
      expect((await licenseNow(store, at(T, -2 * HOUR_MS))).toISOString()).to.equal(
        at(T, 3 * 60 * 1000).toISOString(),
      );
    });

    it('follows the clock again once the mark is removed, after a clock read far ahead', async () => {
      await installLicense(store, signed(payload()), NOW);
      // A process started while the clock read a year ahead saves that as the mark; the key looks ended.
      restart();
      await publishAt(at(NOW, 365 * DAY_MS));
      expect((await licenseStatus(store, NOW)).status).to.equal('expired');
      // The operator removes the mark; the next check at the real clock saves a mark from it.
      await store.write(CLOCK_KEY, null);
      await publishAt(NOW);
      expect((await licenseStatus(store, NOW)).status).to.equal('active');
      expect(await publishAt(NOW)).to.deep.include({ allowed: true });
    });

    for (const [how, aheadMs] of [
      ['45 days', 45 * DAY_MS],
      ['five years', 5 * 365 * DAY_MS],
    ] as const) {
      it(`keeps a key running when the clock reads ${how} ahead for one check while running`, async () => {
        await installLicense(store, signed(payload()), NOW);
        const T = at(NOW, DAY_MS);
        runUntil(T);
        expect(await publishAt(T)).to.deep.include({ allowed: true });
        running += 5 * 60 * 1000;
        expect(await publishAt(at(T, aheadMs))).to.deep.include({
          allowed: true,
        });
        // The clock is put right five minutes later: licence time moved on by what was measured, plus the tolerance.
        running += 5 * 60 * 1000;
        const fixed = at(T, 10 * 60 * 1000);
        expect((await licenseStatus(store, fixed)).status).to.equal('active');
        expect(await publishAt(fixed)).to.deep.include({ allowed: true });
        expect((await licenseNow(store, fixed)).toISOString()).to.equal(
          at(T, 10 * 60 * 1000 + HOUR_MS).toISOString(),
        );
      });
    }

    it('does not add the tolerance again at every check while the clock stays ahead', async () => {
      await installLicense(store, signed(payload()), NOW);
      const T = at(NOW, DAY_MS);
      runUntil(T);
      await publishAt(T);
      // A day of checks every five minutes with the clock 45 days ahead: one hour of slack in all, not one per check.
      for (let check = 1; check <= 288; check += 1) {
        running += 5 * 60 * 1000;
        await publishAt(at(T, 45 * DAY_MS + check * 5 * 60 * 1000));
      }
      expect((await licenseNow(store, at(T, DAY_MS))).toISOString()).to.equal(
        at(T, DAY_MS + HOUR_MS).toISOString(),
      );
      expect((await licenseStatus(store, at(T, DAY_MS))).status).to.equal(
        'active',
      );
    });

    it('follows a clock moved forward within the tolerance', async () => {
      await installLicense(store, signed(payload()), NOW);
      const T = at(NOW, DAY_MS);
      runUntil(T);
      await publishAt(T);
      running += 60 * 1000;
      const corrected = at(T, 40 * 60 * 1000);
      expect((await licenseNow(store, corrected)).toISOString()).to.equal(
        corrected.toISOString(),
      );
    });

    it("follows a later mark another replica saved, beyond this process's cap", async () => {
      await installLicense(store, signed(payload()), NOW);
      const T = at(NOW, DAY_MS);
      runUntil(T);
      await publishAt(T);
      // Another replica, never suspended, has seen two days more than this one measured.
      const theirs = at(T, 2 * DAY_MS).toISOString();
      await store.write(CLOCK_KEY, { at: theirs, clock: theirs });
      running += 60 * 1000;
      expect(
        (await licenseNow(store, at(T, 2 * DAY_MS))).toISOString(),
      ).to.equal(theirs);
      // This process saves a mark from there and measures on from it, with no tolerance added on top.
      await publishAt(at(T, 2 * DAY_MS));
      running += 60 * 1000;
      expect(
        (await licenseNow(store, at(T, 2 * DAY_MS + 60 * 1000))).toISOString(),
      ).to.equal(at(T, 2 * DAY_MS + 60 * 1000).toISOString());
      running += 60 * 1000;
      expect(
        (await licenseNow(store, at(T, 2 * DAY_MS + 3 * HOUR_MS))).toISOString(),
      ).to.equal(at(T, 2 * DAY_MS + 2 * 60 * 1000).toISOString());
    });

    it('lags by the time a suspended VM stood still, as its running clock stops', async () => {
      await installLicense(store, signed(payload()), NOW);
      const T = at(NOW, DAY_MS);
      runUntil(T);
      await publishAt(T);
      // Suspended for two days: the wall clock moved on, the running clock did not.
      const resumed = at(T, 2 * DAY_MS);
      expect((await licenseNow(store, resumed)).toISOString()).to.equal(
        at(T, HOUR_MS).toISOString(),
      );
    });

    it('keeps a later mark another replica saved between this check reading it and writing', async () => {
      const later = {
        at: at(NOW, HOUR_MS).toISOString(),
        clock: at(NOW, HOUR_MS).toISOString(),
      };
      let raced = false;
      const racing: LicenseStore = {
        read: (key) => store.read(key),
        write: (key, value) => store.write(key, value),
        async update(key, next) {
          if (!raced) {
            raced = true;
            await store.write(key, later);
          }
          const value = next(await store.read(key));
          if (value !== undefined) await store.write(key, value);
        },
      };
      await installLicense(store, signed(payload()), NOW);
      await publishPermissionSync(racing, () => NOW);
      expect(raced).to.equal(true);
      expect(await store.read(CLOCK_KEY)).to.deep.equal(later);
    });

    /** The shared store, where another replica's writes land just before this pass's first update of `key`. */
    const racingOn = (key: string, theirs: Record<string, unknown>) => {
      const raced = { done: false };
      const racing: LicenseStore = {
        read: (k) => store.read(k),
        write: (k, value) => store.write(k, value),
        async update(k, next) {
          if (k === key && !raced.done) {
            raced.done = true;
            for (const [theirKey, value] of Object.entries(theirs))
              await store.write(theirKey, value);
          }
          const value = next(await store.read(k));
          if (value !== undefined) await store.write(k, value);
        },
      };
      return { racing, raced };
    };

    it('decides from a later mark another replica saved first, and never writes an answer from its own older time', async () => {
      await installLicense(store, signed(payload()), NOW);
      const denied = { allowed: false, until: null, status: 'expired' };
      const later = at(GRACE_END, HOUR_MS).toISOString();
      const { racing, raced } = racingOn(CLOCK_KEY, {
        [CLOCK_KEY]: { at: later, clock: later },
        [PERMISSION_SYNC_LICENCE_KEY]: denied,
      });
      const answer = await publishPermissionSync(racing, () => NOW);
      expect(raced.done).to.equal(true);
      expect(answer).to.deep.include({ allowed: false });
      expect(store.answer()).to.deep.equal(denied);
    });

    it('does not overwrite an answer another replica wrote after this pass read it', async () => {
      await installLicense(store, signed(payload()), NOW);
      const theirs = {
        allowed: true,
        until: at(GRACE_END, 30 * DAY_MS).toISOString(),
        status: 'active',
      };
      const { racing, raced } = racingOn(PERMISSION_SYNC_LICENCE_KEY, {
        [PERMISSION_SYNC_LICENCE_KEY]: theirs,
      });
      // This pass decides "not allowed"; the other replica, holding a renewal this one has not read, wrote "allowed".
      runUntil(at(GRACE_END, HOUR_MS));
      await publishPermissionSync(racing, () => at(GRACE_END, HOUR_MS));
      expect(raced.done).to.equal(true);
      expect(store.answer()).to.deep.equal(theirs);
    });

    it('does not let a restart with the clock set back bring an ended key back', async () => {
      await installLicense(store, signed(payload()), NOW);
      runUntil(at(GRACE_END, HOUR_MS));
      await publishAt(at(GRACE_END, HOUR_MS));
      // Nothing survives a restart but the store; the running clock starts again.
      restart();
      const setBack = at(GRACE_END, -2 * HOUR_MS);
      expect(await featureLicensed(store, SSO_FEATURE, setBack)).to.equal(
        false,
      );
      expect((await licenseStatus(store, setBack)).status).to.equal('expired');
      expect(await publishAt(setBack)).to.deep.include({ allowed: false });
      expect(await publishAt(NOW)).to.deep.include({ allowed: false });
    });
  });

  it("the integration tests' licence verifies with the key their stacks trust, and turns on permission sync only", async () => {
    const repo = join(__dirname, '../../../../../../..');
    const file = JSON.parse(
      readFileSync(join(repo, 'integration-tests/helper/test_license.json'), 'utf8'),
    ) as SignedLicense;
    for (const graph of ['neo4j', 'arango']) {
      const compose = readFileSync(
        join(repo, `deployment/docker-compose/integration/docker-compose.integration.${graph}.yml`),
        'utf8',
      );
      const key = /PIPESHUB_LICENSE_PUBLIC_KEY:-([^}]+)\}/.exec(compose)?.[1];
      const restore = useLicenseKeysForTesting([
        `-----BEGIN PUBLIC KEY-----\n${String(key)}\n-----END PUBLIC KEY-----\n`,
      ]);
      try {
        const fresh = new MemoryStore();
        const { status } = await installLicense(fresh, file, NOW);
        expect(status.permissionSync, graph).to.deep.include({ allowed: true });
        expect(await featureLicensed(fresh, SSO_FEATURE, NOW)).to.equal(false);
      } finally {
        restore();
      }
    }
  });

  describe('over the seats for 14 days', () => {
    const over = (since: Date) => store.write(SEAT_LIMIT_KEY, { overSince: since.toISOString() });
    const off = at(NOW, SEAT_WARNING_DAYS * DAY_MS);

    it('turns every paid feature off, though the key is still in force', async () => {
      await installLicense(store, signed(payload()), NOW);
      await over(NOW);
      expect(await publishAt(at(off, -1))).to.deep.include({ allowed: true });
      expect(await featureLicensed(store, SSO_FEATURE, at(off, -1))).to.equal(true);
      const denied = { allowed: false, until: null, status: 'active' };
      expect(await publishAt(off)).to.deep.equal(denied);
      expect(store.answer()).to.deep.equal(denied);
      expect(await featureLicensed(store, SSO_FEATURE, off)).to.equal(false);
      expect((await licenseStatus(store, off)).permissionSync).to.deep.equal(denied);
    });

    it('the answer ends by itself at the cutoff, even if no later check runs', async () => {
      await installLicense(store, signed(payload()), NOW);
      expect(Date.parse((await publishAt(NOW)).until ?? '')).to.be.greaterThan(off.getTime());
      await checkSeats(store, async () => 101, NOW);
      expect(store.answer()).to.deep.include({ allowed: true, until: off.toISOString() });
      expect((await licenseStatus(store, NOW)).permissionSync).to.deep.equal(store.answer());
      await checkSeats(store, async () => 100, NOW);
      expect(Date.parse((store.answer() as PermissionSyncAnswer).until ?? '')).to.be.greaterThan(off.getTime());
    });

    it('a failed publish never fails the seat check', async () => {
      await installLicense(store, signed(payload()), NOW);
      const read = store.read.bind(store);
      store.read = async (key) => {
        if (key === PERMISSION_SYNC_LICENCE_KEY) throw new Error('store down');
        return read(key);
      };
      expect((await checkSeats(store, async () => 101, NOW))?.over).to.equal(1);
    });

    it('never touches a key with unlimited seats', async () => {
      await installLicense(store, signed(payload({ seats: 'unlimited' })), NOW);
      await over(NOW);
      expect(await publishAt(off)).to.deep.include({ allowed: true });
      expect(await featureLicensed(store, SSO_FEATURE, off)).to.equal(true);
    });

    it('leaves the upgrade grace running: it never needed a key', async () => {
      store.data.delete(UPGRADE_KEY);
      await installLicense(store, signed(payload()), NOW);
      await over(NOW);
      expect(await publishAt(off)).to.deep.equal({
        allowed: true,
        until: at(NOW, UPGRADE_GRACE_DAYS * DAY_MS).toISOString(),
        status: 'active',
      });
    });
  });

  describe('license time ahead of the server clock, after a check made while the clock was wrong', () => {
    const AHEAD_MS = 40 * DAY_MS;
    beforeEach(async () => {
      await publishAt(at(NOW, AHEAD_MS));
      restoreRunningClock();
      restoreRunningClock = useRunningClockForTesting((wall) => wall.getTime());
    });

    it('says the clock was wrong, not that the key has ended', async () => {
      // Ends 30 days from now by the server clock, 10 days ago by license time.
      expect(await reasonOf(() => installLicense(store, signed(payload()), NOW))).to.equal('CLOCK_AHEAD');
      expect(
        await reasonOf(() => installLicense(store, signed(payload({ endDate: at(NOW, -1).toISOString() })), NOW)),
      ).to.equal('EXPIRED');
    });

    it('a server clock behind an installed key is no reason to blame an earlier check', async () => {
      const fresh = new MemoryStore();
      const issued = at(NOW, 4 * DAY_MS).toISOString();
      const later = signed(payload({ licenseId: 'lic_later', issuedAt: issued, startDate: issued }));
      await fresh.write(LICENSE_FILES_KEY, { licenses: [later] });
      const short = signed(payload({ endDate: at(NOW, 2 * DAY_MS).toISOString() }));
      expect(await reasonOf(() => installLicense(fresh, short, NOW))).to.equal('EXPIRED');
    });

    it('tells the connectors an end by the server clock, the only one they know', async () => {
      let measured = 0;
      restoreRunningClock();
      restoreRunningClock = useRunningClockForTesting(() => measured);
      store.data.delete(UPGRADE_KEY);
      await store.write(UPGRADE_KEY, { upgradedAt: at(NOW, -100 * DAY_MS).toISOString(), affected: false });
      await installLicense(store, signed(payload({ endDate: at(NOW, 400 * DAY_MS).toISOString() })), NOW);
      await checkSeats(store, async () => 101, NOW);
      const cutoff = at(NOW, SEAT_WARNING_DAYS * DAY_MS).toISOString();
      expect(store.answer()).to.deep.include({ allowed: true, until: cutoff });
      const told = store.answer();
      // The next check, its two clocks a few ms apart.
      measured += 5 * 60_000 + 7;
      await publishAt(at(NOW, 5 * 60_000));
      expect(store.answer()).to.deep.equal(told);
    });

    it('dates answers by the server clock, and only answers', async () => {
      expect(await licenseClockLead(store, NOW)).to.equal(AHEAD_MS);
      expect(await licenseClockLead(new MemoryStore(), NOW)).to.equal(0);
      const status = await licenseStatus(store, NOW);
      const view = { ...status, permissionSync: { allowed: true, until: at(NOW, AHEAD_MS + DAY_MS).toISOString() } };
      expect(byServerClock(view, AHEAD_MS)).to.deep.equal({
        ...status,
        permissionSync: { allowed: true, until: at(NOW, DAY_MS).toISOString() },
      });
      expect(byServerClock(view, 0)).to.equal(view);
    });
  });

  describe('the stored values', () => {
    it('are encrypted the way the Python store reads every /services key', async () => {
      const kv = new Map<string, string>();
      const encryption = EncryptionService.getInstance(
        'aes-256-gcm',
        'a'.repeat(64),
      );
      const encrypted = encryptedLicenseStore(memoryKv(kv), encryption);
      await installLicense(encrypted, signed(payload()), NOW);
      const raw = kv.get(PERMISSION_SYNC_LICENCE_KEY)!;
      expect(raw).to.not.include('allowed');
      expect(JSON.parse(encryption.decrypt(raw))).to.deep.include({
        allowed: true,
      });
      expect(await encrypted.read('/services/licence/missing')).to.equal(null);
    });

    it('go through the compare-and-set from the default store the periodic check uses', async () => {
      const memory = new MemoryStore();
      const updated: string[] = [];
      setLicenseStore({
        read: (key) => memory.read(key),
        write: (key, value) => memory.write(key, value),
        async update(key, next) {
          updated.push(key);
          const value = next(await memory.read(key));
          if (value !== undefined) await memory.write(key, value);
        },
      });
      try {
        await installLicense(memory, signed(payload()), NOW);
        updated.length = 0;
        await publishPermissionSync(defaultStore, () => at(NOW, 60_000));
        expect(updated).to.include(CLOCK_KEY);
      } finally {
        setLicenseStore(null);
      }
    });

    it('never lowers the saved clock mark when another replica saved a later one first', async () => {
      const kv = new Map<string, string>();
      const encryption = EncryptionService.getInstance(
        'aes-256-gcm',
        'a'.repeat(64),
      );
      const later = {
        at: at(NOW, 60 * 60 * 1000).toISOString(),
        clock: at(NOW, 60 * 60 * 1000).toISOString(),
      };
      const base = memoryKv(kv);
      let raced = false;
      const encrypted = encryptedLicenseStore(
        {
          ...base,
          // The other replica's save lands between this one reading the mark and swapping in its own.
          async compareAndSet<T>(key: string, expected: T | null, next: T) {
            if (key === CLOCK_KEY && !raced) {
              raced = true;
              kv.set(key, encryption.encrypt(JSON.stringify(later)));
            }
            return base.compareAndSet(key, expected, next);
          },
        },
        encryption,
      );
      await installLicense(encrypted, signed(payload()), NOW);
      expect(raced).to.equal(true);
      expect(await encrypted.read(CLOCK_KEY)).to.deep.equal(later);
    });
  });

  describe('the upgrade grace (N1, N2)', () => {
    const GRACE_END = at(NOW, UPGRADE_GRACE_DAYS * DAY_MS);
    // A first start: no upgrade record yet.
    beforeEach(() => store.data.delete(UPGRADE_KEY));
    const upgrade = () => store.read(UPGRADE_KEY) as Promise<UpgradeRecord>;
    // Checked at NOW unless said otherwise: a report of this boot.
    const reportAffected = (affected: boolean, checkedAt: Date | null = NOW) =>
      store.write(INSTALL_AFFECTED_KEY, {
        affected,
        teamConnectors: 1,
        ...(checkedAt ? { checkedAt: checkedAt.toISOString() } : {}),
      });

    it('keeps an install not known to be unaffected licensed for 21 days from its first start', async () => {
      expect(await publishAt(NOW)).to.deep.equal({
        allowed: true,
        until: GRACE_END.toISOString(),
        status: 'none',
      });
      expect(await upgrade()).to.deep.equal({
        upgradedAt: NOW.toISOString(),
        affected: null,
      });
      // A later start keeps the first upgrade time.
      expect(await publishAt(at(GRACE_END, -1))).to.deep.include({
        allowed: true,
      });
      expect((await upgrade()).upgradedAt).to.equal(NOW.toISOString());
      const status = await licenseStatus(store, at(NOW, DAY_MS));
      expect(status.upgradeGrace).to.deep.equal({
        endsAt: GRACE_END.toISOString(),
        affected: null,
      });
      expect(await publishAt(GRACE_END)).to.deep.equal({
        allowed: false,
        until: null,
        status: 'none',
      });
    });

    describe('with no key installed, follows licence time, not the system clock', () => {
      /** A restart: a process that has saved no mark, whose running clock moves as the wall clock given does. */
      const restart = () => {
        restoreRunningClock();
        restoreRunningClock = useRunningClockForTesting((wall) =>
          wall.getTime(),
        );
      };

      it('a clock set back after the grace ended does not bring it back, restarted or not', async () => {
        await publishAt(NOW);
        const ended = at(GRACE_END, DAY_MS);
        expect(await publishAt(ended)).to.deep.include({ allowed: false });
        expect(await publishAt(at(NOW, DAY_MS))).to.deep.include({
          allowed: false,
        });
        restart();
        expect(await publishAt(at(NOW, DAY_MS))).to.deep.include({
          allowed: false,
        });
      });

      it('a first start with the clock read far ahead gets 21 days of running time, not a grace until then', async () => {
        const ahead = new Date('2099-01-01T00:00:00.000Z');
        await publishAt(ahead);
        expect((await upgrade()).upgradedAt).to.equal(ahead.toISOString());
        // The clock is put right and the process restarted: licence time counts on from the mark it saved.
        restart();
        expect(await publishAt(at(NOW, DAY_MS))).to.deep.include({
          allowed: true,
        });
        expect(
          await publishAt(at(NOW, (UPGRADE_GRACE_DAYS + 2) * DAY_MS)),
        ).to.deep.include({ allowed: false });
      });

      it('after that start, removing the clock mark to recover gives 21 days from then, not a grace until the far date', async () => {
        await reportAffected(true);
        await publishAt(new Date('2099-01-01T00:00:00.000Z'));
        await store.write(CLOCK_KEY, null);
        restart();
        const recovered = at(NOW, DAY_MS);
        expect(await publishAt(recovered)).to.deep.equal({
          allowed: true,
          until: at(recovered, UPGRADE_GRACE_DAYS * DAY_MS).toISOString(),
          status: 'none',
        });
        expect(await upgrade()).to.deep.equal({
          upgradedAt: recovered.toISOString(),
          affected: true,
        });
        expect(
          await publishAt(at(recovered, UPGRADE_GRACE_DAYS * DAY_MS)),
        ).to.deep.include({ allowed: false });
      });
    });

    it('keeps an upgrade another replica dated from its own later clock mark', async () => {
      const theirs = at(NOW, 22 * DAY_MS).toISOString();
      let raced = false;
      // The other replica, its clock 22 days ahead, saves its mark and then the record, after this pass saved its
      // own mark and before it reads the record.
      const racing: LicenseStore = {
        write: (key, value) => store.write(key, value),
        async read(key) {
          if (key === UPGRADE_KEY && !raced) {
            raced = true;
            await store.write(CLOCK_KEY, { at: theirs, clock: theirs });
            await store.write(UPGRADE_KEY, {
              upgradedAt: theirs,
              affected: null,
            });
          }
          return store.read(key);
        },
      };
      await publishPermissionSync(racing, () => NOW);
      expect(raced).to.equal(true);
      expect((await upgrade()).upgradedAt).to.equal(theirs);
      restoreRunningClock();
      restoreRunningClock = useRunningClockForTesting((wall) => wall.getTime());
      expect(await publishAt(at(NOW, DAY_MS))).to.deep.include({
        allowed: true,
      });
    });

    describe('with another replica committing its record just before this pass commits', () => {
      /** The shared store, where `theirs` and the clock mark it is dated from land before this pass's commit. */
      const racingUpgrade = (theirs: UpgradeRecord): LicenseStore => {
        let raced = false;
        return {
          read: (key) => store.read(key),
          write: (key, value) => store.write(key, value),
          async update(key, next) {
            if (key === UPGRADE_KEY && !raced) {
              raced = true;
              await store.write(CLOCK_KEY, {
                at: theirs.upgradedAt,
                clock: theirs.upgradedAt,
              });
              await store.write(UPGRADE_KEY, theirs);
            }
            const value = next(await store.read(key));
            if (value !== undefined) await store.write(key, value);
          },
        };
      };

      it('does not replace it with a record of its own, after reading none', async () => {
        // The other replica's clock is 22 days ahead.
        const theirs = at(NOW, 22 * DAY_MS);
        const record = { upgradedAt: theirs.toISOString(), affected: null };
        const answer = await publishPermissionSync(
          racingUpgrade(record),
          () => NOW,
        );
        expect(await upgrade()).to.deep.equal(record);
        expect(answer).to.deep.include({
          allowed: true,
          until: at(theirs, UPGRADE_GRACE_DAYS * DAY_MS).toISOString(),
        });
      });

      it('does not replace it with its own update of the record both read', async () => {
        await publishAt(NOW);
        // This pass would fill in "affected"; the other replica has just recorded the connectors' earlier answer.
        await reportAffected(true);
        const record = { upgradedAt: NOW.toISOString(), affected: false };
        const answer = await publishPermissionSync(
          racingUpgrade(record),
          () => at(NOW, 1000),
        );
        expect(await upgrade()).to.deep.equal(record);
        expect(answer).to.deep.include({ allowed: false });
      });
    });

    it('gives no grace to an install the connectors report as unaffected', async () => {
      await reportAffected(false);
      expect(await publishAt(NOW)).to.deep.equal({
        allowed: false,
        until: null,
        status: 'none',
      });
      expect((await licenseStatus(store, NOW)).upgradeGrace).to.deep.equal({
        endsAt: null,
        affected: false,
      });
    });

    it('takes "unaffected" only from a report of this boot, never one left from before', async () => {
      // Left by an earlier boot: before connectors were added, or before a count that then failed.
      for (const stale of [at(NOW, -DAY_MS), null]) {
        await reportAffected(false, stale);
        expect(await publishAt(NOW)).to.deep.include({ allowed: true });
        expect((await upgrade()).affected).to.equal(null);
      }
      // Written just before this service's first check (the connectors finished first): this boot's.
      await reportAffected(false, at(NOW, -AFFECTED_REPORT_SKEW_MS));
      expect(await publishAt(at(NOW, 1000))).to.deep.include({
        allowed: false,
      });
      expect((await upgrade()).affected).to.equal(false);
    });

    it('takes "affected" from any report: it only keeps the grace', async () => {
      await reportAffected(true, at(NOW, -DAY_MS));
      await publishAt(NOW);
      expect((await upgrade()).affected).to.equal(true);
    });

    it('keeps the first report: paid features added after the upgrade earn no grace', async () => {
      await publishAt(NOW);
      await reportAffected(false);
      await publishAt(at(NOW, 1000));
      expect((await upgrade()).affected).to.equal(false);
      await reportAffected(true);
      expect(await publishAt(at(NOW, 2000))).to.deep.include({
        allowed: false,
      });
      expect((await upgrade()).affected).to.equal(false);
    });

    it('lets a key running past the grace end carry access to its own end, then gives no new grace', async () => {
      await reportAffected(true);
      await publishAt(NOW);
      await installLicense(store, signed(payload()), NOW);
      // The key's grace ends after the upgrade grace: the later date wins.
      expect(await publishAt(NOW)).to.deep.equal({
        allowed: true,
        until: at(END, DEFAULT_GRACE_DAYS * DAY_MS).toISOString(),
        status: 'active',
      });
      const lapsed = await publishAt(
        at(END, (DEFAULT_GRACE_DAYS + 1) * DAY_MS),
      );
      expect(lapsed).to.deep.equal({
        allowed: false,
        until: null,
        status: 'expired',
      });
    });

    const trial = (startOffsetMs: number, graceDays?: number) =>
      signed(
        payload({
          licenseId: `lic_trial_${String(startOffsetMs)}`,
          type: 'trial',
          startDate: at(NOW, startOffsetMs).toISOString(),
          issuedAt: at(NOW, startOffsetMs).toISOString(),
          endDate: at(NOW, startOffsetMs + 14 * DAY_MS).toISOString(),
          ...(graceDays === undefined ? {} : { graceDays }),
        }),
      );

    it('keeps the upgrade grace when a trial installed early in it ends first', async () => {
      await reportAffected(true);
      await publishAt(NOW);
      // A trial with a short grace of its own: the 14 days and that grace end before the
      // 21-day upgrade grace, so the grace end wins.
      const trialGraceDays = 3;
      await installLicense(store, trial(DAY_MS, trialGraceDays), at(NOW, DAY_MS));
      expect(await publishAt(at(NOW, DAY_MS))).to.deep.equal({
        allowed: true,
        until: GRACE_END.toISOString(),
        status: 'active',
      });
      // The trial has lapsed inside the upgrade grace: still allowed until the grace end.
      const afterTrial = at(NOW, (1 + 14 + trialGraceDays + 1) * DAY_MS);
      expect(afterTrial.getTime()).to.be.lessThan(GRACE_END.getTime());
      expect(await publishAt(afterTrial)).to.deep.equal({
        allowed: true,
        until: GRACE_END.toISOString(),
        status: 'expired',
      });
      expect(await publishAt(GRACE_END)).to.deep.equal({
        allowed: false,
        until: null,
        status: 'expired',
      });
    });

    it('lets a trial that runs past the grace end carry access to its own end', async () => {
      await reportAffected(true);
      await publishAt(NOW);
      const start = 15 * DAY_MS;
      await installLicense(store, trial(start), at(NOW, start));
      const trialGraceEnd = at(
        NOW,
        start + (14 + DEFAULT_GRACE_DAYS) * DAY_MS,
      ).toISOString();
      expect(await publishAt(at(NOW, start))).to.deep.include({
        allowed: true,
        until: trialGraceEnd,
      });
      // Past the upgrade grace, the running trial decides.
      expect(await publishAt(at(GRACE_END, DAY_MS))).to.deep.include({
        allowed: true,
        until: trialGraceEnd,
      });
    });

    it('treats a key that has not started yet like no key', async () => {
      await reportAffected(true);
      await installLicense(
        store,
        signed(
          payload({
            startDate: at(NOW, 40 * DAY_MS).toISOString(),
            endDate: at(NOW, 80 * DAY_MS).toISOString(),
          }),
        ),
        NOW,
      );
      expect(await publishAt(NOW)).to.deep.equal({
        allowed: true,
        until: GRACE_END.toISOString(),
        status: 'pending',
      });
      expect(await publishAt(GRACE_END)).to.deep.include({ allowed: false });
      expect(await publishAt(at(NOW, 40 * DAY_MS))).to.deep.include({
        allowed: true,
        status: 'active',
      });
    });
  });

  describe('the development key', () => {
    const development = (
      overrides: Partial<LicensePayload> = {},
    ): LicensePayload => {
      const license = payload({
        licenseId: 'lic_dev',
        type: 'development',
        seats: DEVELOPMENT_SEATS,
        endDate: at(NOW, 100 * 365 * DAY_MS).toISOString(),
        ...overrides,
      });
      delete license.url;
      return license;
    };

    it('installs without a web address, allows permission sync and says it is not for production', async () => {
      await installLicense(store, signed(development()), NOW);
      expect(store.answer()).to.deep.include({
        allowed: true,
        status: 'active',
      });
      const status = await licenseStatus(store, NOW);
      expect(status.license).to.deep.include({
        type: 'development',
        seats: DEVELOPMENT_SEATS,
        url: null,
        notForProduction: true,
        features: ['permissionSync', 'sso', 'liveUpdates', 'dashboardSharing'],
      });
    });

    it('holds at most the development seat count', () => {
      for (const seats of [DEVELOPMENT_SEATS + 1, 'unlimited' as const]) {
        expect(() =>
          checkLicense(signed(development({ seats })), NOW),
        ).to.throw(LicenseError, /development license holds at most/);
      }
    });

    it('leaves pro and trial licenses marked for production', async () => {
      await installLicense(store, signed(payload()), NOW);
      expect(
        (await licenseStatus(store, NOW)).license?.notForProduction,
      ).to.equal(false);
    });
  });

  describe('routes', () => {
    let caller: Record<string, unknown>;

    const serve = async <T>(fn: (url: string) => Promise<T>): Promise<T> => {
      const app = express();
      app.use(express.json());
      // As app.ts mounts it: the signed file must get past body sanitizing intact.
      app.use(xssSanitizationMiddleware);
      const container = new Container();
      container.bind('AuthMiddleware').toConstantValue({
        authenticate(req: any, _res: unknown, next: () => void) {
          req.user = caller;
          next();
        },
      } as never);
      app.use('/api/v1/license', createLicenseRouter(container, store));
      app.use(sendError);
      const server = app.listen(0);
      try {
        const { port } = server.address() as AddressInfo;
        return await fn(`http://127.0.0.1:${port}/api/v1/license`);
      } finally {
        server.close();
      }
    };
    const post = (url: string, body: unknown) =>
      fetch(url, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify(body),
      });

    beforeEach(() => {
      caller = { userId: 'admin', orgId: 'org' };
      sinon
        .stub(userAdminService, 'isUserOrgAdmin')
        .callsFake(async (userId: string) => userId === 'admin');
      // The status counts the install's people against the seats: an install with no organization yet has none.
      setIdentityPort({ oldestOrgId: async () => null } as never);
    });

    afterEach(() => {
      sinon.restore();
      setIdentityPort();
    });

    it('installs a key and reads the status back without the signature', async () => {
      // The route runs on the real clock: a file that starts now and runs a year.
      const now = new Date();
      const file = signed(
        payload({
          startDate: now.toISOString(),
          issuedAt: now.toISOString(),
          endDate: at(now, 365 * DAY_MS).toISOString(),
        }),
      );
      await serve(async (url) => {
        const installed = await post(url, { license: file });
        expect(installed.status).to.equal(200);
        expect(await installed.json()).to.deep.include({ installed: true });
        const read = await fetch(url);
        const text = await read.text();
        expect(text).to.not.include(file.signature);
        expect(JSON.parse(text)).to.deep.include({ status: 'active' });
        expect(JSON.parse(text).permissionSync).to.deep.include({
          allowed: true,
        });
        expect(JSON.parse(text).seatLimit).to.deep.include({
          seats: 100,
          used: 0,
          refusing: false,
        });
        expect(JSON.parse(text).people).to.equal(0);
      });
    });

    it('installs a file whose text body sanitizing would rewrite, and reads back only what was signed', async () => {
      // `/`, `&`, quotes and `>` are what the XSS middleware encodes; the signature covers the exact text.
      const now = new Date();
      const licensee = `Smith & O'Brien "Labs" > R&D`;
      const file = signed(
        payload({
          licensee,
          startDate: now.toISOString(),
          issuedAt: now.toISOString(),
          endDate: at(now, 365 * DAY_MS).toISOString(),
        }),
      );
      await serve(async (url) => {
        const installed = await post(url, { license: file });
        expect(installed.status).to.equal(200);
        const status = (await (await fetch(url)).json()) as {
          license: Record<string, unknown>;
        };
        expect(status.license).to.deep.include({ licensee, url: ADDRESS });
        // Exactly the view's fields, all from the verified file: nothing else from the request is echoed.
        expect(Object.keys(status.license).sort()).to.deep.equal(
          [
            'endDate',
            'features',
            'graceEndsAt',
            'licenseId',
            'licensee',
            'notForProduction',
            'seats',
            'startDate',
            'type',
            'url',
          ].sort(),
        );
      });
    });

    it('refuses a body without a license file before reading the store', async () => {
      await serve(async (url) => {
        for (const body of [{}, { license: 'text' }, { license: [] }]) {
          const refused = await post(url, body);
          expect(refused.status).to.equal(400);
          // The request validator's answer, not the license check's (HTTP_LICENSE_MALFORMED).
          expect(await refused.json()).to.deep.include({
            code: 'VALIDATION_ERROR',
          });
        }
      });
      expect(store.writes).to.deep.equal([]);
    });

    it('answers a refused file with its reason', async () => {
      await serve(async (url) => {
        const response = await post(url, { license: { nope: 1 } });
        expect(response.status).to.equal(400);
        expect(await response.json()).to.deep.include({
          code: 'HTTP_LICENSE_MALFORMED',
        });
      });
    });

    it('refuses anyone who is not an admin', async () => {
      caller = { userId: 'member', orgId: 'org' };
      await serve(async (url) => {
        expect((await fetch(url)).status).to.equal(403);
        expect(
          (await post(url, { license: signed(payload()) })).status,
        ).to.equal(403);
      });
      expect(store.writes).to.deep.equal([]);
    });
  });
});
