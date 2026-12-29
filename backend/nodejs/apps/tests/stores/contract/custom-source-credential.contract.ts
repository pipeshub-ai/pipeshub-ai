/**
 * The push credential of a custom source over a real account store: the application's own wiring of the routes, the
 * real service-account and OAuth app services, and only the connectors service stood in for.
 */
import 'reflect-metadata';
import { expect } from 'chai';
import express from 'express';
import http from 'http';
import type { AddressInfo } from 'net';
import sinon from 'sinon';
import { Application } from '../../../src/app';
import { EncryptionService } from '../../../src/libs/encryptor/encryptor';
import { registerUpstreams } from '../../../src/libs/http/upstream-call';
import { makeOrgContext, runWithOrgContext } from '../../../src/libs/context/orgContext';
import { ErrorMiddleware } from '../../../src/libs/middlewares/error.middleware';
import { getUserRepository } from '../../../src/libs/repositories/user';
import { getOAuthAppRepository } from '../../../src/libs/repositories/oauth-app';
import { CONNECTOR_INGEST_SCOPE } from '../../../src/libs/utils/ingest-scope';
import * as feature from '../../../src/modules/custom_source/feature';
import { OAuthAppService } from '../../../src/modules/oauth_provider/services/oauth.app.service';
import { OAuthTokenService } from '../../../src/modules/oauth_provider/services/oauth_token.service';
import { ServiceTokenService } from '../../../src/modules/oauth_provider/services/service-token.service';
import { ScopeValidatorService } from '../../../src/modules/oauth_provider/services/scope.validator.service';
import { buildServiceAccountEmail } from '../../../src/modules/user_management/constants/service-account.constants';
import { ServiceAccountsService } from '../../../src/modules/user_management/services/service-accounts.service';
import { createMockLogger } from '../../helpers/mock-logger';

const SOURCE = '0b6f3c1e-9d2a-4b7e-8c51-2f4a6d9e1b30';
const SLUG = `push-${SOURCE}`;
const CREDENTIALS = `/api/v1/connectors/${SOURCE}/ingest-admin/credentials`;

interface Key {
  clientId: string;
  secret: string;
  token: string;
  account: string;
}

export interface SourceWorld {
  /** Two organisations the stores hold, each with its Everyone group. */
  org(): Promise<string>;
  inOrg<T>(orgId: string, fn: () => Promise<T>): Promise<T>;
}

export function describeSourceCredentials(world: SourceWorld): void {
  describe('the push credential of a custom source over the real account store', () => {
    let accounts: ServiceAccountsService;
    let apps: OAuthAppService;
    let tokens: OAuthTokenService;
    let base: string;
    let org: string;
    let other: string;
    /** The clients each org's source accepts, as the connectors service keeps them. */
    let bound: Map<string, string[]>;
    const servers: http.Server[] = [];
    /** The connectors service takes no new client, though it still answers the rest. */
    let down = false;

    const listen = async (server: http.Server): Promise<string> => {
      servers.push(server);
      await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
      return `http://127.0.0.1:${String((server.address() as AddressInfo).port)}`;
    };

    beforeEach(async () => {
      org = await world.org();
      other = await world.org();
      bound = new Map();
      const logger = createMockLogger() as never;
      tokens = new OAuthTokenService(logger, { algorithm: 'HS256', secret: 'credential-test-secret' }, 'http://issuer.invalid');
      apps = new OAuthAppService(
        logger,
        EncryptionService.getInstance('aes-256-gcm', 'a'.repeat(64)),
        new ScopeValidatorService(),
        tokens,
      );
      accounts = new ServiceAccountsService({
        start: async () => undefined,
        stop: async () => undefined,
        publishEvent: async () => undefined,
      } as never);
      // What the application supplies to end an account's credentials.
      accounts.setTokenRevoker(
        new ServiceTokenService(logger, {} as never, {} as never, tokens, {} as never, {
          revokeAllForServiceAccount: async () => undefined,
        } as never),
      );
      down = false;

      const python = await listen(http.createServer((req, res) => {
        const who = String(req.headers.authorization).slice('Bearer '.length);
        const id = /\/credentials\/([^/]+)$/.exec(req.url!)?.[1];
        const held = bound.get(who) ?? [];
        let body: object | undefined;
        if (req.method === 'GET') body = { clientIds: held };
        else if (req.method === 'PUT' && down) {
          res.writeHead(503).end();
          return;
        } else if (req.method === 'PUT') {
          bound.set(who, [id!]);
          body = { replaced: held };
        } else bound.set(who, held.filter((c) => c !== id));
        res.writeHead(body ? 200 : 204, body ? { 'content-type': 'application/json' } : {});
        res.end(body ? JSON.stringify(body) : undefined);
      }));
      registerUpstreams({ connector: [python] });

      // Stands for AuthMiddleware: the bearer is the organisation the caller is in.
      const signIn: express.RequestHandler = (req: any, _res, next) => {
        const orgId = String(req.headers.authorization).slice('Bearer '.length);
        req.user = { userId: 'aaaaaaaaaaaaaaaaaaaaaaaa', orgId };
        req.tokenPayload = { orgId };
        runWithOrgContext(makeOrgContext({ orgId, userId: req.user.userId, kind: 'user', source: 'jwt' }), next);
      };
      sinon.stub(feature, 'isCustomSourcesEnabled').resolves(true);
      sinon.stub(feature, 'customSourcesOffered').returns(true);
      const router = (Application.prototype as any).createCustomSourceCredentials.call({
        oauthProviderContainer: { get: () => apps },
        entityManagerContainer: { get: () => accounts },
        tokenManagerContainer: {
          get: (name: string) =>
            name === 'AuthMiddleware'
              ? { authenticate: signIn, scopedTokenValidator: () => signIn }
              : { connectorBackend: python },
        },
      }) as express.Router;
      const app = express();
      app.use('/api/v1/connectors', router);
      app.use(ErrorMiddleware.handleError());
      base = await listen(http.createServer(app as http.RequestListener));
    });

    afterEach(() => {
      registerUpstreams({});
      sinon.restore();
      for (const server of servers.splice(0)) {
        server.closeAllConnections();
        server.close();
      }
    });

    const call = async (orgId: string, method: string, path = CREDENTIALS) => {
      const res = await fetch(`${base}${path}`, { method, headers: { authorization: `Bearer ${orgId}` } });
      const text = await res.text();
      return { status: res.status, text, json: text ? JSON.parse(text) : undefined };
    };

    /** A new credential, with an access token issued to it as the token endpoint issues one. */
    const newKey = async (orgId = org): Promise<Key> => {
      const made = await call(orgId, 'POST');
      expect(made.status, made.text).to.equal(201);
      const { clientId, clientSecret } = made.json;
      return world.inOrg(orgId, async () => {
        const client = await apps.verifyClientCredentials(clientId, clientSecret);
        const issued = await tokens.generateTokens(client, null, orgId, [CONNECTOR_INGEST_SCOPE], false);
        return { clientId, secret: clientSecret, token: issued.accessToken, account: String(client.tokenIdentityUserId) };
      });
    };

    const works = (key: Key, orgId = org): Promise<[boolean, boolean]> =>
      world.inOrg(orgId, async () => {
        const ok = (p: Promise<unknown>): Promise<boolean> => p.then(() => true, () => false);
        return [
          await ok(apps.verifyClientCredentials(key.clientId, key.secret)),
          await ok(tokens.verifyAccessToken(key.token, async () => true)),
        ];
      });
    const LIVE: [boolean, boolean] = [true, true];
    const DEAD: [boolean, boolean] = [false, false];

    /** The token endpoint's two conditions: a client that stands, acting as an account that is live. */
    const canFetchToken = async (key: Key): Promise<boolean> =>
      (await works(key))[0] && (await liveAccounts()).some((account) => account.id === key.account);
    const liveAccounts = (orgId = org) => world.inOrg(orgId, () => accounts.list(orgId));
    const deleteAccount = (id: string, orgId = org) => world.inOrg(orgId, () => accounts.remove(orgId, id));
    const removeSource = async (orgId = org) => {
      const res = await call(orgId, 'POST', `/api/v1/connectors/internal/custom-sources/${SOURCE}/remove-access`);
      expect(res.status, res.text).to.equal(204);
    };

    it('makes a new account and key after the account was deleted, and replaces that key too', async () => {
      const first = await newKey();
      expect(await works(first)).to.deep.equal(LIVE);
      await deleteAccount(first.account);

      const second = await newKey();
      const third = await newKey();

      expect(second.account).to.not.equal(first.account);
      expect(third.account).to.equal(second.account);
      expect(await works(first)).to.deep.equal(DEAD);
      expect(await works(second)).to.deep.equal(DEAD);
      expect(await works(third)).to.deep.equal(LIVE);
      expect((await liveAccounts()).map((a) => a.id)).to.deep.equal([third.account]);
    });

    it('ends the key, its tokens and the account made after a deletion, when the source is removed', async () => {
      await deleteAccount((await newKey()).account);
      const second = await newKey();
      expect(await works(second)).to.deep.equal(LIVE);

      await removeSource();
      await removeSource();

      expect(await works(second)).to.deep.equal(DEAD);
      expect(await liveAccounts()).to.deep.equal([]);
    });

    it('does so after the account was deleted twice', async () => {
      const first = await newKey();
      await deleteAccount(first.account);
      const second = await newKey();
      await deleteAccount(second.account);
      const third = await newKey();
      expect(await works(third)).to.deep.equal(LIVE);

      await removeSource();

      for (const key of [first, second, third]) expect(await works(key)).to.deep.equal(DEAD);
      expect(await liveAccounts()).to.deep.equal([]);
    });

    it('never touches the account or the key of the same name in another organisation', async () => {
      const theirs = await newKey(other);
      const ours = await newKey();
      await deleteAccount(ours.account);
      await newKey();

      await removeSource();

      expect(await works(theirs, other)).to.deep.equal(LIVE);
      expect((await liveAccounts(other)).map((a) => a.id)).to.deep.equal([theirs.account]);
    });

    it('ends the client with its account, so making the account again by hand does not revive the key', async () => {
      const first = await newKey();
      // A second key, so that one client was already revoked when the account goes.
      await newKey();
      await deleteAccount(first.account);
      expect(await world.inOrg(org, () => getOAuthAppRepository().listClientIdsActingAs(first.account))).to.deep.equal([]);

      await world.inOrg(org, () => accounts.create(org, { slug: SLUG, fullName: 'Nightly sync' }));

      expect(await works(first)).to.deep.equal(DEAD);
      // The account made by hand is not the source's, so it is refused.
      expect((await call(org, 'POST')).status).to.equal(409);
    });

    it('makes every push client of a deleted account forget it, one revoked earlier too', async () => {
      const revoked = await newKey();
      const current = await newKey();
      const actsAs = (key: Key) =>
        world.inOrg(org, async () => (await getOAuthAppRepository().findByClientId(key.clientId))?.tokenIdentityUserId ?? null);
      // Until then the revoked one still tells whose account it was.
      expect(await actsAs(revoked)).to.equal(revoked.account);

      await deleteAccount(revoked.account);

      expect([await actsAs(revoked), await actsAs(current)]).to.deep.equal([null, null]);
    });

    it('leaves the old key dead when a new one cannot be given to the source', async () => {
      const first = await newKey();
      await deleteAccount(first.account);

      down = true;
      const failed = await call(org, 'POST');
      expect(failed.status, failed.text).to.not.equal(201);
      expect(await works(first)).to.deep.equal(DEAD);

      down = false;
      expect(await works(await newKey())).to.deep.equal(LIVE);
      expect(await works(first)).to.deep.equal(DEAD);
    });

    it('gets no token for a client left standing by an earlier deletion, whether or not a new key is made', async () => {
      const first = await newKey();
      const left = sinon.stub(getOAuthAppRepository(), 'softDeleteIngestClient').resolves();
      await deleteAccount(first.account);
      left.restore();

      down = true;
      expect((await call(org, 'POST')).status).to.not.equal(201);
      expect(await canFetchToken(first)).to.equal(false);

      down = false;
      expect(await works(await newKey())).to.deep.equal(LIVE);
      expect(await canFetchToken(first)).to.equal(false);
    });

    it('keeps the account after an admin renames it, and removes it with the source', async () => {
      const first = await newKey();
      await world.inOrg(org, () => accounts.update(org, first.account, { fullName: 'Renamed' }));

      const second = await newKey();
      expect(second.account).to.equal(first.account);
      await removeSource();

      for (const key of [first, second]) expect(await works(key)).to.deep.equal(DEAD);
      expect(await liveAccounts()).to.deep.equal([]);
    });

    it('keeps a renamed account after its only key is revoked', async () => {
      const first = await newKey();
      await world.inOrg(org, () => accounts.update(org, first.account, { fullName: 'Renamed' }));
      const revoked = await call(org, 'DELETE', `${CREDENTIALS}/${first.clientId}`);
      expect(revoked.status, revoked.text).to.equal(204);

      expect((await newKey()).account).to.equal(first.account);
    });

    it('removes a renamed account when the removal of the source is repeated after it failed', async () => {
      const first = await newKey();
      await world.inOrg(org, () => accounts.update(org, first.account, { fullName: 'Renamed' }));
      const failing = sinon.stub(accounts, 'remove').rejects(new Error('not now'));
      const path = `/api/v1/connectors/internal/custom-sources/${SOURCE}/remove-access`;
      expect((await call(org, 'POST', path)).status).to.not.equal(204);
      failing.restore();

      await removeSource();

      expect(await liveAccounts()).to.deep.equal([]);
    });

    it('refuses a service account of that name made by hand, and leaves it', async () => {
      const made = await world.inOrg(org, () => accounts.create(org, { slug: SLUG, fullName: 'Nightly sync' }));

      const answer = await call(org, 'POST');
      await removeSource();

      expect(answer.status, answer.text).to.equal(409);
      expect((await liveAccounts()).map((a) => [a.id, a.fullName])).to.deep.equal([[made.id, 'Nightly sync']]);
      expect(await world.inOrg(org, () => getOAuthAppRepository().listIngestClientIds(org))).to.deep.equal([]);
    });

    it('cannot be given the address of that name by a person', async () => {
      const error = await world.inOrg(org, () =>
        getUserRepository().create(org, { email: buildServiceAccountEmail(SLUG, org), fullName: 'A person' }),
      ).then(() => null, (e: Error) => e);

      expect(error?.message).to.contain('Only a service account');
    });
  });
}
