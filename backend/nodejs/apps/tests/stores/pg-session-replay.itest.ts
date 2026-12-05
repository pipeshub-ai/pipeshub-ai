/**
 * The session-end records rewritten at start-up, read from the PostgreSQL rows: each organisation is read in its own unit, every key
 * carries only its own organisation, and a removed organisation or member is found by its change time. A skip is a failure in CI
 * (pg-stores).
 */
import 'reflect-metadata';
import { expect } from 'chai';
import { inOrg } from './pg-store-harness';
import { PgActivityRepository } from '../../src/libs/repositories/activity/pg';
import { PgIdentityPort } from '../../src/libs/repositories/identity/pg';
import { PgOrgRepository } from '../../src/libs/repositories/org/pg';
import { PgUserRepository } from '../../src/libs/repositories/user/pg';
import {
  MEMBERSHIP_ENDED,
  ORG_REMOVED,
  clearStrandedSessionEnds,
  orgSessionEndedKey,
  sessionEndedKey,
  setSessionEndedReader,
  setSessionEndedWriter,
} from '../../src/libs/utils/session-ended-marker';
import { erasedByNow, replaySessionEnds } from '../../src/libs/utils/session-end-replay';
import { setOrgEraseRepository } from '../../src/libs/repositories/org-erase';
import { PgOrgEraseRepository } from '../../src/libs/repositories/org-erase/pg';
import { ACTIVITY_SPEC, IdentityWorld, ORG_SPEC, USER_SPEC } from './pg-identity-harness';
import { OrgLedger, PG_BINS, PgStack, haveStack, newId, startPgStack } from './pg-store-harness';

const suite = haveStack ? describe : describe.skip;
const WINDOW = 24 * 3_600_000;

for (const bin of PG_BINS.length ? PG_BINS : ['none']) {
  suite(`PostgreSQL session-end replay (${bin}) behind PgBouncer`, function () {
    this.timeout(180_000);
    let stack: PgStack;
    const world = new IdentityWorld(undefined as never, new OrgLedger());
    const activityRepo = new PgActivityRepository();
    const userRepo = new PgUserRepository();
    const activities = world.scoped(activityRepo, ACTIVITY_SPEC);
    const users = world.scoped(userRepo, USER_SPEC);
    const orgs = world.scoped(new PgOrgRepository(), ORG_SPEC);
    const deps = { identity: new PgIdentityPort(), activities: activityRepo, users: userRepo };
    let kv: Map<string, string>;
    let n = 0;
    const email = (): string => `r${process.pid}x${Date.now()}x${n++}@example.com`;

    before(async () => {
      stack = await startPgStack(bin, 'session_replay', {});
      world.stack = stack;
    });
    after(async () => {
      setSessionEndedWriter();
      setSessionEndedReader();
      clearStrandedSessionEnds();
      await stack?.stop();
    });
    beforeEach(() => {
      kv = new Map();
      setSessionEndedReader(async (key) => kv.get(key) ?? null);
      setSessionEndedWriter(async (key, value) => {
        kv.set(key, value);
      });
    });

    const keysOf = (org: string): string[] => [...kv.keys()].filter((k) => k.includes(`/${org}/`)).sort();

    it('rewrites the records of two organisations, each under its own organisation only', async () => {
      const orgA = await world.newOrg();
      const orgB = await world.newOrg();
      const uid = newId();
      await activities.record({ userId: uid, orgId: orgA, ipAddress: 'ip', activityType: 'LOGOUT' });
      await activities.record({ userId: uid, orgId: orgB, ipAddress: 'ip', activityType: 'PASSWORD CHANGED' });
      const person = await inOrg(orgB, () => users.create(orgB, { email: email(), fullName: 'Person' }), await world.adminOf(orgB));
      await inOrg(orgB, () => users.markDeleted(orgB, person._id), await world.adminOf(orgB));
      const live = new Map(kv);
      kv.clear(); // the records held by the earlier process are gone
      const r = await replaySessionEnds(WINDOW, deps);
      expect(r.complete).to.equal(true);
      expect(keysOf(orgA)).to.deep.equal([sessionEndedKey(orgA, uid)]);
      expect(keysOf(orgB)).to.deep.equal([sessionEndedKey(orgB, person._id), sessionEndedKey(orgB, uid)].sort());
      expect(JSON.parse(kv.get(sessionEndedKey(orgA, uid))!)).to.deep.equal(JSON.parse(live.get(sessionEndedKey(orgA, uid))!));
      expect(JSON.parse(kv.get(sessionEndedKey(orgB, uid))!).type).to.equal('PASSWORD CHANGED');
      expect(JSON.parse(kv.get(sessionEndedKey(orgB, person._id))!).type).to.equal(MEMBERSHIP_ENDED);
    });

    it('rewrites a removed organisation under its organisation key, and reads no member of it', async () => {
      const org = await world.newOrg();
      await activities.record({ userId: newId(), orgId: org, ipAddress: 'ip', activityType: 'LOGOUT' });
      await inOrg(org, () => orgs.softDelete(org), await world.adminOf(org));
      kv.clear();
      const r = await replaySessionEnds(WINDOW, deps);
      expect(r.complete).to.equal(true);
      expect(keysOf(org)).to.deep.equal([orgSessionEndedKey(org)]);
      expect(JSON.parse(kv.get(orgSessionEndedKey(org))!).type).to.equal(ORG_REMOVED);
    });

    it('leaves out an organisation removed before the window', async () => {
      const org = await world.newOrg();
      await inOrg(org, () => orgs.softDelete(org), await world.adminOf(org));
      await stack.admin((c) => c.query("UPDATE identity.orgs SET updated_at = now() - interval '400 days', deleted_at = now() - interval '400 days' WHERE org_id = $1", [org]));
      kv.clear();
      await replaySessionEnds(WINDOW, deps);
      expect(keysOf(org)).to.deep.equal([]);
    });

    it('leaves out an organisation that was erased (its records go with the erase)', async () => {
      const org = await world.newOrg();
      await inOrg(org, () => orgs.softDelete(org), await world.adminOf(org));
      await stack.admin((c) =>
        c.query("UPDATE identity.orgs SET erase = jsonb_build_object('erasedAt', 1) WHERE org_id = $1", [org]),
      );
      kv.clear();
      await replaySessionEnds(WINDOW, deps);
      expect(keysOf(org)).to.deep.equal([]);
      expect((await deps.identity.orgsForSessionEnds(new Date(0))).map((r) => r.orgId)).to.not.include(org);
    });

    it('an organisation erased after it was listed gets no organisation record, and an erased one never hides a live one', async () => {
      setOrgEraseRepository(new PgOrgEraseRepository());
      try {
        const live = await world.newOrg();
        const gone = await world.newOrg();
        await activities.record({ userId: newId(), orgId: live, ipAddress: 'ip', activityType: 'LOGOUT' });
        await inOrg(gone, () => orgs.softDelete(gone), await world.adminOf(gone));
        const erase = (): Promise<unknown> =>
          stack.admin((c) => c.query("UPDATE identity.orgs SET erase = jsonb_build_object('erasedAt', 1) WHERE org_id = $1", [gone]));
        // listed as removed, then erased before its record is written
        const racing = {
          ...deps,
          identity: {
            orgsForSessionEnds: async (since: Date) => {
              const listed = await deps.identity.orgsForSessionEnds(since);
              expect(listed.map((r) => r.orgId)).to.include(gone);
              await erase();
              return listed;
            },
          },
          erased: erasedByNow,
        };
        kv.clear();
        const r = await replaySessionEnds(WINDOW, racing);
        expect(r.complete).to.equal(true);
        expect(keysOf(gone)).to.deep.equal([]);
        expect(keysOf(live).length).to.equal(1);
        // erased before the list: not listed, and the live organisation's record is written all the same
        kv.clear();
        await replaySessionEnds(WINDOW, { ...deps, erased: erasedByNow });
        expect(keysOf(gone)).to.deep.equal([]);
        expect(keysOf(live).length).to.equal(1);
      } finally {
        setOrgEraseRepository();
      }
    });

    it('the list of organisations returns ids, the removed flag and time only, for every live organisation', async () => {
      const live = await world.newOrg();
      const rows = await deps.identity.orgsForSessionEnds(new Date());
      expect(rows.find((r) => r.orgId === live)).to.deep.equal({ orgId: live, removedAt: null });
      expect(Object.keys(rows[0]!).sort()).to.deep.equal(['orgId', 'removedAt']);
    });

    it("one organisation's page never carries another organisation's rows (the unit is that organisation's)", async () => {
      const orgA = await world.newOrg();
      const orgB = await world.newOrg();
      const uid = newId();
      await activities.record({ userId: uid, orgId: orgA, ipAddress: 'ip', activityType: 'LOGOUT' });
      await activities.record({ userId: newId(), orgId: orgB, ipAddress: 'ip', activityType: 'LOGOUT' });
      const page = await inOrg(orgA, () => activityRepo.listSessionEndingPage(orgA, new Date(0), null, 100));
      expect(page.rows.map((r) => r.userId)).to.deep.equal([uid]);
      // asked for another organisation than the unit runs as: refused, not answered
      let refused: unknown;
      await inOrg(orgA, () => activityRepo.listSessionEndingPage(orgB, new Date(0), null, 100)).catch((e) => (refused = e));
      expect(refused).to.be.instanceOf(Error);
      let refusedUsers: unknown;
      await inOrg(orgA, () => userRepo.listRemovedSincePage(orgB, new Date(0), null, 100)).catch((e) => (refusedUsers = e));
      expect(refusedUsers).to.be.instanceOf(Error);
    });

    it('uses the index on removed members (the removed rows of one organisation, by change time)', async () => {
      const org = await world.newOrg();
      const seed = await inOrg(org, () => users.create(org, { email: email(), fullName: 'Seed' }), await world.adminOf(org));
      // many live members and a few removed ones in the organisation, then fresh statistics
      await stack.admin(async (c) => {
        await c.query(
          `INSERT INTO identity.users SELECT (jsonb_populate_record(NULL::identity.users, to_jsonb(u) || jsonb_build_object(
               'id', left(md5($2 || g::text), 24), 'email', 'bulk' || g || '-' || $2 || '@example.com', 'slug', 'bulk' || g || '-' || $2,
               'is_deleted', (g % 1000 = 0)))).*
             FROM identity.users u, generate_series(1, 5000) g WHERE u.id = $1`,
          [seed._id, newId()],
        );
        await c.query('ANALYZE identity.users');
      });
      // the page query of the repository, with its order and limit
      const plan = await stack.admin((c) =>
        c.query(
          `EXPLAIN SELECT u.id, u.updated_at FROM identity.users u
            WHERE u.org_id = $1 AND u.is_deleted AND u.updated_at >= $2 AND ($3::text IS NULL OR u.id > $3::text)
            ORDER BY u.id LIMIT $4`,
          [org, new Date(0), null, 100],
        ),
      );
      const text = plan.rows.map((r: Record<string, string>) => Object.values(r)[0]).join('\n');
      expect(text).to.contain('users_removed_by_time');
    });
  });
}
