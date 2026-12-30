/**
 * The OAuth app and token repositories and the lookups made before an org is known, on PostgreSQL (Alembic head, row-level
 * security, through PgBouncer): the same contract suites the Mongo stores meet.
 *
 *   PG_TEST_BINS=… PG_TEST_PGBOUNCER=… PG_TEST_MIGRATE_PYTHON=… npm run test:pg-stores
 */
import 'reflect-metadata';
import { expect } from 'chai';
import { createHash } from 'crypto';
import { PgOAuthAppRepository } from '../../src/libs/repositories/oauth-app/pg';
import { PgOAuthTokenRepository } from '../../src/libs/repositories/oauth-token/pg';
import { PgIdentityLookup } from '../../src/libs/repositories/identity-lookup/pg';
import {
  OAuthDeviceCodeStatus,
  type OAuthTokenRepository,
} from '../../src/libs/repositories/oauth-token';
import type { IdentityLookup } from '../../src/libs/repositories/identity-lookup';
import { NO_APP_CREATOR, OAuthGrantType, setOAuthAppRepository } from '../../src/libs/repositories/oauth-app';
import { FirstPartyDeviceAppService } from '../../src/modules/oauth_provider/services/oauth.first_party_device.service';
import { AgentMcpScopes } from '../../src/modules/oauth_provider/config/scopes.config';
import { createMockLogger } from '../helpers/mock-logger';
import { describeOAuthAppContract } from './contract/oauth-app.contract';
import { describeOAuthTokenContract } from './contract/oauth-token.contract';
import { describeTokenIdentityOwnership } from './contract/oauth-token-identity.contract';
import {
  OrgLedger,
  PG_BINS,
  PgStack,
  haveStack,
  inOrg,
  newId,
  scoped,
  startPgStack,
} from './pg-store-harness';

const suite = haveStack ? describe : describe.skip;

/** A stored row's key names: the columns that are always present, plus the optional ones that are not NULL. */
export const keysOf = (
  row: Record<string, unknown>,
  always: string[],
  optional: Array<[string, string]>,
): string[] => [
  ...always,
  ...optional.filter(([col]) => row[col] !== null).map(([, key]) => key),
];

const camel = (s: string): string =>
  s.replace(/_([a-z])/g, (_, c: string) => c.toUpperCase());
/** A stored row the way a document read: camel-case keys, no key for NULL. */
export const documentOf = (
  row: Record<string, unknown> | undefined,
): Record<string, unknown> | null =>
  row
    ? Object.fromEntries(
        Object.entries(row)
          .filter(([, v]) => v !== null)
          .map(([k, v]) => [k === 'id' ? '_id' : camel(k), v]),
      )
    : null;

const APP_ALWAYS = [
  '_id',
  'slug',
  'clientId',
  'clientSecretEncrypted',
  'name',
  'orgId',
  'createdBy',
  'redirectUris',
  'allowedGrantTypes',
  'allowedScopes',
  'status',
  'isConfidential',
  'isDynamic',
  'accessTokenLifetime',
  'refreshTokenLifetime',
  'isDeleted',
  'createdAt',
  'updatedAt',
  '__v',
];
const APP_OPTIONAL: Array<[string, string]> = [
  ['description', 'description'],
  ['token_identity_user_id', 'tokenIdentityUserId'],
  ['logo_url', 'logoUrl'],
  ['homepage_url', 'homepageUrl'],
  ['privacy_policy_url', 'privacyPolicyUrl'],
  ['terms_of_service_url', 'termsOfServiceUrl'],
  ['deleted_by', 'deletedBy'],
  ['owner_format', 'ownerFormat'],
];
const ACCESS_ALWAYS = [
  '_id',
  'tokenHash',
  'clientId',
  'orgId',
  'scopes',
  'expiresAt',
  'isRevoked',
  'createdAt',
  'updatedAt',
  '__v',
];
const ACCESS_OPTIONAL: Array<[string, string]> = [
  ['user_id', 'userId'],
  ['revoked_at', 'revokedAt'],
  ['revoked_by', 'revokedBy'],
  ['revoked_reason', 'revokedReason'],
  ['parent_refresh_token_id', 'parentRefreshTokenId'],
  ['name', 'name'],
  ['last_used_at', 'lastUsedAt'],
  ['actor_user_id', 'actorUserId'],
];

for (const bin of PG_BINS.length ? PG_BINS : ['none']) {
  suite(`PostgreSQL OAuth stores (${bin}) behind PgBouncer`, function () {
    this.timeout(180_000);
    let stack: PgStack;
    const ledger = new OrgLedger();

    before(async () => {
      stack = await startPgStack(bin, 'oauth_stores');
      ledger.learn({ orgId: newId() });
    });
    after(async () => {
      await stack?.stop();
    });

    const row = (
      table: string,
      id: string,
    ): Promise<Record<string, unknown> | undefined> =>
      stack.admin(
        async (c) =>
          (await c.query(`SELECT * FROM ${table} WHERE id = $1`, [id]))
            .rows[0] as Record<string, unknown> | undefined,
      );

    const rawApps = new PgOAuthAppRepository();
    const scopedApps = scoped(rawApps, ledger, {
      findOwned: 0,
      listOwned: 0,
      updateOwned: 0,
      findInOrg: 0,
      listInOrg: 0,
      listClientIdsActingAsCreator: 0,
      listClientCredentialsAppsCreatedBy: 0,
      softDeleteActingAsCreator: 0,
      listIngestClientIds: 0,
      softDeleteIngestClient: 0,
      detachIngestClients: 0,
      transferCreatedBy: 0,
      listClientSecrets: 0,
      replaceClientSecret: 0,
      disownInstanceApps: 0,
    });
    // the ledger learns hex ids only; a client id is not one, so these calls run in the org that holds the client
    const BY_CLIENT = new Set([
      'findLiveByClientId',
      'findLiveAllowedScopes',
      'findLiveIdentity',
      'findByClientId',
    ]);
    const appRepo = new Proxy(scopedApps, {
      get(target, prop, receiver) {
        if (typeof prop !== 'string' || !BY_CLIENT.has(prop))
          return Reflect.get(target, prop, receiver) as unknown;
        return async (clientId: string) => {
          const org = await stack.admin(
            async (c) =>
              (
                await c.query(
                  'SELECT org_id FROM oauth.apps WHERE client_id = $1',
                  [clientId],
                )
              ).rows[0]?.org_id as string | undefined,
          );
          const call = (
            rawApps as unknown as Record<
              string,
              (c: string) => Promise<unknown>
            >
          )[prop]!;
          return org
            ? inOrg(org, () => call.call(rawApps, clientId))
            : (
                target as unknown as Record<
                  string,
                  (c: string) => Promise<unknown>
                >
              )[prop]!(clientId);
        };
      },
    });

    describe('OAuthAppRepository contract', () => {
      describeOAuthAppContract({
        repo: appRepo,
        newId,
        rawKeys: async (id) =>
          keysOf((await row('oauth.apps', id))!, APP_ALWAYS, APP_OPTIONAL),
        setCreatedAt: (id, at) =>
          stack.admin(
            async (c) => { await c.query(
                'UPDATE oauth.apps SET created_at = $2 WHERE id = $1',
                [id, at],
              ) },
          ),
        clearOwnerFormat: (id) =>
          stack.admin(async (c) => {
            await c.query('UPDATE oauth.apps SET owner_format = NULL WHERE id = $1', [id]);
          }),
        setRawKnowledgeLimit: (id, limit) =>
          stack.admin(async (c) => {
            await c.query('UPDATE oauth.apps SET knowledge_limit = $2::jsonb WHERE id = $1', [id, JSON.stringify(limit)]);
          }),
      });
    });

    describe('OAuthAppService', () => {
      before(() => setOAuthAppRepository(rawApps));
      after(() => setOAuthAppRepository());
      describeTokenIdentityOwnership({ repo: rawApps, newId, inOrg: (org, fn) => inOrg(org, fn) });
    });

    describe('OAuthAppRepository on PostgreSQL only', () => {
      it('takes the borrowed creator off the first-party device app too', async () => {
        const org = newId();
        const device = await appRepo.create({
          clientId: 'pipeshub-agent',
          clientSecretEncrypted: 'enc',
          name: 'PipesHub agent',
          orgId: org,
          createdBy: newId(),
          redirectUris: [],
          allowedGrantTypes: [OAuthGrantType.DEVICE_CODE, OAuthGrantType.REFRESH_TOKEN],
          allowedScopes: ['org:read'],
          isConfidential: false,
        });
        await stack.admin(async (c) => {
          await c.query('UPDATE oauth.apps SET owner_format = NULL WHERE org_id = $1 AND id = $2', [org, device._id]);
        });
        expect(await appRepo.disownInstanceApps(org, org)).to.equal(1);
        const stored = await stack.admin(async (c) =>
          (await c.query('SELECT created_by FROM oauth.apps WHERE org_id = $1 AND id = $2', [org, device._id])).rows[0]);
        expect(stored?.created_by).to.equal(NO_APP_CREATOR);
      });

      // A row's org is part of its key and its row policy: it cannot be moved to another org here.
      it('refuses to move instance apps to another organisation, and changes nothing', async () => {
        const org = newId();
        const app = await appRepo.create({
          clientId: `cid-${newId()}`,
          clientSecretEncrypted: 'enc',
          name: 'App',
          orgId: org,
          createdBy: newId(),
          redirectUris: ['https://a.example/cb'],
          allowedGrantTypes: [OAuthGrantType.AUTHORIZATION_CODE],
          allowedScopes: ['org:read'],
          isConfidential: false,
          isDynamic: true,
        });
        await stack.admin(async (c) => {
          await c.query('UPDATE oauth.apps SET owner_format = NULL WHERE org_id = $1 AND id = $2', [org, app._id]);
        });
        const error = await appRepo.disownInstanceApps(org, newId()).catch((e: unknown) => e);
        expect((error as Error).message).to.match(/not supported on PostgreSQL/);
        expect((await appRepo.findByClientId(app.clientId))?.createdBy).to.equal(app.createdBy);
      });
    });

    describe('the first-party device app', () => {
      // Discovery and device login reach any server of the install at once: the first requests race, and every server
      // must hand out the same client_id afterwards.
      it('concurrent first requests on two servers store one app, and every later request gets its client_id', async () => {
        const org = newId();
        const server = () =>
          new FirstPartyDeviceAppService(
            createMockLogger() as never,
            { encrypt: () => 'enc' } as never,
            { getAllowedScopeNamesForRole: () => [...AgentMcpScopes, 'offline_access'] } as never,
            { mcpScopes: [] } as never,
            async () => org,
          );
        process.env.DOC_STORE = 'postgres';
        setOAuthAppRepository(rawApps);
        try {
          expect(await Promise.all([server().getOrCreate(), server().getOrCreate()])).to.deep.equal([
            'pipeshub-agent',
            'pipeshub-agent',
          ]);
          expect(await server().getOrCreate()).to.equal('pipeshub-agent');
          const rows = await stack.admin(async (c) =>
            (await c.query("SELECT org_id, created_by FROM oauth.apps WHERE client_id = 'pipeshub-agent' AND org_id = $1", [org])).rows);
          expect(rows).to.deep.equal([{ org_id: org, created_by: NO_APP_CREATOR }]);
        } finally {
          setOAuthAppRepository();
          delete process.env.DOC_STORE;
        }
      });
    });

    describe('OAuthTokenRepository and IdentityLookup contract', () => {
      const raw = new PgOAuthTokenRepository();
      const tokens = scoped(raw, ledger);
      // an approval takes its user and org from the unit: run it as the person it names
      const approvals = new Proxy(tokens, {
        get(target, prop, receiver) {
          if (prop !== 'decideDevice')
            return Reflect.get(target, prop, receiver) as unknown;
          return (
            id: string,
            d: Parameters<OAuthTokenRepository['decideDevice']>[1],
          ) =>
            d.status === OAuthDeviceCodeStatus.APPROVED
              ? inOrg(d.orgId, () => raw.decideDevice(id, d), d.userId)
              : target.decideDevice(id, d);
        },
      });
      const lookup: IdentityLookup = scoped(new PgIdentityLookup(), ledger);
      describeOAuthTokenContract({
        tokens: approvals,
        lookup,
        apps: appRepo,
        newId,
        rawAccessKeys: async (id) =>
          keysOf(
            (await row('oauth.access_tokens', id))!,
            ACCESS_ALWAYS,
            ACCESS_OPTIONAL,
          ),
        rawAccess: async (id) =>
          documentOf(await row('oauth.access_tokens', id)),
        rawRefresh: async (id) =>
          documentOf(await row('oauth.refresh_tokens', id)),
        rawDevice: async (id) =>
          documentOf(await row('oauth.device_authorizations', id)),
        setAccessCreatedAt: (id, at) =>
          stack.admin(
            async (c) => { await c.query(
                'UPDATE oauth.access_tokens SET created_at = $2 WHERE id = $1',
                [id, at],
              ) },
          ),
      });
    });

    describe('device approval (PostgreSQL only: MongoDB overwrites a decided request)', () => {
      const raw = new PgOAuthTokenRepository();
      const tokens = scoped(raw, ledger);
      const orgId = newId();
      const device = async () => {
        ledger.learn({ orgId });
        const input = {
          deviceCodeHash: createHash('sha256').update(`dc-${newId()}`).digest('hex'),
          userCode: newId().slice(-12).toUpperCase(),
          clientId: 'c',
          scopes: ['a'],
          interval: 5,
          expiresAt: new Date(Date.now() + 600_000),
        };
        await tokens.createDevice(input);
        return (await tokens.findDeviceByUserCode(input.userCode))!;
      };
      const approve = (id: string, userId: string) =>
        inOrg(orgId, () => raw.decideDevice(id, { status: OAuthDeviceCodeStatus.APPROVED, userId, orgId }), userId);

      it('runs a device poll as the org that holds the device code, and as none for another code or client', async () => {
        const lookup: IdentityLookup = scoped(new PgIdentityLookup(), ledger);
        ledger.learn({ orgId });
        const code = `dc-${newId()}`;
        await tokens.createDevice({
          deviceCodeHash: createHash('sha256').update(code).digest('hex'),
          userCode: newId().slice(-12).toUpperCase(),
          clientId: 'c',
          scopes: ['a'],
          interval: 5,
          expiresAt: new Date(Date.now() + 600_000),
        });
        expect(await lookup.resolveDeviceOrg(code, 'c')).to.equal(orgId);
        expect(await lookup.resolveDeviceOrg(code, 'other-client')).to.equal(null);
        expect(await lookup.resolveDeviceOrg(`dc-${newId()}`, 'c')).to.equal(null);
      });

      it('approves a pending request, lets the same person confirm again, and refuses anyone after that or after a denial', async () => {
        const first = await device();
        const alice = newId();
        await approve(first._id, alice);
        await approve(first._id, alice);
        let failure: Error | undefined;
        try {
          await approve(first._id, newId());
        } catch (e) {
          failure = e as Error;
        }
        expect(failure?.message).to.match(/can no longer be approved/);
        const denied = await device();
        await tokens.decideDevice(denied._id, { status: OAuthDeviceCodeStatus.DENIED });
        failure = undefined;
        try {
          await approve(denied._id, alice);
        } catch (e) {
          failure = e as Error;
        }
        expect(failure?.message).to.match(/can no longer be approved/);
      });
    });

    describe('the org of a refresh grant (PostgreSQL only: MongoDB needs no org)', () => {
      const raw = new PgOAuthTokenRepository();
      const tokens = scoped(raw, ledger);
      const lookup: IdentityLookup = scoped(new PgIdentityLookup(), ledger);
      const issue = async (token: string, expiresAt: Date) => {
        const orgId = newId();
        const rt = await tokens.issueRefresh({
          tokenHash: createHash('sha256').update(token).digest('hex'),
          clientId: 'c',
          userId: newId(),
          orgId,
          scopes: ['a'],
          expiresAt,
        });
        return { orgId, rt };
      };

      it('names the org of a live, a rotated (replayed) and an expired token, and none for an unknown one', async () => {
        const live = await issue('live-refresh-token', new Date(Date.now() + 3600_000));
        expect(await lookup.resolveRefreshOrg('live-refresh-token')).to.equal(live.orgId);
        // a replay: the grant must run as the org that issued the token to be refused there
        expect(await tokens.rotateRefresh(live.rt._id)).to.equal(true);
        expect(await lookup.resolveRefresh(createHash('sha256').update('live-refresh-token').digest('hex'))).to.equal(null);
        expect(await lookup.resolveRefreshOrg('live-refresh-token')).to.equal(live.orgId);
        const old = await issue('old-refresh-token', new Date(Date.now() - 1000));
        expect(await lookup.resolveRefreshOrg('old-refresh-token')).to.equal(old.orgId);
        expect(await lookup.resolveRefreshOrg('no-such-token')).to.equal(null);
      });
    });
  });
}
