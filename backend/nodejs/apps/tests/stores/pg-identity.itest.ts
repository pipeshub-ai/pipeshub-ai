/**
 * The identity repositories on PostgreSQL (Alembic head, row-level security, through PgBouncer): the same contract suites the
 * Mongo stores meet.
 *
 *   PG_TEST_BINS=… PG_TEST_PGBOUNCER=… PG_TEST_MIGRATE_PYTHON=… npm run test:pg-stores
 */
import 'reflect-metadata';
import { MissingOrgContext, asAccount, forOrg } from '../../src/libs/context/orgContext';
import { expect } from 'chai';
import { PgUnitOfWork } from '../../src/libs/repositories/pg';
import { PgActivityRepository } from '../../src/libs/repositories/activity/pg';
import { PgGroupRepository } from '../../src/libs/repositories/group/pg';
import { setIdentityPort } from '../../src/libs/repositories/identity';
import { EditionPgIdentityPort as PgIdentityPort } from '../support/edition-stores';
import { PgOrgAuthConfigRepository } from '../../src/libs/repositories/org-auth-config/pg';
import { PgOrgMetricsJobRepository } from '../../src/libs/repositories/org-metrics-job/pg';
import { PgOrgRepository } from '../../src/libs/repositories/org/pg';
import { PgPictureRepository } from '../../src/libs/repositories/picture/pg';
import { PgResetLinkRepository } from '../../src/libs/repositories/reset-link/pg';
import { PgSessionFamilyRepository } from '../../src/libs/repositories/session-family/pg';
import { describeSessionFamilyContract } from './contract/session-family.contract';
import { PgUserRepository } from '../../src/libs/repositories/user/pg';
import { describeIdentityContract } from './contract/identity.contract';
import { describePushHoldContract } from './contract/push-hold.contract';
import { setOrgRepository } from '../../src/libs/repositories/org';
import { setActivityRepository } from '../../src/libs/repositories/activity';
import { setUserRepository } from '../../src/libs/repositories/user';
import { setUsedAddressRepository } from '../../src/libs/repositories/used-address';
import { hashUsedAddress, normalisedAddress } from '../../src/libs/repositories/used-address/types';
import { answerAddresses } from '../../src/modules/user_management/services/push-addresses.service';
import { PgUsedAddressRepository } from '../../src/libs/repositories/used-address/pg';
import { describeLookupContract, describeMetricsContract, describeOrgContract } from './contract/rest.contract';
import {
  ACTIVITY_SPEC,
  AUTH_CONFIG_SPEC,
  GROUP_SPEC,
  IDENTITY_SPEC,
  IdentityWorld,
  ORG_SPEC,
  PICTURE_SPEC,
  USED_ADDRESS_SPEC,
  USER_SPEC,
} from './pg-identity-harness';
import { OrgLedger, PG_BINS, PgStack, haveStack, newId, scopedUow, startPgStack } from './pg-store-harness';

const suite = haveStack ? describe : describe.skip;

for (const bin of PG_BINS.length ? PG_BINS : ['none']) {
  suite(`PostgreSQL identity stores (${bin}) behind PgBouncer`, function () {
    this.timeout(120_000);
    let stack: PgStack;
    const world = new IdentityWorld(undefined as never, new OrgLedger());
    const port = new PgIdentityPort();

    before(async () => {
      stack = await startPgStack(bin, 'identity_stores', { jobs: true });
      process.env.PG_JOBS_URL = 'in-test'; // the metrics reads need to know a jobs pool exists; the stack gave the runtime one
      world.stack = stack;
      setIdentityPort(port); // the repositories reach the port through the registry
    });
    after(async () => {
      delete process.env.PG_JOBS_URL;
      setIdentityPort();
      await stack?.stop();
    });

    describe('identity repositories contract', () => {
      describeIdentityContract({
        users: world.scoped(new PgUserRepository(), USER_SPEC),
        groups: world.scoped(new PgGroupRepository(), GROUP_SPEC),
        credentials: world.scoped(port, IDENTITY_SPEC),
        identity: world.scoped(port, IDENTITY_SPEC),
        activities: world.scoped(new PgActivityRepository(), ACTIVITY_SPEC),
        orgAuth: world.scoped(new PgOrgAuthConfigRepository(), AUTH_CONFIG_SPEC),
        resetLinks: world.scoped(new PgResetLinkRepository()),
        pictures: world.scoped(new PgPictureRepository(), PICTURE_SPEC),
        uow: scopedUow(),
        transactional: true,
        newOrg: () => world.newOrg(),
        newId,
        clearOrgAuth: () => world.clearOrgs(),
        storeRemovedSignInMethods: async (orgId, methods) => {
          await world.stack.admin((c) =>
            c.query('UPDATE identity.org_auth_config SET removed_sign_in_methods = $2 WHERE org_id = $1', [orgId, methods]),
          );
        },
      });
    });

    describePushHoldContract({
      users: world.scoped(new PgUserRepository(), USER_SPEC),
      activities: world.scoped(new PgActivityRepository(), ACTIVITY_SPEC),
      usedAddresses: world.scoped(new PgUsedAddressRepository(), USED_ADDRESS_SPEC),
      newOrg: () => world.newOrg(),
      holdsEveryWrite: true,
      read: (org, id) =>
        world.stack.admin(async (c) => {
          const { rows } = await c.query(
            'SELECT push_hold AS hold, push_life AS life, push_closed_life AS "closedLife" FROM identity.users WHERE org_id = $1 AND id = $2',
            [org, id],
          );
          return rows[0];
        }),
      suspendByDirectory: async (org, id, hold) => {
        await world.stack.admin((c) =>
          c.query('UPDATE identity.users SET is_deleted = true, push_hold = $3 WHERE org_id = $1 AND id = $2', [org, id, hold]),
        );
      },
      leaveUnchecked: async (org, id) => {
        await world.stack.admin((c) =>
          c.query("UPDATE identity.users SET push_hold = 'unchecked' WHERE org_id = $1 AND id = $2", [org, id]),
        );
      },
      forgetHold: async (org, id) => {
        await world.stack.admin((c) =>
          c.query('UPDATE identity.users SET push_hold = NULL, push_life = NULL, push_closed_life = NULL WHERE org_id = $1 AND id = $2', [org, id]),
        );
      },
    });

    it('the database itself refuses to switch an account on before the graph was closed for it', async () => {
      const org = await world.newOrg();
      const users = world.scoped(new PgUserRepository(), USER_SPEC);
      const u = await users.create(org, { email: `ck-${newId()}@example.com` });
      await users.markDeleted(org, u._id);
      // An organisation that never had a custom source has nothing to close.
      await world.stack.admin((c) => c.query('UPDATE identity.orgs SET had_custom_source = true WHERE org_id = $1', [org]));
      const error = await world.stack
        .admin((c) => c.query('UPDATE identity.users SET is_deleted = false WHERE org_id = $1 AND id = $2', [org, u._id]))
        .then(() => undefined, (e: Error & { constraint?: string }) => e.constraint);
      expect(error).to.equal('users_return_needs_closing');
    });

    for (const had of [false, true]) {
      it(`the organisation switch turns nobody on before the graph was closed for them, ${had ? 'in an organisation that had a custom source' : 'even in an organisation that never had a custom source'}`, async () => {
        const org = await world.newOrg();
        const users = world.scoped(new PgUserRepository(), USER_SPEC);
        const u = await users.create(org, { email: `sw-${newId()}@example.com` });
        await world.stack.admin((c) => c.query('UPDATE identity.orgs SET had_custom_source = $2 WHERE org_id = $1', [org, had]));
        const row = () =>
          world.stack.admin(async (c) => {
            const { rows } = await c.query(
              `SELECT o.had_custom_source AS had, u.is_disabled AS off, u.push_hold AS hold, u.push_life AS life, u.push_closed_life AS "closedLife"
                 FROM identity.users u JOIN identity.orgs o ON o.org_id = u.org_id WHERE u.org_id = $1 AND u.id = $2`,
              [org, u._id],
            );
            return rows[0];
          });
        expect(await users.disableEnabledAccounts(org)).to.deep.equal([u._id]);
        const left = await row();
        expect(left).to.deep.include({ had, off: true, hold: 'full', closedLife: null });
        expect(left.life).to.be.a('string');
        expect(await users.setAccountsDisabled(org, [u._id], false)).to.equal(0);
        expect(await row()).to.deep.equal(left);
        expect(await users.noteClosed(org, await users.prepareReturn(org, [u._id]))).to.equal(true);
        expect(await users.setAccountsDisabled(org, [u._id], false)).to.equal(1);
        expect(await row()).to.deep.equal({ had, off: false, hold: 'full', life: left.life, closedLife: left.life });
      });
    }

    describe('an address given up under an older release, then a source of this release names it', () => {
      // The older release's statements, as the API's own role.
      const older = (org: string, text: string, values: unknown[]): Promise<unknown> =>
        world.stack.admin(async (c) => {
          await c.query('BEGIN');
          await c.query("SELECT set_config('app.org_id', $1, true)", [org]);
          await c.query('SET LOCAL ROLE pipeshub_node');
          await c.query(text, values);
          await c.query('COMMIT');
        });
      const create = (org: string, id: string, email: string) =>
        older(org, 'INSERT INTO identity.users AS u (org_id, id, slug, created_at, updated_at, email, kind, role) VALUES ($1, $2, $3, $4, $5, $6, $7, $8)', [org, id, `older-${id}`, new Date(), new Date(), email, 'human', 'member']);
      const leave = {
        moves: (org: string, id: string) =>
          older(org, 'UPDATE identity.users u SET email = $3, updated_at = $4 WHERE u.org_id = $1 AND u.id = $2::text', [org, id, `elsewhere-${id}@example.com`, new Date()]),
        'is removed and erased': async (org: string, id: string) => {
          await older(org, 'UPDATE identity.users u SET is_deleted = true, updated_at = $3, deleted_at = CASE WHEN u.is_deleted THEN u.deleted_at ELSE $3 END WHERE u.org_id = $1 AND u.id = $2::text', [org, id, new Date()]);
          await older(org, 'DELETE FROM identity.users u WHERE u.org_id = $1 AND u.id = $2::text AND u.is_deleted', [org, id]);
        },
      };
      const ask = (org: string, email: string) =>
        forOrg(org, 'older-release-test', () => answerAddresses(org, [email])).then(([a]) => a!);

      before(() => {
        setUserRepository(world.scoped(new PgUserRepository(), USER_SPEC));
        setOrgRepository(world.scoped(new PgOrgRepository(), ORG_SPEC));
        setUsedAddressRepository(world.scoped(new PgUsedAddressRepository(), USED_ADDRESS_SPEC));
        setActivityRepository(new PgActivityRepository());
      });
      after(() => {
        setUserRepository();
        setOrgRepository();
        setUsedAddressRepository();
        setActivityRepository();
      });

      for (const [how, go] of Object.entries(leave))
        it(`one person ${how}, another gets the address: on hold`, async () => {
          const [org, other] = [await world.newOrg(), await world.newOrg()];
          const [first, second, elsewhere] = [newId(), newId(), newId()];
          const email = `taken-${first}@example.com`;
          await create(org, first, email);
          expect(await ask(org, email)).to.include({ accountId: first, onHold: false, usedBefore: false });
          await go(org, first);
          expect(await ask(org, email)).to.include({ accountId: null, usedBefore: true });
          await create(org, second, email);
          expect(await ask(org, email)).to.include({ accountId: second, onHold: true, usedBefore: true });
          await create(other, elsewhere, email); // another organisation's own
          expect(await ask(other, email)).to.include({ accountId: elsewhere, onHold: false, usedBefore: false });
        });

      it('a source that names an address gets the account stored with exactly it, never one stored with a blank character around it', async () => {
        for (const blank of ['\u00a0', '\u3000', '\ufeff']) {
          const [org, exact, other] = [await world.newOrg(), newId(), newId()];
          const email = `exact-${exact}@example.com`;
          await create(org, other, email + blank);
          expect(await ask(org, email)).to.include({ accountId: null });
          await create(org, exact, email);
          for (const asked of [email, email + blank]) expect(await ask(org, asked)).to.include({ accountId: exact });
        }
      });

      it('the database and the API hash an address alike', async () => {
        for (const [org, address] of [[newId(), 'a@example.com'], [newId(), ' \t\u00a0Zoë@Example.com\ufeff\n'], ['o'.repeat(80), '']] as const) {
          const { rows } = await world.stack.admin((c) => c.query('SELECT identity.used_address_hash($1, $2) AS h', [org, address]));
          expect(rows[0].h).to.equal(hashUsedAddress(org, address));
        }
      });

      it('the database takes off what `trim` takes off, and leaves an address that Node has lowered as it is, for every character', async () => {
        const org = newId();
        const chars = Array.from({ length: 0xffff }, (_, i) => i + 1).filter((i) => i < 0xd800 || i > 0xdfff).map((i) => String.fromCharCode(i));
        const around = (c: string): string => `${c}ada@example.com${c}`;
        const wrong = async (addresses: string[]): Promise<string[]> => {
          const { rows } = await world.stack.admin((c) =>
            c.query('SELECT a, identity.used_address_hash($1, a) AS h, lower(a) AS low FROM unnest($2::text[]) AS a', [org, addresses]));
          expect(rows).to.have.length(addresses.length);
          return rows.filter((r) => r.h !== hashUsedAddress(org, r.a) || r.low !== r.a).map((r) => encodeURIComponent(r.a));
        };
        const blanks = chars.filter((c) => c.trim() === '');
        expect(blanks).to.have.length(25);
        expect(await wrong([...blanks.map(around), around(blanks.join(''))])).to.deep.equal([]);
        // not blank to `trim`, so part of the address on both sides
        expect(await wrong(['\u0085', '\u180e', '\u200b', '\u2060'].map(around))).to.deep.equal([]);
        expect(await wrong(chars.map((c) => normalisedAddress(around(c))))).to.deep.equal([]);
      });
    });

    describe('directory reads fail closed without their org bound', () => {
      // Callers outside a request (the notification consumer, jobs) must bind the org; an unbound or mismatched call is refused, never answered from another org.
      it('refuses an unbound call and a call bound to another org, and answers only when bound to the named org', async () => {
        const org = await world.newOrg();
        const other = await world.newOrg();
        const scopedUsers = world.scoped(new PgUserRepository(), USER_SPEC);
        const u = await scopedUsers.create(org, { email: `fc-${newId()}@example.com`, fullName: 'Failclosed Person', hasLoggedIn: true });
        const users = new PgUserRepository();
        const orgs = new PgOrgRepository();
        const reads: Array<[string, () => Promise<unknown>]> = [
          ['searchActiveMembers', () => users.searchActiveMembers(org, ['failclosed'], { tier: 2, excludeIds: [], limit: 5 })],
          ['listNamedActiveMembers', () => users.listNamedActiveMembers(org, 5, [])],
          ['listNamesByIds', () => users.listNamesByIds(org, [u._id])],
          ['listLiveByIds', () => users.listLiveByIds(org, [u._id])],
          ['getNames', () => orgs.getNames(org)],
        ];
        for (const [name, read] of reads) {
          const unbound = await read().then(() => null, (e: unknown) => e);
          expect(unbound, `${name} unbound`).to.be.instanceOf(MissingOrgContext);
          const crossed = await forOrg(other, 'fail-closed-test', read).then(() => null, (e: unknown) => e);
          expect((crossed as Error | null)?.message, `${name} bound to another org`).to.match(/differs from the one the unit of work runs as/);
        }
        const bound = <T>(fn: () => Promise<T>): Promise<T> => forOrg(org, 'fail-closed-test', fn);
        expect((await bound(() => users.searchActiveMembers(org, ['failclosed'], { tier: 2, excludeIds: [], limit: 5 }))).map((r) => r._id)).to.deep.equal([u._id]);
      });
    });

    describe('session-family contract', () => {
      describeSessionFamilyContract({
        repo: new PgSessionFamilyRepository(),
        newOrg: () => world.newOrg(),
        newId,
      });
    });

    const orgFixture = () => ({
      orgs: world.scoped(new PgOrgRepository(), ORG_SPEC),
      metrics: new PgOrgMetricsJobRepository(),
      users: world.scoped(new PgUserRepository(), USER_SPEC),
      groups: world.scoped(new PgGroupRepository(), GROUP_SPEC),
      credentials: world.scoped(port, IDENTITY_SPEC),
      orgAuth: world.scoped(new PgOrgAuthConfigRepository(), AUTH_CONFIG_SPEC),
      uow: new PgUnitOfWork(),
      transactional: true,
      newId,
      asNewOrg: <T>(ids: { orgId: string; adminUserId: string }, fn: () => Promise<T>): Promise<T> =>
        asAccount(ids.orgId, ids.adminUserId, 'org-create', fn).then((r) => {
          world.ledger.learn({ orgId: ids.orgId, adminUserId: ids.adminUserId });
          return r;
        }),
      forgetSourceMark: async (orgId: string) => {
        await world.stack.admin((c) => c.query('UPDATE identity.orgs SET had_custom_source = NULL WHERE org_id = $1', [orgId]));
      },
      failCredentialWrites: async () => {
        await world.stack.admin((c) =>
          c.query(`CREATE FUNCTION identity.it_refuse_credential() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'credential write refused'; END $$;
            CREATE TRIGGER it_refuse_credential BEFORE INSERT ON identity.user_credentials FOR EACH ROW EXECUTE FUNCTION identity.it_refuse_credential()`),
        );
        return async () => {
          await world.stack.admin((c) =>
            c.query('DROP TRIGGER it_refuse_credential ON identity.user_credentials; DROP FUNCTION identity.it_refuse_credential()'),
          );
        };
      },
    });

    describe('organisation contract', () => {
      describeOrgContract(orgFixture() as never);
    });
    describe('user and group lookups contract', () => {
      describeLookupContract(orgFixture() as never);
    });
    describe('organisation metrics contract', () => {
      describeMetricsContract(orgFixture() as never);
    });
  });
}
