/**
 * ENABLE_CUSTOM_SOURCES is asked once the caller's token is verified, of the organization that token names, on every
 * route the flag closes: on for one opens nothing for another, and a caller without a token is told nothing about it.
 */
import 'reflect-metadata';
import { expect } from 'chai';
import express from 'express';
import http from 'http';
import { AddressInfo } from 'net';
import sinon from 'sinon';

import { AuthMiddleware } from '../../../src/libs/middlewares/auth.middleware';
import {
  currentOrgContext,
  makeOrgContext,
  runWithOrgContext,
} from '../../../src/libs/context/orgContext';
import { UnauthorizedError } from '../../../src/libs/errors/http.errors';
import { addUpstreams } from '../../../src/libs/http/upstream-call';
import { ErrorMiddleware } from '../../../src/libs/middlewares/error.middleware';
import { AuthTokenService } from '../../../src/libs/services/authtoken.service';
import { configPaths } from '../../../src/modules/configuration_manager/paths/paths';
import * as platformSettings from '../../../src/modules/configuration_manager/utils/util';
import { createAdminRouter } from '../../../src/modules/custom_source/admin.routes';
import { createCredentialRouter } from '../../../src/modules/custom_source/credential.routes';
import {
  isCustomSourcesEnabled,
  setCustomSourcesSettingsSource,
} from '../../../src/modules/custom_source/feature';
import {
  createIngestDoor,
  pushCaller,
} from '../../../src/modules/custom_source/routes';
import { OAuthTokenService } from '../../../src/modules/oauth_provider/services/oauth_token.service';
import { onGraphStore } from '../../helpers/graph-store';
import { createMockLogger } from '../../helpers/mock-logger';
import {
  ISSUER,
  JWT_SECRET,
  ORG,
  SCOPED_SECRET,
} from '../../helpers/session-only-http';
import {
  pushToken,
  stubStores,
} from './ingest.helpers';

const OTHER = 'org-b';
const SOURCE = 'src1';
const ADMIN_BASE = `/api/v1/connectors/${SOURCE}/ingest-admin`;

describe("the custom sources switch is asked for the caller's organization", () => {
  onGraphStore('neo4j');
  let stored: Map<string, string>;
  let reached: string[];
  let connectors: http.Server;
  let server: http.Server;
  let base: string;

  const listen = async (s: http.Server): Promise<string> => {
    await new Promise<void>((done) => s.listen(0, '127.0.0.1', done));
    return `http://127.0.0.1:${(s.address() as AddressInfo).port}`;
  };

  const store = {
    isConnected: (): boolean => true,
    get: async (key: string): Promise<string | null> => stored.get(key) ?? null,
    set: async (key: string, value: string): Promise<void> => {
      stored.set(key, value);
    },
  };

  const labsSwitch = async (orgId: string, on: boolean): Promise<void> => {
    await store.set(`${orgId}${configPaths.platform.settings}`, on ? 'on' : 'off');
  };

  /** Settings kept per organization: read for the one bound to the request, and not at all before one is. */
  const perOrganization = () => ({
    store: async () => {
      const { orgId } = currentOrgContext();
      return {
        get: <T>(key: string) => store.get(`${String(orgId)}${key}`) as Promise<T | null>,
      };
    },
  });

  before(async () => {
    connectors = http.createServer((req, res) => {
      req.resume();
      req.on('end', () => {
        reached.push(`${req.method} ${req.url}`);
        res
          .writeHead(200, { 'content-type': 'application/json' })
          .end('{"accepted":1,"clientIds":[],"replaced":[]}');
      });
    });
    const connectorUrl = await listen(connectors);
    addUpstreams({ connectors: [connectorUrl] });

    const logger = createMockLogger();
    const tokens = new OAuthTokenService(
      logger as never,
      { secret: JWT_SECRET } as never,
      ISSUER,
    );
    const auth = new AuthMiddleware(
      logger as never,
      new AuthTokenService(JWT_SECRET, SCOPED_SECRET),
      () => tokens,
    );
    // A signed-in admin of the organization named: the org is bound for the rest of the request, as the real
    // middleware does.
    const signIn: express.RequestHandler = (req, _res, next) => {
      const orgId = /^Bearer (.+)$/.exec(req.headers.authorization ?? '')?.[1];
      if (!orgId) return next(new UnauthorizedError('No token provided'));
      Object.assign(req, { user: { userId: 'admin-1', orgId } });
      runWithOrgContext(
        makeOrgContext({ orgId, userId: 'admin-1', kind: 'user', source: 'jwt' }),
        next,
      );
    };

    const app = express();
    app.use(
      createIngestDoor({
        guards: [],
        caller: pushCaller(() => auth as never),
        connectorUrl: () => connectorUrl,
      }),
    );
    app.use(
      createAdminRouter({
        enabled: isCustomSourcesEnabled,
        authenticate: signIn,
        connectorUrl: () => connectorUrl,
        explainLimiter: (_req, _res, next) => next(),
      }),
    );
    app.use(
      '/api/v1/connectors',
      createCredentialRouter({
        enabled: isCustomSourcesEnabled,
        authenticate: signIn,
        authenticateService: signIn,
        connectorUrl: () => connectorUrl,
        removeAccount: async () => {},
        findAccount: async () => null,
        createAccount: async () => 'account-1',
        createClient: async () => ({ clientId: 'c1', clientSecret: 's1' }),
        revokeClient: async () => {},
        listClientIds: async () => [],
        findClient: async () => null,
      }),
    );
    app.use(ErrorMiddleware.handleError());
    server = http.createServer((req, res) => void app(req, res));
    base = await listen(server);
  });

  beforeEach(() => {
    stored = new Map();
    reached = [];
    stubStores();
    sinon
      .stub(platformSettings, 'getPlatformSettingsFromStore')
      .callsFake(
        async (from) =>
          ({
            featureFlags: {
              ENABLE_CUSTOM_SOURCES:
                (await from.get<string>(configPaths.platform.settings)) === 'on',
            },
          }) as never,
      );
    setCustomSourcesSettingsSource(perOrganization);
  });

  afterEach(() => {
    sinon.restore();
    setCustomSourcesSettingsSource();
  });

  after(() => {
    for (const s of [server, connectors]) {
      s.closeAllConnections();
      s.close();
    }
  });

  const call = async (
    method: string,
    path: string,
    bearer?: string,
  ): Promise<number> =>
    (
      await fetch(`${base}${path}`, {
        method,
        headers: {
          ...(bearer ? { authorization: `Bearer ${bearer}` } : {}),
          'content-type': 'application/json',
        },
        ...(method === 'GET' ? {} : { body: '{"items":[]}' }),
      })
    ).status;

  const push = (bearer?: string): Promise<number> =>
    call('POST', `/api/v1/connectors/${SOURCE}/ingest/items`, bearer);

  it('makes a credential and takes a change where it is on, and answers 404 where it is off', async () => {
    await labsSwitch(ORG, true);
    await labsSwitch(OTHER, false);
    expect(await call('POST', `${ADMIN_BASE}/credentials`, ORG)).to.equal(201);
    expect(await call('PUT', `${ADMIN_BASE}/settings`, ORG)).to.equal(200);
    reached = [];
    expect(await call('POST', `${ADMIN_BASE}/credentials`, OTHER)).to.equal(404);
    expect(await call('PUT', `${ADMIN_BASE}/settings`, OTHER)).to.equal(404);
    expect(reached).to.deep.equal([]);
  });

  it('answers a caller without a token the same whether it is on or off', async () => {
    for (const on of [true, false]) {
      await labsSwitch(ORG, on);
      expect(await call('POST', `${ADMIN_BASE}/credentials`)).to.equal(401);
      expect(await call('PUT', `${ADMIN_BASE}/settings`)).to.equal(401);
      expect(await push()).to.equal(401);
    }
    expect(reached).to.deep.equal([]);
  });

  it("takes a push token only while its own organization's switch is on", async () => {
    await labsSwitch(ORG, true);
    expect(await push(pushToken())).to.equal(200);
    reached = [];
    await labsSwitch(ORG, false);
    await labsSwitch(OTHER, true);
    expect(await push(pushToken())).to.equal(401);
    expect(reached).to.deep.equal([]);
  });

  const unreadable: Array<[string, () => void]> = [
    ['no store can be read yet', () => setCustomSourcesSettingsSource(() => null)],
    [
      'the store gives no answer',
      () =>
        setCustomSourcesSettingsSource(() => ({
          store: async () => ({
            get: async () => {
              throw new Error('Command timed out');
            },
          }),
        })),
    ],
  ];
  for (const [what, make] of unreadable) {
    it(`answers 503 to send again, not a refusal of the caller, where ${what}`, async () => {
      make();
      const asked: Array<[string, string, string]> = [
        ['POST', `/api/v1/connectors/${SOURCE}/ingest/items`, pushToken()],
        ['POST', `${ADMIN_BASE}/credentials`, ORG],
        ['PUT', `${ADMIN_BASE}/settings`, ORG],
      ];
      for (const [method, path, bearer] of asked) {
        const res = await fetch(`${base}${path}`, {
          method,
          headers: { authorization: `Bearer ${bearer}`, 'content-type': 'application/json' },
          body: '{"items":[]}',
        });
        const body = (await res.json()) as { error: { code?: string; metadata?: Record<string, unknown> } };
        expect(res.status, `${method} ${path} ${JSON.stringify(body)}`).to.equal(503);
        expect(res.headers.get('retry-after'), path).to.equal('1');
        expect(JSON.stringify(body), path).to.contain('server_busy');
      }
      expect(reached).to.deep.equal([]);
      // A caller without a token is refused as always.
      expect(await push()).to.equal(401);
    });
  }
});
