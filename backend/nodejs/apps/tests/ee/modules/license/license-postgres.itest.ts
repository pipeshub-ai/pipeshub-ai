// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

import 'reflect-metadata';
import { expect } from 'chai';
import { generateKeyPairSync, randomBytes, sign } from 'crypto';
import { PUBLIC_URL_ENV } from '../../../../src/ee/modules/license/license-binding';
import {
  defaultStore,
  installSeats,
  licenceSeatGuard,
  setLicenseStore,
} from '../../../../src/ee/modules/license/license-boot';
import { licenseSigningInput } from '../../../../src/ee/modules/license/license-codec';
import { useLicenseKeysForTesting } from '../../../../src/ee/modules/license/license-keys';
import {
  SEAT_WARNING_DAYS,
  SSO_FEATURE,
} from '../../../../src/ee/modules/license/license-policy';
import {
  CLOCK_KEY,
  featureLicensed,
  installLicense,
  licenseStatus,
  PERMISSION_SYNC_LICENCE_KEY,
  publishPermissionSync,
  SEAT_LIMIT_KEY,
  UPGRADE_KEY,
} from '../../../../src/ee/modules/license/license.service';
import {
  LICENSE_FORMAT,
  type LicensePayload,
} from '../../../../src/ee/modules/license/license.types';
import {
  forOrg,
  getCurrentOrgId,
} from '../../../../src/libs/context/orgContext';
import { configurePg } from '../../../../src/libs/db';
import {
  addWithSeats,
  SeatsFullError,
  setSeatGuard,
} from '../../../../src/libs/edition/seat-guard';
import { ensurePgRuntime } from '../../../../src/libs/db/runtime-boot';
import {
  getIdentityPort,
  setIdentityPort,
} from '../../../../src/libs/repositories/identity';
import {
  getOrgRepository,
  setOrgRepository,
} from '../../../../src/libs/repositories/org';
import { PgUnitOfWork } from '../../../../src/libs/repositories/pg';
import {
  getUserRepository,
  setUserRepository,
} from '../../../../src/libs/repositories/user';

/**
 * The licence on a real PostgreSQL: its settings store, and the seat count from the user table, as the periodic check
 * runs them (no request, so no organisation bound). Run with `npm run test:kv-cas`; it fails, not skips, without
 * PG_RUNTIME_TEST_URL (the node login of a migrated database).
 */
describe('the licence on PostgreSQL', () => {
  const DAY_MS = 24 * 60 * 60 * 1000;
  const ADDRESS = 'https://pipeshub.license.test';
  const pair = generateKeyPairSync('ed25519');
  const env: NodeJS.ProcessEnv = {};
  let restoreKeys: () => void;
  let orgId: string;

  /** Each repository keeps the store it was first asked for, which another suite in this run may have done on MongoDB. */
  const forgetRepositories = () => {
    setIdentityPort();
    setOrgRepository();
    setUserRepository();
  };

  const install = (seats: number) => {
    const day = (n: number) => new Date(Date.now() + n * DAY_MS).toISOString();
    const payload: LicensePayload = {
      version: 1,
      licenseId: `lic_pg_${randomBytes(4).toString('hex')}`,
      licensee: 'Example Org',
      type: 'pro',
      seats,
      startDate: day(-1),
      endDate: day(30),
      issuedAt: new Date().toISOString(),
      url: ADDRESS,
    };
    return installLicense(defaultStore, {
      format: LICENSE_FORMAT,
      keyId: 'test',
      license: payload,
      signature: sign(
        null,
        licenseSigningInput(payload),
        pair.privateKey,
      ).toString('base64url'),
    });
  };
  const addPerson = () =>
    forOrg(orgId, 'licence-test', () =>
      getUserRepository().create(orgId, {
        email: `${randomBytes(6).toString('hex')}@acme.example.com`,
        fullName: 'Person',
      }),
    );

  before(async () => {
    const url = process.env.PG_RUNTIME_TEST_URL;
    if (!url) {
      throw new Error('PG_RUNTIME_TEST_URL is required: a skip proves nothing');
    }
    const set: Record<string, string> = {
      PG_NODE_URL: url,
      PG_POOLER: 'none',
      KV_STORE_TYPE: 'postgres',
      DOC_STORE: 'postgres',
      SECRET_KEY: process.env.SECRET_KEY ?? randomBytes(32).toString('hex'),
      [PUBLIC_URL_ENV]: ADDRESS,
    };
    for (const [name, value] of Object.entries(set)) {
      env[name] = process.env[name];
      process.env[name] = value;
    }
    configurePg(undefined);
    ensurePgRuntime();
    forgetRepositories();
    setLicenseStore(null);
    restoreKeys = useLicenseKeysForTesting([
      pair.publicKey.export({ format: 'pem', type: 'spki' }),
    ]);
    const orgs = getOrgRepository();
    const ids = orgs.allocateIds();
    await forOrg(ids.orgId, 'licence-test', () =>
      new PgUnitOfWork().run((tx) =>
        orgs.createWithAdmin(
          {
            ids,
            org: {
              registeredName: 'Acme',
              domain: 'acme.example.com',
              contactEmail: 'it@acme.example.com',
              accountType: 'business',
              onBoardingStatus: 'notConfigured',
            },
            admin: {
              fullName: 'Admin',
              email: `${randomBytes(6).toString('hex')}@acme.example.com`,
            },
            passwordHash: 'hash',
            ipAddress: '10.0.0.1',
          },
          tx,
        ),
      ),
    );
    const oldest = await getIdentityPort().oldestOrgId();
    if (oldest === null) throw new Error('no organisation was created');
    orgId = oldest;
    // A new install, not one inside its upgrade grace.
    await defaultStore.write(UPGRADE_KEY, {
      upgradedAt: new Date(Date.now() - 100 * DAY_MS).toISOString(),
      affected: false,
    });
  });

  after(() => {
    restoreKeys?.();
    setLicenseStore(null);
    configurePg(undefined);
    forgetRepositories();
    for (const [name, value] of Object.entries(env)) {
      if (value === undefined) delete process.env[name];
      else process.env[name] = value;
    }
  });

  it('counts people, warns, then stops the paid features and tells the connectors', async () => {
    expect(getCurrentOrgId()).to.equal(undefined);
    const people = await forOrg(orgId, 'licence-test', () =>
      getUserRepository().countLive(orgId, false),
    );
    await install(people);
    expect(await installSeats()).to.deep.include({
      seats: people,
      used: people,
      over: 0,
    });
    expect(
      await defaultStore.read(PERMISSION_SYNC_LICENCE_KEY),
    ).to.deep.include({ allowed: true, status: 'active' });

    await addPerson();
    await licenceSeatGuard.afterChange();
    const status = await licenseStatus(defaultStore);
    expect(await defaultStore.read(PERMISSION_SYNC_LICENCE_KEY)).to.deep.equal(
      status.permissionSync,
    );
    expect(Date.parse(status.permissionSync!.until!) - Date.now())
      .to.be.greaterThan((SEAT_WARNING_DAYS - 1) * DAY_MS)
      .and.at.most(SEAT_WARNING_DAYS * DAY_MS);

    await defaultStore.write(SEAT_LIMIT_KEY, {
      overSince: new Date(
        Date.now() - (SEAT_WARNING_DAYS + 1) * DAY_MS,
      ).toISOString(),
    });
    await installSeats();
    await publishPermissionSync(defaultStore);
    expect(
      await defaultStore.read(PERMISSION_SYNC_LICENCE_KEY),
    ).to.deep.include({ allowed: false });
    expect((await licenceSeatGuard.check()).room).to.equal(0);
    expect(await featureLicensed(defaultStore, SSO_FEATURE)).to.equal(false);

    await install(people + 1);
    await installSeats();
    expect(
      await defaultStore.read(PERMISSION_SYNC_LICENCE_KEY),
    ).to.deep.include({ allowed: true });
    expect(await featureLicensed(defaultStore, SSO_FEATURE)).to.equal(true);
  });

  it('gives the last free seats to only as many people as they hold, however many are added at once', async () => {
    const count = () =>
      forOrg(orgId, 'licence-test', () =>
        getUserRepository().countLive(orgId, false),
      );
    const people = await count();
    await install(people + 2);
    setSeatGuard(licenceSeatGuard);
    try {
      const added = await Promise.allSettled(
        Array.from({ length: 8 }, () => addWithSeats(1, 'admin', addPerson)),
      );
      expect(added.filter((a) => a.status === 'fulfilled')).to.have.length(2);
      for (const a of added)
        if (a.status === 'rejected')
          expect(a.reason).to.be.instanceOf(SeatsFullError);
      expect(await count()).to.equal(people + 2);
    } finally {
      setSeatGuard();
    }
  });

  it('keeps one value when several checks run at once', async () => {
    await Promise.all(Array.from({ length: 6 }, () => installSeats()));
    expect(await defaultStore.read(CLOCK_KEY)).to.have.property('at');
    expect(await defaultStore.read(UPGRADE_KEY)).to.not.equal(undefined);
    expect(
      await defaultStore.read(PERMISSION_SYNC_LICENCE_KEY),
    ).to.deep.include({ allowed: true });
  });
});
