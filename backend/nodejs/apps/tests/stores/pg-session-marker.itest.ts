/**
 * What the PostgreSQL stores write for the Python services, which read from the shared key-value store when an account's
 * session last ended (and an organisation's): an activity that ends a session, a membership that ends, an organisation
 * that is removed. Each record carries the time the database gave the row, only the latest time is kept, and a store
 * that cannot be written to does not fail the write. A skip is a failure in CI (pg-stores).
 */
import 'reflect-metadata';
import { expect } from 'chai';
import { inOrg } from './pg-store-harness';
import { PgActivityRepository } from '../../src/libs/repositories/activity/pg';
import { PgUnitOfWork } from '../../src/libs/repositories/pg';
import { PgOrgRepository } from '../../src/libs/repositories/org/pg';
import { PgUserRepository } from '../../src/libs/repositories/user/pg';
import {
  MEMBERSHIP_ENDED,
  ORG_REMOVED,
  markerTime,
  orgSessionEndedKey,
  sessionEndedKey,
  setSessionEndedReader,
  setSessionEndedWriter,
} from '../../src/libs/utils/session-ended-marker';
import { SESSION_INVALIDATING_ACTIVITIES } from '../../src/libs/utils/userActivities.utils';
import { ACTIVITY_SPEC, IdentityWorld, ORG_SPEC, USER_SPEC } from './pg-identity-harness';
import { OrgLedger, PG_BINS, PgStack, haveStack, newId, startPgStack } from './pg-store-harness';

const suite = haveStack ? describe : describe.skip;

for (const bin of PG_BINS.length ? PG_BINS : ['none']) {
  suite(`PostgreSQL session-end records for the Python services (${bin}) behind PgBouncer`, function () {
    this.timeout(180_000);
    let stack: PgStack;
    const world = new IdentityWorld(undefined as never, new OrgLedger());
    const activities = world.scoped(new PgActivityRepository(), ACTIVITY_SPEC);
    const users = world.scoped(new PgUserRepository(), USER_SPEC);
    const orgs = world.scoped(new PgOrgRepository(), ORG_SPEC);
    let kv: Map<string, string>;
    let writes: Array<{ key: string; value: string }>;
    let n = 0;
    const email = (): string => `m${process.pid}x${Date.now()}x${n++}@example.com`;

    before(async () => {
      stack = await startPgStack(bin, 'session_marker', {});
      world.stack = stack;
    });
    after(async () => {
      setSessionEndedWriter();
      setSessionEndedReader();
      await stack?.stop();
    });
    beforeEach(() => {
      kv = new Map();
      writes = [];
      setSessionEndedReader(async (key) => kv.get(key) ?? null);
      setSessionEndedWriter(async (key, value) => {
        kv.set(key, value);
        writes.push({ key, value });
      });
    });

    const createdAt = async (org: string, uid: string, type: string): Promise<number> => {
      const r = await stack.admin((c) =>
        c.query('SELECT created_at FROM identity.user_activities WHERE org_id = $1 AND user_id = $2 AND activity_type = $3', [org, uid, type]),
      );
      expect(r.rows).to.have.length(1);
      return (r.rows[0].created_at as Date).getTime();
    };

    it('a LOGOUT writes <prefix><org>/<user> = {at: the row time, type: LOGOUT}', async () => {
      const org = await world.newOrg();
      const uid = newId();
      await activities.record({ userId: uid, orgId: org, ipAddress: 'ip', activityType: 'LOGOUT' });
      expect(writes).to.have.length(1);
      expect(writes[0]!.key).to.equal(sessionEndedKey(org, uid));
      expect(writes[0]!.key).to.equal(`/services/platform/sessionEnded/${org}/${uid}`);
      const v = JSON.parse(writes[0]!.value);
      expect(v.type).to.equal('LOGOUT');
      expect(v.at).to.equal(await createdAt(org, uid, 'LOGOUT'));
    });

    for (const t of SESSION_INVALIDATING_ACTIVITIES.filter((x) => x !== 'LOGOUT')) {
      it(`${t} writes the record with its type`, async () => {
        const org = await world.newOrg();
        const uid = newId();
        await activities.record({ userId: uid, orgId: org, ipAddress: 'ip', activityType: t });
        expect(writes.map((w) => [w.key, JSON.parse(w.value).type])).to.deep.equal([[sessionEndedKey(org, uid), t]]);
      });
    }

    it('LOGIN and REFRESH TOKEN write no record', async () => {
      const org = await world.newOrg();
      const uid = newId();
      await activities.recordMany([
        { userId: uid, orgId: org, ipAddress: 'ip', activityType: 'LOGIN' },
        { userId: uid, orgId: org, ipAddress: 'ip', activityType: 'REFRESH TOKEN' },
      ]);
      expect(writes).to.deep.equal([]);
    });

    it("a batch writes one key per (org, user), never another org's or user's", async () => {
      const org = await world.newOrg();
      const a = newId();
      const b = newId();
      await activities.recordMany([
        { userId: a, orgId: org, ipAddress: 'ip', activityType: 'LOGOUT' },
        { userId: b, orgId: org, ipAddress: 'ip', activityType: 'LOGIN' },
      ]);
      expect(writes.map((w) => w.key)).to.deep.equal([sessionEndedKey(org, a)]);
    });

    it('a later event is not replaced by an earlier one recorded after it', async () => {
      const org = await world.newOrg();
      const uid = newId();
      kv.set(sessionEndedKey(org, uid), JSON.stringify({ at: Date.now() + 3_600_000, type: 'ROLE CHANGED' }));
      await activities.record({ userId: uid, orgId: org, ipAddress: 'ip', activityType: 'LOGOUT' });
      expect(writes).to.deep.equal([]);
      expect(JSON.parse(kv.get(sessionEndedKey(org, uid)) as string).type).to.equal('ROLE CHANGED');
    });

    // The record for the Python services is made once the unit that wrote the row has committed, and never when it rolls back:
    // otherwise Python would refuse a session this API still accepts.
    it('a write inside an outer unit that rolls back leaves no record', async () => {
      const org = await world.newOrg();
      const admin = await world.adminOf(org);
      const uid = newId();
      let error: unknown;
      await inOrg(
        org,
        async () => {
          try {
            await new PgUnitOfWork().run(async () => {
              await activities.record({ userId: uid, orgId: org, ipAddress: 'ip', activityType: 'LOGOUT' });
              expect(writes, 'nothing before the commit').to.deep.equal([]);
              throw new Error('abort the unit');
            });
          } catch (e) {
            error = e;
          }
        },
        admin,
      );
      expect((error as Error).message).to.equal('abort the unit');
      expect(writes).to.deep.equal([]);
      const rows = await stack.admin((c) => c.query('SELECT 1 FROM identity.user_activities WHERE org_id = $1 AND user_id = $2', [org, uid]));
      expect(rows.rows, 'the row went with the rollback').to.have.length(0);
    });

    it('a write inside an outer unit that commits is recorded once, after the commit', async () => {
      const org = await world.newOrg();
      const admin = await world.adminOf(org);
      const uid = newId();
      await inOrg(
        org,
        async () => {
          await new PgUnitOfWork().run(async () => {
            await activities.record({ userId: uid, orgId: org, ipAddress: 'ip', activityType: 'LOGOUT' });
            expect(writes, 'nothing before the commit').to.deep.equal([]);
          });
        },
        admin,
      );
      expect(writes.map((w) => w.key)).to.deep.equal([sessionEndedKey(org, uid)]);
    });

    it('an id given in upper case is recorded under the id as stored, the one the Python services look up', async () => {
      const org = await world.newOrg();
      const admin = await world.adminOf(org);
      const uid = newId();
      await activities.record({ userId: uid.toUpperCase(), orgId: org, ipAddress: 'ip', activityType: 'LOGOUT' });
      expect(writes.map((w) => w.key)).to.deep.equal([sessionEndedKey(org, uid)]);
      writes.length = 0;
      const person = await inOrg(org, () => users.create(org, { email: email(), fullName: 'Person' }), admin);
      await inOrg(org, () => users.markDeleted(org, person._id.toUpperCase(), { signedOut: true }), admin);
      expect(writes.map((w) => w.key)).to.include(sessionEndedKey(org, person._id));
      expect(writes.map((w) => w.key)).to.not.include(sessionEndedKey(org, person._id.toUpperCase()));
    });

    it('removing a user inside an outer unit that rolls back leaves no record', async () => {
      const org = await world.newOrg();
      const admin = await world.adminOf(org);
      const victim = await inOrg(org, () => users.create(org, { email: email(), fullName: 'Person' }), admin);
      await inOrg(
        org,
        async () => {
          await new PgUnitOfWork()
            .run(async () => {
              await users.markDeleted(org, victim._id, { signedOut: true });
              throw new Error('abort the unit');
            })
            .catch(() => undefined);
        },
        admin,
      );
      expect(writes).to.deep.equal([]);
    });

    // A person in several organisations has a row in each, and a sign-out or a password change records one for every
    // membership in one call. A unit belongs to one organisation, so the rows of the others are written in units of their own.
    describe('a call that carries rows for several organisations', () => {
      const rowsOf = async (org: string, uid: string): Promise<number> =>
        (await stack.admin((c) => c.query('SELECT 1 FROM identity.user_activities WHERE org_id = $1 AND user_id = $2', [org, uid]))).rows.length;

      it('writes every row and every record, whichever organisation is the caller\'s', async () => {
        const orgA = await world.newOrg();
        const orgB = await world.newOrg();
        const adminA = await world.adminOf(orgA);
        const uA = newId();
        const uB = newId();
        await inOrg(
          orgA,
          () =>
            new PgActivityRepository().recordMany([
              { userId: uA, orgId: orgA, ipAddress: 'ip', activityType: 'LOGOUT' },
              { userId: uB, orgId: orgB, ipAddress: 'ip', activityType: 'LOGOUT' },
            ]),
          adminA,
        );
        expect(await rowsOf(orgA, uA), 'the caller\'s own organisation').to.equal(1);
        expect(await rowsOf(orgB, uB), 'the other organisation').to.equal(1);
        expect(writes.map((w) => w.key).sort()).to.deep.equal([sessionEndedKey(orgA, uA), sessionEndedKey(orgB, uB)].sort());
      });

      it('does the same with three organisations and a caller that belongs to none of them', async () => {
        const orgs = [await world.newOrg(), await world.newOrg(), await world.newOrg()];
        const caller = await world.newOrg();
        const admin = await world.adminOf(caller);
        const uid = newId();
        await inOrg(
          caller,
          () => new PgActivityRepository().recordMany(orgs.map((o) => ({ userId: uid, orgId: o, ipAddress: 'ip', activityType: 'PASSWORD CHANGED' }))),
          admin,
        );
        for (const o of orgs) expect(await rowsOf(o, uid), o).to.equal(1);
        expect(writes).to.have.length(3);
      });

      it('a failing group does not leave the caller\'s own organisation, or the groups after it, unwritten', async () => {
        const orgA = await world.newOrg();
        const orgB = await world.newOrg();
        const orgC = await world.newOrg();
        const adminA = await world.adminOf(orgA);
        const uA = newId();
        const uC = newId();
        let error: unknown;
        await inOrg(
          orgA,
          async () => {
            try {
              await new PgActivityRepository().recordMany([
                // the failing group comes first
                { userId: 'not-an-id', orgId: orgB, ipAddress: 'ip', activityType: 'LOGOUT' },
                { userId: uA, orgId: orgA, ipAddress: 'ip', activityType: 'LOGOUT' },
                { userId: uC, orgId: orgC, ipAddress: 'ip', activityType: 'LOGOUT' },
              ]);
            } catch (e) {
              error = e;
            }
          },
          adminA,
        );
        expect(error, 'the failure is still raised').to.not.equal(undefined);
        expect(await rowsOf(orgA, uA), 'the caller\'s own organisation').to.equal(1);
        expect(await rowsOf(orgC, uC), 'the group after the failing one').to.equal(1);
        expect(writes.map((w) => w.key).sort()).to.deep.equal([sessionEndedKey(orgA, uA), sessionEndedKey(orgC, uC)].sort());
      });

      it('writes the caller\'s own organisation first, whatever order the rows come in', async () => {
        const orgA = await world.newOrg();
        const orgB = await world.newOrg();
        const orgC = await world.newOrg();
        const adminA = await world.adminOf(orgA);
        const uA = newId();
        const uB = newId();
        const uC = newId();
        await inOrg(
          orgA,
          async () => {
            await new PgActivityRepository().recordMany([
              // the caller's own organisation comes last
              { userId: uB, orgId: orgB, ipAddress: 'ip', activityType: 'LOGOUT' },
              { userId: uC, orgId: orgC, ipAddress: 'ip', activityType: 'LOGOUT' },
              { userId: uA, orgId: orgA, ipAddress: 'ip', activityType: 'LOGOUT' },
            ]);
          },
          adminA,
        );
        expect(writes.map((w) => w.key), 'the caller\'s organisation is written first, the others in the order given').to.deep.equal([
          sessionEndedKey(orgA, uA),
          sessionEndedKey(orgB, uB),
          sessionEndedKey(orgC, uC),
        ]);
      });

      it('inside the caller\'s unit: the other organisation is written on its own, the caller\'s with the unit', async () => {
        const orgA = await world.newOrg();
        const orgB = await world.newOrg();
        const adminA = await world.adminOf(orgA);
        const uA = newId();
        const uB = newId();
        await inOrg(
          orgA,
          async () => {
            await new PgUnitOfWork().run(async () => {
              await new PgActivityRepository().recordMany([
                { userId: uA, orgId: orgA, ipAddress: 'ip', activityType: 'LOGOUT' },
                { userId: uB, orgId: orgB, ipAddress: 'ip', activityType: 'LOGOUT' },
              ]);
            });
          },
          adminA,
        );
        expect(await rowsOf(orgA, uA)).to.equal(1);
        expect(await rowsOf(orgB, uB)).to.equal(1);
        expect(writes).to.have.length(2);
      });
    });

    it('a failing store does not fail the activity write, and the row is stored', async () => {
      setSessionEndedWriter(async () => {
        throw new Error('kv down');
      });
      const org = await world.newOrg();
      const uid = newId();
      await activities.record({ userId: uid, orgId: org, ipAddress: 'ip', activityType: 'LOGOUT' });
      expect(await createdAt(org, uid, 'LOGOUT')).to.be.a('number');
      expect((await activities.latestSessionEnding(uid, org))?.activityType).to.equal('LOGOUT');
    });

    it('removing a user ends their membership for the Python services, and nobody else', async () => {
      const org = await world.newOrg();
      const admin = await world.adminOf(org);
      const victim = await inOrg(org, () => users.create(org, { email: email(), fullName: 'Person' }), admin);
      const other = await inOrg(org, () => users.create(org, { email: email(), fullName: 'Other' }), admin);
      await inOrg(org, () => users.markDeleted(org, victim._id, { signedOut: true }), admin);
      expect(writes.map((w) => [w.key, JSON.parse(w.value).type])).to.deep.equal([[sessionEndedKey(org, victim._id), MEMBERSHIP_ENDED]]);
      expect(writes.some((w) => w.key === sessionEndedKey(org, other._id))).to.equal(false);
    });

    it('removing a user that is not there writes nothing', async () => {
      const org = await world.newOrg();
      const admin = await world.adminOf(org);
      await inOrg(org, () => users.markDeleted(org, newId()), admin);
      expect(writes).to.deep.equal([]);
    });

    it('a profile update that removes the user ends their membership, and one that does not leaves it', async () => {
      const org = await world.newOrg();
      const admin = await world.adminOf(org);
      const user = await inOrg(org, () => users.create(org, { email: email(), fullName: 'Person' }), admin);
      await inOrg(org, () => users.updateProfile(org, user._id, { fullName: 'Renamed' }), admin);
      expect(writes).to.deep.equal([]);
      await inOrg(org, () => users.updateProfile(org, user._id, { isDeleted: true }), admin);
      expect(writes.map((w) => JSON.parse(w.value).type)).to.deep.equal([MEMBERSHIP_ENDED]);
    });

    it('removing an organisation records it under its own key', async () => {
      const org = await world.newOrg();
      await inOrg(org, () => orgs.softDelete(org), await world.adminOf(org));
      expect(writes.map((w) => [w.key, JSON.parse(w.value).type])).to.deep.equal([[orgSessionEndedKey(org), ORG_REMOVED]]);
      expect(markerTime(kv.get(orgSessionEndedKey(org)))).to.be.greaterThan(0);
    });
  });
}
