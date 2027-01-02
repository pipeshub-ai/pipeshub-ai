// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

// Dashboards are shared only while the licence covers `dashboardSharing`. What is given away ends with it; what takes away never does.

import 'reflect-metadata';
import { expect } from 'chai';
import { generateKeyPairSync, sign, type KeyObject } from 'crypto';
import sinon from 'sinon';
import { PUBLIC_URL_ENV } from '../../../../src/ee/modules/license/license-binding';
import { licenceDashboardSharing, licenseEditionBoot } from '../../../../src/ee/modules/license/license-boot';
import { licenseSigningInput } from '../../../../src/ee/modules/license/license-codec';
import { useLicenseKeysForTesting } from '../../../../src/ee/modules/license/license-keys';
import { DEFAULT_GRACE_DAYS } from '../../../../src/ee/modules/license/license-policy';
import { LICENSE_FILES_KEY, type LicenseStore } from '../../../../src/ee/modules/license/license.service';
import { LICENSE_FORMAT, type LicensePayload } from '../../../../src/ee/modules/license/license.types';
import { setDashboardSharing } from '../../../../src/libs/edition/dashboard-sharing';
import { getDashboardRepository, setDashboardRepository, type DashboardRepository } from '../../../../src/libs/repositories/dashboard';
import { openDashboard } from '../../../../src/libs/repositories/dashboard/definition';
import { getUserRepository } from '../../../../src/libs/repositories/user';
import { DashboardsFeature } from '../../../../src/modules/dashboards/feature';
import { principalsOf, setPrincipalResolver } from '../../../../src/modules/dashboards/principals';
import { DashboardsHttp, refusalOf, type Answer, type Json } from '../../../modules/dashboards/support/dashboards-http';
import { ADA, as, DASHBOARD, dashboard, ORG, stubPeople } from '../../../modules/dashboards/support/fake-dashboards';

const BOB = '64f0c0ffee0000000000000f';
const EVE = '64f0c0ffee0000000000000e';
const DAY_MS = 24 * 60 * 60 * 1000;
const ADDRESS = 'https://pipeshub.license.test';

class MemoryStore implements LicenseStore {
  readonly data = new Map<string, unknown>();
  failing = false;
  async read(key: string): Promise<unknown> {
    if (this.failing) throw new Error('store down');
    return structuredClone(this.data.get(key) ?? null);
  }
  async write(key: string, value: unknown): Promise<void> {
    this.data.set(key, structuredClone(value));
  }
}

describe('the licence for sharing dashboards', () => {
  let privateKey: KeyObject;
  let restoreKeys: () => void;
  let address: string | undefined;
  let store: MemoryStore;

  before(() => {
    const pair = generateKeyPairSync('ed25519');
    privateKey = pair.privateKey;
    restoreKeys = useLicenseKeysForTesting([pair.publicKey.export({ type: 'spki', format: 'pem' })]);
    address = process.env[PUBLIC_URL_ENV];
    process.env[PUBLIC_URL_ENV] = ADDRESS;
  });
  after(() => {
    restoreKeys();
    if (address === undefined) delete process.env[PUBLIC_URL_ENV];
    else process.env[PUBLIC_URL_ENV] = address;
  });
  beforeEach(() => {
    store = new MemoryStore();
  });

  /** A key that ran from a year ago until `endsInDays` from now. */
  const install = (endsInDays: number, more: Partial<LicensePayload> = {}): void => {
    const at = (days: number): string => new Date(Date.now() + days * DAY_MS).toISOString();
    const license = { version: 1, licenseId: 'l-1', licensee: 'Test', type: 'pro', seats: 'unlimited', startDate: at(-365), endDate: at(endsInDays), issuedAt: at(-365), url: ADDRESS, ...more } as LicensePayload;
    store.data.set(LICENSE_FILES_KEY, { licenses: [{ format: LICENSE_FORMAT, keyId: 'test-key', license, signature: sign(null, licenseSigningInput(license), privateKey).toString('base64url') }] });
  };
  const available = (): Promise<boolean> => licenceDashboardSharing(store).available();

  it('is what this build asks', () => {
    expect(licenseEditionBoot.dashboardSharing.available).to.be.a('function');
  });

  it('no key, no sharing; any plan that runs or is in its grace has it', async () => {
    expect(await available()).to.equal(false);
    for (const type of ['trial', 'pro'] as const) {
      install(30, { type });
      expect(await available(), type).to.equal(true);
    }
    install(-1);
    expect(await available(), 'in its grace').to.equal(true);
    install(-DEFAULT_GRACE_DAYS - 1);
    expect(await available(), 'past its grace').to.equal(false);
  });

  it('a key that names its features has it only when it names this one', async () => {
    install(30, { features: ['permissionSync', 'sso'] });
    expect(await available()).to.equal(false);
    install(30, { features: ['dashboardSharing'] });
    expect(await available()).to.equal(true);
  });

  it('a licence that cannot be read is none, and no error', async () => {
    install(30);
    store.failing = true;
    expect(await available()).to.equal(false);
  });
});

describe('dashboards API: where sharing is not licensed', () => {
  const api = new DashboardsHttp();
  let licensed: boolean;
  let shareWrites: Json[];
  let stored: ReturnType<typeof dashboard>;

  before(async () => {
    await api.start();
    setDashboardSharing({ available: () => Promise.resolve(licensed) });
  });
  after(() => api.stop());
  beforeEach(() => {
    licensed = false;
    shareWrites = [];
    stored = dashboard({ shares: [{ principal: { type: 'user', id: BOB }, sharedBy: ADA, sharedAt: new Date() }] });
    sinon.stub(DashboardsFeature, 'isOn').resolves(true);
    stubPeople('admin');
    type Who = { orgId: string; userId: string; principals?: readonly { id: string }[] };
    const opens = (who: Who, id: string): boolean =>
      who.orgId === ORG && id === DASHBOARD && (who.userId === ADA || (who.principals ?? []).some((p) => stored.shares.some((s) => s.principal.id === p.id)));
    setDashboardRepository({
      findOpenable: async (who: Who, id: string) => (opens(who, id) ? openDashboard(stored, who.userId) : null),
      holdOpenable: async (who: Who, id: string) => (opens(who, id) ? stored.version : null),
      list: async (who: Who) => {
        const rows = opens(who, DASHBOARD) ? [{ _id: DASHBOARD, ownerUserId: ADA, title: 'One', version: 3, readers: 1, savedAt: new Date(), createdAt: new Date() }] : [];
        return { rows, total: rows.length };
      },
      setShares: async (_who: Who, _id: string, _at: unknown, change: Json) => {
        shareWrites.push(change);
        const off = (change.remove as { id: string }[] | undefined) ?? [];
        stored = { ...stored, shares: stored.shares.filter((s) => !off.some((p) => p.id === s.principal.id)) };
        return stored;
      },
      unshareAll: async () => ({ ownerUserId: ADA, readers: 1 }),
      listShared: async () => ({ rows: [{ _id: DASHBOARD, ownerUserId: ADA, readers: 1, changedAt: new Date() }], total: 1 }),
    } as unknown as DashboardRepository);
    api.answer = () => ({ body: { tiles: [], requests: [], names: [] } });
  });
  afterEach(() => {
    sinon.restore();
    setDashboardRepository();
    setPrincipalResolver();
  });

  const people = { version: 3, shareRevision: 0, people: [BOB] };
  const ask = (who: string, method: string, path: string, body?: unknown): Promise<Answer> => api.call(method, path, as({ userId: who }), body);

  it('a change that is stored is a yes, also where nobody can say who reads it now', async () => {
    licensed = true;
    stored = dashboard({ shares: [BOB, EVE].map((id) => ({ principal: { type: 'user' as const, id }, sharedBy: ADA, sharedAt: new Date() })) });
    (getUserRepository().listNamesByIds as sinon.SinonStub).rejects(new Error('the names are away'));
    for (const change of ['share', 'unshare']) {
      const got = await ask(ADA, 'POST', `/${DASHBOARD}/${change}`, people);
      expect([got.status, got.body.version, got.body.readers], change).to.deep.equal([200, 3, undefined]);
    }
    expect(shareWrites).to.have.length(2);
    // Opening it changes nothing, so there it stays a failure.
    expect((await ask(ADA, 'GET', `/${DASHBOARD}?timezone=UTC`)).status).to.equal(500);
  });

  it('nobody is given one: the refusal has a code, and nothing was written', async () => {
    const got = await ask(ADA, 'POST', `/${DASHBOARD}/share`, people);
    expect(refusalOf(got)).to.include({ status: 403, reasonCode: 'sharing_not_licensed' });
    expect(shareWrites).to.deep.equal([]);
    // Of a dashboard that is not there it says the same: whether one exists is no part of the answer.
    expect(refusalOf(await ask(ADA, 'POST', `/${BOB}/share`, people))).to.deep.equal(refusalOf(got));
  });

  it('whoever it was shared with opens, counts, copies and lists none; once it is licensed they do again', async () => {
    const all = async (id: string): Promise<Json[]> =>
      [
        await ask(BOB, 'GET', `/${id}?timezone=UTC`),
        await ask(BOB, 'POST', `/${id}/results`, { version: 3, timezone: 'UTC', tiles: ['t1'] }),
        await ask(BOB, 'POST', `/${id}/copy`, { version: 3 }),
      ].map(refusalOf);
    expect(await all(DASHBOARD)).to.deep.equal(await all('64f0c0ffee0000000000dead'));
    expect((await ask(BOB, 'GET', '')).body.items).to.deep.equal([]);
    licensed = true;
    expect((await ask(BOB, 'GET', `/${DASHBOARD}?timezone=UTC`)).status).to.equal(200);
    expect((await ask(BOB, 'GET', '')).body.items).to.have.length(1);
  });

  it('the owner opens it as before, and is told that nobody else does', async () => {
    const { status, body } = await ask(ADA, 'GET', `/${DASHBOARD}?timezone=UTC`);
    expect([status, body.sharingAvailable, body.readers.length]).to.deep.equal([200, false, 1]);
    licensed = true;
    expect((await ask(ADA, 'GET', `/${DASHBOARD}?timezone=UTC`)).body.sharingAvailable).to.equal(true);
  });

  it('the owner changes it, sees its versions, brings one back and deletes it as before', async () => {
    const { data } = stored.definition!;
    Object.assign(getDashboardRepository(), {
      saveVersion: async () => ({ ...stored, version: 4 }),
      history: async () => [{ version: 3, title: data.title, savedBy: ADA, savedAt: stored.savedAt }],
      findVersion: async () => stored.definition,
      remove: async () => true,
    });
    const answers = [
      await ask(ADA, 'PUT', `/${DASHBOARD}`, { version: 3, shareRevision: 0, definition: data }),
      await ask(ADA, 'GET', `/${DASHBOARD}/versions`),
      await ask(ADA, 'POST', `/${DASHBOARD}/restore`, { version: 3, shareRevision: 0, restore: 1 }),
      await ask(ADA, 'DELETE', `/${DASHBOARD}`),
    ];
    expect(answers.map(({ status }) => status)).to.deep.equal([200, 200, 200, 204]);
  });

  it('taking somebody off works, and so do an administrator’s look and stop', async () => {
    const off = await ask(ADA, 'POST', `/${DASHBOARD}/unshare`, people);
    expect([off.status, off.body.readers]).to.deep.equal([200, []]);
    expect(shareWrites).to.deep.equal([{ remove: [{ type: 'user', id: BOB }] }]);
    expect((await ask(ADA, 'GET', `/admin/shared?owner=${ADA}`)).body.items).to.have.length(1);
    expect((await ask(ADA, 'POST', `/${DASHBOARD}/admin-unshare`)).status).to.equal(200);
  });

  it('a circle of readers that another build adds is not asked for either', async () => {
    const asked: string[] = [];
    setPrincipalResolver({ principalsOf: async ({ userId }) => (asked.push(userId), [{ type: 'user', id: BOB }]) });
    expect(await principalsOf({ orgId: ORG, userId: BOB })).to.deep.equal([]);
    expect(asked).to.deep.equal([]);
  });
});
