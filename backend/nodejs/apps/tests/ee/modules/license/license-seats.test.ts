// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

import 'reflect-metadata';
import { expect } from 'chai';
import { generateKeyPairSync, sign, type KeyObject } from 'crypto';
import sinon from 'sinon';
import { PUBLIC_URL_ENV } from '../../../../src/ee/modules/license/license-binding';
import {
  installSeats,
  licenceSeatGuard,
  licenseEditionBoot,
  setLicenseStore,
} from '../../../../src/ee/modules/license/license-boot';
import {
  addWithSeats,
  getSeatGuard,
  setSeatGuard,
} from '../../../../src/libs/edition/seat-guard';
import { licenseSigningInput } from '../../../../src/ee/modules/license/license-codec';
import { useLicenseKeysForTesting } from '../../../../src/ee/modules/license/license-keys';
import {
  addInTurn,
  checkSeats,
  SEAT_REFUSAL_AT_SIGN_IN,
  seatRefusal,
  seatRoom,
  SERVICE_ACCOUNTS_HOLD_SEATS,
} from '../../../../src/ee/modules/license/license-seats';
import { SEAT_WARNING_DAYS } from '../../../../src/ee/modules/license/license-policy';
import {
  LICENSE_FILES_KEY,
  PERMISSION_SYNC_LICENCE_KEY,
  publishPermissionSync,
  SEAT_LIMIT_KEY,
  SEAT_TURN_KEY,
  storedOverSince,
  UPGRADE_KEY,
  useRunningClockForTesting,
  type LicenseStore,
} from '../../../../src/ee/modules/license/license.service';
import {
  LICENSE_FORMAT,
  type LicensePayload,
} from '../../../../src/ee/modules/license/license.types';
import { ForbiddenError } from '../../../../src/libs/errors/http.errors';
import { setIdentityPort } from '../../../../src/libs/repositories/identity';
import { setGroupRepository } from '../../../../src/libs/repositories/group';
import { getOrgRepository } from '../../../../src/libs/repositories/org';
import { setActivityRepository } from '../../../../src/libs/repositories/activity';
import {
  getUserRepository,
  setUserRepository,
  type UserRepository,
} from '../../../../src/libs/repositories/user';
import { MongoUserRepository } from '../../../../src/libs/repositories/user/mongo';
import { JitProvisioningService } from '../../../../src/modules/auth/services/jit-provisioning.service';
import { UserController } from '../../../../src/modules/user_management/controller/users.controller';
import { ProjectFileAccessService } from '../../../../src/modules/user_management/services/project-file-access.service';
import { Users } from '../../../../src/modules/user_management/schema/users.schema';

const DAY_MS = 24 * 60 * 60 * 1000;
const MINUTE_MS = 60 * 1000;
const NOW = new Date('2026-11-20T12:00:00.000Z');
const ADDRESS = 'https://pipeshub.license.test';
const ORG = '507f1f77bcf86cd799439012';
const ADMIN_ID = '507f1f77bcf86cd799439011';
const at = (offsetMs: number, from: Date = NOW): Date =>
  new Date(from.getTime() + offsetMs);

/** A configuration store in memory that keeps values as JSON text, like the real one. */
class MemoryStore implements LicenseStore {
  data = new Map<string, string>();
  async read(key: string): Promise<unknown> {
    const value = this.data.get(key);
    return value === undefined ? null : JSON.parse(value);
  }
  async write(key: string, value: unknown): Promise<void> {
    this.data.set(key, JSON.stringify(value));
  }
  /** In one step, as the real store's compare-and-set. */
  async update(key: string, next: (current: unknown) => unknown): Promise<void> {
    const value = this.data.get(key);
    const changed = next(value === undefined ? null : JSON.parse(value));
    if (changed !== undefined) this.data.set(key, JSON.stringify(changed));
  }
  overSince(): unknown {
    const value = this.data.get(SEAT_LIMIT_KEY);
    return value === undefined ? undefined : JSON.parse(value).overSince;
  }
}

describe('licence seat limit', () => {
  let privateKey: KeyObject;
  let restoreKeys: () => void;
  let previousAddress: string | undefined;
  let store: MemoryStore;
  let restoreRunningClock: () => void;

  const install = async (
    seats: LicensePayload['seats'],
    type: LicensePayload['type'] = 'pro',
    around: Date = NOW,
  ): Promise<void> => {
    const license: LicensePayload = {
      version: 1,
      licenseId: `lic_seats_${String(seats)}`,
      licensee: 'Example Org',
      type,
      seats,
      startDate: at(-DAY_MS, around).toISOString(),
      endDate: at(90 * DAY_MS, around).toISOString(),
      issuedAt: at(-DAY_MS, around).toISOString(),
      url: ADDRESS,
    };
    await store.write(LICENSE_FILES_KEY, {
      licenses: [
        {
          format: LICENSE_FORMAT,
          keyId: 'test-key',
          license,
          signature: sign(
            null,
            licenseSigningInput(license),
            privateKey,
          ).toString('base64url'),
        },
      ],
    });
  };

  const people = (n: number) => async () => n;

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

  beforeEach(() => {
    store = new MemoryStore();
    // Time passes as each check's clock says.
    restoreRunningClock = useRunningClockForTesting((wall) => wall.getTime());
  });

  afterEach(() => restoreRunningClock());

  describe('the seat state, with a clock passed in', () => {
    it('under the limit: no warning, and the free seats can be filled', async () => {
      await install(10);
      const limit = await checkSeats(store, people(9), NOW);
      expect(limit).to.deep.include({
        seats: 10,
        used: 9,
        over: 0,
        overSince: null,
        refusing: false,
      });
      expect(seatRoom(limit)).to.equal(1);
      expect(store.overSince()).to.equal(undefined);
    });

    it('exactly at the limit (the 10-seat development key): no warning, and nobody more can be added', async () => {
      await install(10, 'development');
      const limit = await checkSeats(store, people(10), NOW);
      expect(limit).to.deep.include({
        over: 0,
        overSince: null,
        refusing: false,
      });
      expect(seatRoom(limit)).to.equal(0);
    });

    it('one over: stores when, and the paid features go on for 14 days; nobody can be added', async () => {
      await install(10);
      const limit = await checkSeats(store, people(11), NOW);
      expect(limit).to.deep.include({
        over: 1,
        overSince: NOW.toISOString(),
        refuseFrom: at(SEAT_WARNING_DAYS * DAY_MS).toISOString(),
        daysLeft: 14,
        refusing: false,
      });
      expect(seatRoom(limit)).to.equal(0);
      expect(store.overSince()).to.equal(NOW.toISOString());
    });

    it('day 13, 23 h 59 m: the paid features still run, and the first time over is kept', async () => {
      await install(10);
      await checkSeats(store, people(11), NOW);
      const limit = await checkSeats(
        store,
        people(12),
        at(14 * DAY_MS - MINUTE_MS),
      );
      expect(limit).to.deep.include({
        overSince: NOW.toISOString(),
        daysLeft: 1,
        refusing: false,
      });
    });

    it('a first time over dated by a wrong clock starts again from now', async () => {
      await install(10);
      await store.write(SEAT_LIMIT_KEY, {
        overSince: at(40 * DAY_MS).toISOString(),
      });
      expect(await checkSeats(store, people(11), NOW)).to.deep.include({
        overSince: NOW.toISOString(),
        daysLeft: SEAT_WARNING_DAYS,
      });
      expect(store.overSince()).to.equal(NOW.toISOString());
    });

    it('day 14: the paid features stop', async () => {
      await install(10);
      await checkSeats(store, people(11), NOW);
      const limit = await checkSeats(store, people(11), at(14 * DAY_MS));
      expect(limit).to.deep.include({ daysLeft: 0, refusing: true });
      expect(seatRoom(limit)).to.equal(0);
    });

    it('day 14, then the clock set back three days: the paid features stay stopped', async () => {
      await install(10);
      await checkSeats(store, people(11), NOW);
      // The periodic check at day 14 saves the clock mark the seat check then counts from.
      await publishPermissionSync(store, () => at(14 * DAY_MS));
      const limit = await checkSeats(store, people(11), at(11 * DAY_MS));
      expect(limit).to.deep.include({ daysLeft: 0, refusing: true });
      expect(seatRoom(limit)).to.equal(0);
    });

    it('back within: nothing is refused or stopped', async () => {
      await install(10);
      await checkSeats(store, people(11), NOW);
      const limit = await checkSeats(store, people(8), at(5 * DAY_MS));
      expect(limit).to.deep.include({
        over: 0,
        overSince: null,
        refuseFrom: null,
        daysLeft: null,
        refusing: false,
      });
      expect(seatRoom(limit)).to.equal(2);
      expect(storedOverSince(await store.read(SEAT_LIMIT_KEY))).to.equal(null);
    });

    it('back within after the paid features stopped: the connectors are told at once', async () => {
      await store.write(UPGRADE_KEY, {
        upgradedAt: at(-DAY_MS).toISOString(),
        affected: false,
      });
      await install(10);
      await checkSeats(store, people(11), NOW);
      const later = at(15 * DAY_MS);
      await publishPermissionSync(store, () => later);
      expect(await store.read(PERMISSION_SYNC_LICENCE_KEY)).to.deep.include({
        allowed: false,
      });
      await checkSeats(store, people(10), later);
      expect(await store.read(PERMISSION_SYNC_LICENCE_KEY)).to.deep.include({
        allowed: true,
      });
    });

    it('over again: a new 14 days from the new time', async () => {
      await install(10);
      await checkSeats(store, people(11), NOW);
      await checkSeats(store, people(10), at(7 * DAY_MS));
      const again = at(21 * DAY_MS);
      const limit = await checkSeats(store, people(11), again);
      expect(limit).to.deep.include({
        overSince: again.toISOString(),
        daysLeft: 14,
        refusing: false,
      });
      expect(
        (await checkSeats(store, people(11), at(35 * DAY_MS - MINUTE_MS)))
          ?.refusing,
      ).to.equal(false);
      expect(
        (await checkSeats(store, people(11), at(35 * DAY_MS)))?.refusing,
      ).to.equal(true);
    });

    it('unlimited seats never limit, and people are not counted', async () => {
      await install('unlimited');
      const count = sinon.stub().resolves(100_000);
      expect(await checkSeats(store, count, NOW)).to.equal(null);
      expect(count.called).to.equal(false);
    });

    it('no licence: no limit, people are not counted, and a stale time is cleared', async () => {
      await store.write(SEAT_LIMIT_KEY, {
        overSince: at(-30 * DAY_MS).toISOString(),
      });
      const count = sinon.stub().resolves(500);
      const limit = await checkSeats(store, count, NOW);
      expect(limit).to.equal(null);
      expect(seatRoom(limit)).to.equal(Infinity);
      expect(count.called).to.equal(false);
      expect(store.overSince()).to.equal(null);
    });
  });

  describe('who counts', () => {
    afterEach(() => sinon.restore());

    it('service accounts hold no seat; removed accounts do not count, invited ones do', async () => {
      expect(SERVICE_ACCOUNTS_HOLD_SEATS).to.equal(false);
      const countDocuments = sinon
        .stub(Users, 'countDocuments')
        .resolves(3 as never);
      expect(await new MongoUserRepository().countLive(ORG, false)).to.equal(3);
      expect(countDocuments.firstCall.args[0]).to.deep.equal({
        orgId: ORG,
        isDeleted: { $ne: true },
        kind: { $ne: 'service' },
      });
      await new MongoUserRepository().countLive(ORG, true);
      expect(countDocuments.secondCall.args[0]).to.deep.equal({
        orgId: ORG,
        isDeleted: { $ne: true },
      });
    });
  });

  describe('the paths that add people, once new users are refused', () => {
    type Row = {
      _id: string;
      orgId: string;
      email: string;
      isDeleted: boolean;
      hasLoggedIn: boolean;
      role: string;
      kind: string;
      deletedAt?: Date;
    };
    let rows: Row[];
    let created: string[];
    let restored: string[];
    let nextId: number;

    const row = (email: string, extra: Partial<Row> = {}): Row => ({
      _id: `u${String(nextId++)}`,
      orgId: ORG,
      email,
      isDeleted: false,
      hasLoggedIn: true,
      role: 'member',
      kind: 'human',
      ...extra,
    });
    const live = () => rows.filter((u) => !u.isDeleted && u.kind !== 'service');

    /** A licence of `seats` around the real clock, over since `overDaysAgo` days (null: no time stored). */
    const seatsFull = async (
      overDaysAgo: number | null,
      seats = 2,
    ): Promise<void> => {
      await install(seats, 'pro', new Date());
      if (overDaysAgo !== null) {
        await store.write(SEAT_LIMIT_KEY, {
          overSince: at(-overDaysAgo * DAY_MS, new Date()).toISOString(),
        });
      }
    };

    const controller = () =>
      new UserController(
        { scopedJwtSecret: 'test-secret' } as never,
        { sendMail: sinon.stub().resolves({ statusCode: 200 }) } as never,
        {
          passwordMethodEnabled: sinon.stub().resolves({
            statusCode: 200,
            data: { isPasswordAuthEnabled: false },
          }),
        } as never,
        {
          info: sinon.stub(),
          warn: sinon.stub(),
          error: sinon.stub(),
          debug: sinon.stub(),
        } as never,
        {
          start: sinon.stub().resolves(),
          stop: sinon.stub().resolves(),
          publishEvent: sinon.stub().resolves(),
        } as never,
        {
          start: sinon.stub().resolves(),
          publishEvent: sinon.stub().resolves(),
        } as never,
      );
    const invite = (emails: string[], byAdmin = true) =>
      (
        controller() as unknown as {
          processInvites: (
            emails: string[],
            groupIds: undefined,
            orgId: string,
            inviterName: string,
            org: null,
            inviteRole: 'member',
            inviterUserId: string,
            mayRestore: () => Promise<boolean>,
          ) => Promise<{
            invited: number;
            restored: number;
            reinvited: number;
            refused: string[];
            refusedReason?: string;
          }>;
        }
      ).processInvites(emails, undefined, ORG, 'Admin', null, 'member', 'u1', () =>
        Promise.resolve(byAdmin),
      );

    beforeEach(() => {
      nextId = 1;
      created = [];
      restored = [];
      rows = [
        row('admin@example.com', { role: 'admin' }),
        row('member@example.com'),
        row('invited@example.com', { hasLoggedIn: false }),
        row('gone@example.com', { isDeleted: true }),
        row('bot@service.pipeshub.internal', { kind: 'service' }),
      ];
      setLicenseStore(store);
      // As app.ts does at start-up with the edition boot's guard.
      setSeatGuard(licenseEditionBoot.seatGuard);
      setUserRepository({
        countLive: async (_org: string, withServiceAccounts: boolean) =>
          rows.filter(
            (u) =>
              !u.isDeleted && (withServiceAccounts || u.kind !== 'service'),
          ).length,
        existsLiveEmail: async (email: string) =>
          rows.some((u) => u.email === email && !u.isDeleted),
        hasRemovedAccount: async (_org: string, email: string) =>
          rows.some((u) => u.email === email && u.isDeleted),
        getRoleSnapshot: async (_org: string, id: string) =>
          id === ADMIN_ID ? { role: 'admin', kind: 'human' } : null,
        listByEmails: async (_org: string, emails: string[]) =>
          rows.filter((u) => emails.includes(u.email)).map((u) => ({ ...u })),
        create: async (_org: string, fields: { email: string }) => {
          const u = row(fields.email);
          rows.push(u);
          created.push(u.email);
          return { ...u };
        },
        createMany: async (_org: string, list: Array<{ email: string }>) =>
          list.map((fields) => {
            const u = row(fields.email, { hasLoggedIn: false });
            rows.push(u);
            created.push(u.email);
            return { ...u };
          }),
        // nobody here has anything to close: the close step has its own tests
        prepareReturn: async () => [],
        restoreByEmails: async (_org: string, emails: string[]) =>
          rows
            .filter((u) => emails.includes(u.email) && u.isDeleted)
            .map((u) => {
              u.isDeleted = false;
              restored.push(u.email);
              return { ...u };
            }),
      } as unknown as UserRepository);
      setIdentityPort({
        oldestOrgId: async () => ORG,
        blockedUserIds: async () => [],
      } as never);
      setGroupRepository({ addToEveryone: async () => undefined } as never);
      setActivityRepository({ recordMany: async () => undefined } as never);
      sinon.stub(ProjectFileAccessService, 'endForRestore').resolves();
    });

    afterEach(() => {
      sinon.restore();
      setLicenseStore(null);
      setSeatGuard();
      setUserRepository();
      setIdentityPort();
      setGroupRepository();
      setActivityRepository();
    });

    it('the refusal names one user in the singular', () => {
      expect(seatRefusal(1)).to.match(/^Your license covers 1 user\. /);
      expect(seatRefusal(2)).to.match(/^Your license covers 2 users\. /);
    });

    it('a bulk add beyond the free seats fills them in the order given and refuses the rest', async () => {
      // Three people on four seats.
      await seatsFull(null, 4);
      const result = await invite(['new1@example.com', 'new2@example.com']);
      expect(result).to.deep.include({
        invited: 1,
        refused: ['new2@example.com'],
        refusedReason:
          'Your license covers 4 users. Remove users or add seats to invite more.',
      });
      expect(live()).to.have.length(4);
      expect(await installSeats(store)).to.deep.include({ used: 4, over: 0 });
      expect(store.overSince()).to.equal(undefined);
    });

    it('a bulk add with no free seat: re-invites go out, new and removed addresses are refused whole', async () => {
      await seatsFull(15);
      const result = await invite([
        'invited@example.com',
        'new1@example.com',
        'gone@example.com',
      ]);
      expect(result).to.deep.include({
        invited: 0,
        restored: 0,
        reinvited: 1,
        refused: ['new1@example.com', 'gone@example.com'],
        refusedReason:
          'Your license covers 2 users. Remove users or add seats to invite more.',
      });
      expect(created).to.deep.equal([]);
      expect(restored).to.deep.equal([]);
    });

    it('a restore takes a seat too: refused with none free, allowed with one', async () => {
      await seatsFull(null, 3);
      expect((await invite(['gone@example.com'])).refused).to.deep.equal([
        'gone@example.com',
      ]);
      expect(restored).to.deep.equal([]);

      await seatsFull(null, 4);
      expect((await invite(['gone@example.com'])).restored).to.equal(1);
      expect(restored).to.deep.equal(['gone@example.com']);
    });

    it('a restore refused because the last seat went meanwhile records nothing for the person', async () => {
      const recordMany = sinon.stub().resolves();
      setActivityRepository({ recordMany } as never);
      await seatsFull(null, 4);
      const limited = getSeatGuard();
      let looks = 0;
      // Free when the invite looks, taken by the moment it writes, and still taken when it looks again.
      setSeatGuard({
        ...limited,
        check: async () => ({ ...(await limited.check()), room: looks++ === 0 ? 1 : 0 }),
      });
      expect((await invite(['gone@example.com'])).refused).to.deep.equal(['gone@example.com']);
      expect(looks).to.be.greaterThan(2);
      expect(recordMany.called).to.equal(false);
      setSeatGuard(limited);

      expect((await invite(['gone@example.com'])).restored).to.equal(1);
      expect(recordMany.calledOnce).to.equal(true);
    });

    it('two invites for one removed person: the second, which waited, finds a live account and leaves it alone', async () => {
      const recordMany = sinon.stub().resolves();
      setActivityRepository({ recordMany } as never);
      await seatsFull(null, 9);
      const both = await Promise.all([invite(['gone@example.com']), invite(['gone@example.com'])]);
      expect(both.map((result) => result.restored).sort()).to.deep.equal([0, 1]);
      expect(restored).to.deep.equal(['gone@example.com']);
      // A second record would end the sessions of a person who is back already.
      expect(recordMany.calledOnce).to.equal(true);
    });

    for (const [change, during, expected] of [
      ['removed anew', (u: Row) => void (u.deletedAt = new Date(2)), { ended: 2, restored: 1 }],
      ['erased', (u: Row) => void rows.splice(rows.indexOf(u), 1), { ended: 1, restored: 0 }],
    ] as const) {
      it(`a person ${change} while their invite waits: it starts over from the account as it is now`, async () => {
        await seatsFull(null, 9);
        const gone = rows.find((u) => u.email === 'gone@example.com')!;
        gone.deletedAt = new Date(1);
        const limited = getSeatGuard();
        let waited = false;
        setSeatGuard({
          ...limited,
          oneAtATime: (add) => {
            if (!waited) during(gone);
            waited = true;
            return limited.oneAtATime(add);
          },
        });
        const result = await invite(['gone@example.com']);
        expect(result.restored).to.equal(expected.restored);
        // What an earlier removal left is ended for the removal that is undone, not only for the one read first.
        expect((ProjectFileAccessService.endForRestore as sinon.SinonStub).callCount).to.equal(expected.ended);
        expect(created).to.deep.equal(expected.restored ? [] : ['gone@example.com']);
      });
    }

    it('only an admin brings a removed person back: a member\'s invite leaves them out and says why', async () => {
      await seatsFull(null, 9);
      const result = await invite(['gone@example.com', 'new1@example.com'], false);
      expect(result).to.deep.include({
        invited: 1,
        restored: 0,
        refused: ['gone@example.com'],
        refusedReason:
          'Only an admin can bring back a person who was removed. Ask an admin to invite them.',
      });
      expect(restored).to.deep.equal([]);
      expect((await invite(['gone@example.com'])).restored).to.equal(1);
    });

    it('addManyUsers answers 403 with the plain message when every address is refused', async () => {
      await seatsFull(15);
      const next = sinon.stub();
      sinon.stub(getOrgRepository(), 'getLive').resolves(null);
      await controller().addManyUsers(
        {
          user: { userId: ADMIN_ID, orgId: ORG, fullName: 'Admin' },
          body: { emails: ['new1@example.com'] },
        } as never,
        { status: sinon.stub().returnsThis(), json: sinon.stub() } as never,
        next,
      );
      const error = next.firstCall.args[0] as Error;
      expect(error).to.be.instanceOf(ForbiddenError);
      expect(error.message).to.equal(
        'Your license covers 2 users. Remove users or add seats to invite more.',
      );
    });

    it('addManyUsers says how many were refused even when the invitation mails fail, without their addresses (it is logged)', async () => {
      await seatsFull(15);
      const next = sinon.stub();
      sinon.stub(getOrgRepository(), 'getLive').resolves(null);
      const users = controller();
      sinon.stub(users as unknown as { sendInviteMail: () => Promise<number> }, 'sendInviteMail').resolves(500);
      await users.addManyUsers(
        {
          user: { userId: ADMIN_ID, orgId: ORG, fullName: 'Admin' },
          body: { emails: ['invited@example.com', 'new1@example.com'] },
        } as never,
        { status: sinon.stub().returnsThis(), json: sinon.stub() } as never,
        next,
      );
      expect((next.firstCall.args[0] as Error).message).to.match(
        /^[^@]*invitations[^@]* Not added: 1\. Your license covers 2 users\.[^@]*$/,
      );
    });

    it('people added at the same moment, in every way there is, never share the last free seats', async () => {
      // Three people on five seats, and a database that takes a moment to write.
      await seatsFull(null, 5);
      const users = getUserRepository();
      const slow =
        <A extends unknown[], T>(write: (...args: A) => Promise<T>) =>
        async (...args: A): Promise<T> => {
          await new Promise((resolve) => setTimeout(resolve, 10));
          return write(...args);
        };
      setUserRepository({
        ...users,
        create: slow(users.create),
        createMany: slow(users.createMany),
      } as UserRepository);
      const failures: Error[] = [];
      const createOne = (email: string): Promise<void> =>
        controller().createUser(
          { user: { userId: 'u1', orgId: ORG }, body: { email, fullName: 'New' } } as never,
          { status: sinon.stub().returnsThis(), json: sinon.stub() } as never,
          (error?: unknown) => {
            if (error) failures.push(error as Error);
          },
        );
      const [, , , first, second] = await Promise.all([
        createOne('one@example.com'),
        createOne('two@example.com'),
        createOne('three@example.com'),
        invite(['four@example.com', 'five@example.com']),
        invite(['six@example.com']),
      ]);
      expect(live()).to.have.length(5);
      expect(created).to.have.length(2);
      expect(failures.length + (first?.refused.length ?? 0) + (second?.refused.length ?? 0)).to.equal(4);
      for (const error of failures) expect(error).to.be.instanceOf(ForbiddenError);
      expect(await installSeats(store)).to.deep.include({ used: 5, over: 0 });
    });

    it('waits for an add under way however long it takes, and takes over from a server that stopped', async () => {
      await seatsFull(null, 5);
      const turnMs = 150;
      const order: string[] = [];
      const add = (name: string, takesMs: number) =>
        addInTurn(
          store,
          async () => {
            order.push(`${name} starts`);
            await new Promise((resolve) => setTimeout(resolve, takesMs));
            order.push(`${name} ends`);
          },
          turnMs,
        );
      // Over three times as long as a turn that nobody renews.
      const slow = add('slow', 500);
      await new Promise((resolve) => setTimeout(resolve, 20));
      await Promise.all([slow, add('next', 0)]);
      expect(order).to.deep.equal(['slow starts', 'slow ends', 'next starts', 'next ends']);
      expect(await store.read(SEAT_TURN_KEY)).to.deep.equal({ by: null, renewed: 0 });

      await store.write(SEAT_TURN_KEY, { by: 'stopped', renewed: 7 });
      const from = performance.now();
      await add('after', 0);
      expect(performance.now() - from).to.be.at.least(turnMs);
      expect(await store.read(SEAT_TURN_KEY)).to.deep.equal({ by: null, renewed: 0 });
    });

    it('gives its turn back when the add fails', async () => {
      await seatsFull(null, 5);
      let error: unknown;
      try {
        await addInTurn(store, () => Promise.reject(new Error('database down')));
      } catch (caught) {
        error = caught;
      }
      expect((error as Error).message).to.equal('database down');
      expect(await store.read(SEAT_TURN_KEY)).to.deep.equal({ by: null, renewed: 0 });
    });

    it('tells a member whose invite finds no free seat to ask an admin, also when the last one goes meanwhile', async () => {
      // One seat is free whenever the invite looks, and taken each time by the moment it writes.
      const limited = getSeatGuard();
      let looks = 0;
      setSeatGuard({
        ...limited,
        check: async () => ({ ...(await limited.check()), room: looks++ % 2 === 0 ? 1 : 0 }),
      });
      await seatsFull(null, 3);
      let error: unknown;
      await invite(['new1@example.com'], false).catch((caught) => (error = caught));
      expect((error as Error).message).to.equal(SEAT_REFUSAL_AT_SIGN_IN);
      setSeatGuard(limited);

      expect(await invite(['new1@example.com'], false)).to.deep.include({
        refused: ['new1@example.com'],
        refusedReason: SEAT_REFUSAL_AT_SIGN_IN,
      });
    });

    it('creating one user is refused with no free seat, and nothing is written', async () => {
      await seatsFull(null, 3);
      const next = sinon.stub();
      await controller().createUser(
        {
          user: { userId: 'u1', orgId: ORG },
          body: { email: 'new1@example.com', fullName: 'New One' },
        } as never,
        { status: sinon.stub().returnsThis(), json: sinon.stub() } as never,
        next,
      );
      expect(next.firstCall.args[0]).to.be.instanceOf(ForbiddenError);
      expect(created).to.deep.equal([]);
    });

    describe('recreating a removed sample account', () => {
      const SAMPLE = 'alice@acme-demo.example';
      let credentialsDeleted: string[];
      const removedIds = (): string[] =>
        rows.filter((u) => u.email === SAMPLE && u.isDeleted).map((u) => u._id);

      beforeEach(() => {
        credentialsDeleted = [];
        rows.push(row(SAMPLE, { isDeleted: true }));
        const users = getUserRepository();
        Object.assign(users, {
          listRemovedIdsByEmail: async (_org: string, email: string) =>
            rows
              .filter((u) => u.email === email && u.isDeleted)
              .map((u) => u._id),
          releaseRemovedAddress: async (
            _org: string,
            id: string,
            _email: string,
            to: string,
          ) => {
            const found = rows.find((u) => u._id === id && u.isDeleted);
            if (found) found.email = to;
            return found ?? null;
          },
        });
        setIdentityPort({
          oldestOrgId: async () => ORG,
          blockedUserIds: async () => [],
          deleteForUser: async (id: string) => {
            credentialsDeleted.push(id);
          },
        } as never);
      });

      const createSample = async (): Promise<unknown> => {
        const next = sinon.stub();
        await controller().createUser(
          {
            user: { userId: 'u1', orgId: ORG },
            body: { email: SAMPLE, fullName: 'Alice' },
          } as never,
          { status: sinon.stub().returnsThis(), json: sinon.stub() } as never,
          next,
        );
        return next.firstCall?.args[0];
      };

      it('once refused, keeps the removed row and its credentials', async () => {
        await seatsFull(15);
        const before = await getUserRepository().listRemovedIdsByEmail(
          ORG,
          SAMPLE,
        );
        expect(before).to.have.length(1);
        expect(await createSample()).to.be.instanceOf(ForbiddenError);
        expect(
          await getUserRepository().listRemovedIdsByEmail(ORG, SAMPLE),
        ).to.deep.equal(before);
        expect(credentialsDeleted).to.deep.equal([]);
        expect(created).to.deep.equal([]);
      });

      it('refused because the last seat went meanwhile, keeps the removed row and its credentials', async () => {
        // Three people on four seats, and another add that is still writing when this one starts.
        await seatsFull(null, 4);
        const before = removedIds();
        const other = addWithSeats(1, 'admin', async () => {
          await new Promise((resolve) => setTimeout(resolve, 60));
          rows.push(row('other@example.com'));
        });
        await new Promise((resolve) => setTimeout(resolve, 10));
        expect(await createSample()).to.be.instanceOf(ForbiddenError);
        await other;
        expect(removedIds()).to.deep.equal(before);
        expect(credentialsDeleted).to.deep.equal([]);
        expect(created).to.deep.equal([]);
      });

      it('when the seat check throws, keeps the removed row and its credentials', async () => {
        await seatsFull(null);
        sinon.stub(store, 'read').rejects(new Error('store down'));
        const before = removedIds();
        expect(await createSample()).to.be.instanceOf(Error);
        expect(
          await getUserRepository().listRemovedIdsByEmail(ORG, SAMPLE),
        ).to.deep.equal(before);
        expect(credentialsDeleted).to.deep.equal([]);
        expect(created).to.deep.equal([]);
      });
    });

    it('JIT sign-in is refused with no free seat, with words for the person signing in', async () => {
      await seatsFull(null, 3);
      const jit = new JitProvisioningService(
        { error: sinon.stub() } as never,
        {
          start: sinon.stub().resolves(),
          stop: sinon.stub().resolves(),
          publishEvent: sinon.stub().resolves(),
        } as never,
      );
      let error: unknown;
      try {
        await jit.provisionUser(
          'new1@example.com',
          { fullName: 'New One' },
          ORG,
          'google',
        );
      } catch (caught) {
        error = caught;
      }
      expect(error).to.be.instanceOf(ForbiddenError);
      expect((error as Error).message).to.equal(SEAT_REFUSAL_AT_SIGN_IN);
      expect(created).to.deep.equal([]);
    });

    it('JIT sign-in with a free seat creates the account', async () => {
      await seatsFull(null, 4);
      const jit = new JitProvisioningService(
        { error: sinon.stub() } as never,
        {
          start: sinon.stub().resolves(),
          stop: sinon.stub().resolves(),
          publishEvent: sinon.stub().resolves(),
        } as never,
      );
      await jit.provisionUser(
        'new1@example.com',
        { fullName: 'New One' },
        ORG,
        'google',
      );
      expect(created).to.deep.equal(['new1@example.com']);
    });

    it('the licence edition boot supplies the licence guard', () => {
      expect(licenseEditionBoot.seatGuard).to.equal(licenceSeatGuard);
    });

    it('service accounts are not counted toward the seats', async () => {
      await seatsFull(null);
      // admin, member and invited: 3 people; the bot and the removed account do not count.
      expect((await installSeats(store))?.used).to.equal(3);
    });
  });
});
