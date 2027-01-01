/**
 * The routes of dashboards on PostgreSQL, where sign-in, accounts and dashboards are other code than on MongoDB.
 *
 *   PG_TEST_BINS=… PG_TEST_PGBOUNCER=… PG_TEST_MIGRATE_PYTHON=… npm run test:pg-stores
 */
import 'reflect-metadata';
import { randomUUID } from 'node:crypto';
import { setOAuthAppRepository } from '../../src/libs/repositories/oauth-app';
import { setOrgRepository } from '../../src/libs/repositories/org';
import { setSessionFamilyRepository } from '../../src/libs/repositories/session-family';
import { setUserRepository } from '../../src/libs/repositories/user';
import { describeEditInChat } from './contract/dashboard-edit-in-chat.contract';
import { describeDashboardRoutes, type RoutesWorld } from './contract/dashboard-routes.contract';
import { describeSharingRoutes } from './contract/dashboard-sharing-routes.contract';
import { IdentityWorld } from './pg-identity-harness';
import { haveStack, inOrg, newId, OrgLedger, PG_BINS, type PgStack, startPgStack } from './pg-store-harness';

const TABLES = ['dashboards', 'dashboard_versions', 'dashboard_shares', 'dashboard_hand_overs'];

const worldOn = (bin: string): RoutesWorld => {
  let stack: PgStack;
  let docStore: string | undefined;
  const identity = new IdentityWorld(undefined as never, new OrgLedger());
  const sql = (text: string, args: unknown[] = []): Promise<{ rows: unknown[] }> => stack.admin((c) => c.query(text, args));
  const user = ({ userId }: { userId: string }, set: string): Promise<unknown> => sql(`UPDATE identity.users SET ${set} WHERE id = $1`, [userId]);
  /** The repositories sign-in reads are chosen by DOC_STORE when they are first asked for. */
  const chooseStores = (): void => {
    setUserRepository();
    setOrgRepository();
    setOAuthAppRepository();
    setSessionFamilyRepository();
  };
  return {
    store: `PostgreSQL (${bin})`,
    start: async () => {
      stack = await startPgStack(bin, 'dashboard_routes');
      identity.stack = stack;
      docStore = process.env.DOC_STORE;
      process.env.DOC_STORE = 'postgres';
      chooseStores();
    },
    stop: async () => {
      if (docStore === undefined) delete process.env.DOC_STORE;
      else process.env.DOC_STORE = docStore;
      chooseStores();
      await stack?.stop();
    },
    newId,
    newOrg: () => identity.newOrg(),
    newPerson: async (orgId, role = 'member', name = 'Person') => {
      const userId = newId();
      await sql(`INSERT INTO identity.users (org_id, id, slug, full_name, email, role, created_at, updated_at) VALUES ($1, $2, $3, $6, $4, $5, now(), now())`, [
        orgId,
        userId,
        `user-${userId}`,
        `${randomUUID()}@example.com`,
        role,
        name,
      ]);
      return { orgId, userId };
    },
    demote: (p) => user(p, "role = 'member'"),
    appOf: async ({ orgId, userId }) => {
      await sql('DELETE FROM oauth.apps');
      await sql(
        `INSERT INTO oauth.apps (org_id, id, slug, client_id, client_secret_encrypted, name, created_by, allowed_scopes, status, created_at, updated_at)
          VALUES ($1, $2, $3, 'client-1', 'x', 'Matrix', $4, '{kb:read}', 'active', now(), now())`,
        [orgId, newId(), `app-${newId()}`, userId],
      );
    },
    states: {
      disabled: (p) => user(p, 'is_disabled = true'),
      deleted: (p) => user(p, 'is_deleted = true'),
      'turned into a service account': (p) => user(p, "kind = 'service'"),
      'gone for good': (p) => sql('DELETE FROM identity.users WHERE id = $1', [p.userId]),
      'of a removed organisation': (p) => sql('UPDATE identity.orgs SET is_deleted = true WHERE org_id = $1', [p.orgId]),
    },
    // Its client is looked up with no organisation known, which finds it only in a store that holds one.
    unknownTokens: ["an app's own token"],
    stored: async () => Promise.all(TABLES.map(async (table) => (await sql(`SELECT * FROM dashboards.${table} ORDER BY 1, 2, 3`)).rows)),
    as: ({ orgId, userId }, fn) => inOrg(orgId, fn, userId),
  };
};

if (haveStack)
  for (const bin of PG_BINS) {
    describeDashboardRoutes(worldOn(bin));
    describeSharingRoutes(worldOn(bin));
    describeEditInChat(worldOn(bin));
  }
else describe.skip('who may do what with a dashboard, on a real PostgreSQL', () => undefined);
