/// <reference types="mocha" />
/** No route or grant gives out `connector:ingest`, and no other way into the app takes a token holding it. */
import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import jwt from 'jsonwebtoken';
import express from 'express';
import type { AddressInfo } from 'net';
import { OAuthScopeNames } from '../../../src/libs/enums/oauth-scopes.enum';
import { CONNECTOR_INGEST_SCOPE } from '../../../src/libs/utils/ingest-scope';
import { acceptsIngestToken } from '../../../src/libs/middlewares/ingest-token';
import {
  McpToolScopes,
  OAuthScopes,
  getAllowedScopeNamesForRole,
} from '../../../src/modules/oauth_provider/config/scopes.config';
import { ScopeValidatorService } from '../../../src/modules/oauth_provider/services/scope.validator.service';
import { OAuthAppService } from '../../../src/modules/oauth_provider/services/oauth.app.service';
import { OAuthProviderController } from '../../../src/modules/oauth_provider/controller/oauth.provider.controller';
import { createOAuthRedirectMiddleware } from '../../../src/modules/oauth_provider/middlewares/oauth.redirect.middleware';
import { ConfigService } from '../../../src/modules/tokens_manager/services/cm.service';
import { DesktopProxySocketGateway } from '../../../src/modules/desktop_proxy/socket/desktop-proxy.gateway';
import { NotificationService } from '../../../src/modules/notification/service/notification.service';
import {
  setOAuthAppRepository,
  type OAuthAppRepository,
} from '../../../src/libs/repositories/oauth-app';
import * as sessionUtils from '../../../src/libs/utils/user-session.utils';
import { createMockLogger } from '../../helpers/mock-logger';
import { CLIENT, pushToken, realAuth, stubStores } from './ingest.helpers';
import {
  ADMIN,
  ORG,
  jsonErrors,
  sessionToken,
} from '../../helpers/session-only-http';
import http from 'http';
import { NoRedisProvider } from '../../../src/libs/services/redis/noRedisProvider';
import { redisConnectionConfigFromHostPort } from '../../../src/libs/services/redis/connectionConfig';

describe('the push scope is given out by nothing', () => {
  const validator = new ScopeValidatorService();

  it('is in no list of scopes', () => {
    expect(Object.keys(OAuthScopes)).to.not.include(CONNECTOR_INGEST_SCOPE);
    expect(Object.values(OAuthScopeNames)).to.not.include(
      CONNECTOR_INGEST_SCOPE,
    );
    expect(getAllowedScopeNamesForRole(true)).to.not.include(
      CONNECTOR_INGEST_SCOPE,
    );
    expect(McpToolScopes).to.not.include(CONNECTOR_INGEST_SCOPE);
  });

  // App create and edit, personal and service tokens, self-registration, device codes, /authorize and
  // token exchange all check what they are asked for against this.
  it('is refused by the scope validator, even from a list that holds it', () => {
    expect(() =>
      validator.validateRequestedScopes([CONNECTOR_INGEST_SCOPE]),
    ).to.throw();
    expect(() =>
      validator.validateScopesForApp(
        [CONNECTOR_INGEST_SCOPE],
        [CONNECTOR_INGEST_SCOPE],
      ),
    ).to.throw();
  });

  it('cannot be configured as an MCP scope', async () => {
    const before = process.env.MCP_SCOPES;
    process.env.MCP_SCOPES = `org:read,${CONNECTOR_INGEST_SCOPE}`;
    try {
      expect(await ConfigService.prototype.getMcpScopes()).to.deep.equal([
        'org:read',
      ]);
    } finally {
      if (before === undefined) delete process.env.MCP_SCOPES;
      else process.env.MCP_SCOPES = before;
    }
  });
});

describe('a push token outside the marked routes', () => {
  const logger = createMockLogger();
  let auth: ReturnType<typeof realAuth>;

  beforeEach(() => {
    stubStores();
    auth = realAuth();
    sinon.stub(sessionUtils, 'findSessionRefusal').resolves(null);
  });
  afterEach(() => sinon.restore());

  // Signed with the session key, so only the scope tells it apart from a session.
  const sessionShaped = () =>
    jwt.sign(
      {
        userId: ADMIN,
        orgId: ORG,
        role: 'admin',
        scope: CONNECTOR_INGEST_SCOPE,
      },
      'session-only-http-jwt-secret-0123456789abcdef',
    );

  it('is not a session for verifyToken', async () => {
    for (const token of [pushToken(), sessionShaped()]) {
      const error = await auth.authTokenService
        .verifyToken(token)
        .then(() => null, (e: Error) => e);
      expect((error as any)?.cause?.message).to.contain('only push content');
    }
  });

  it('opens no notification socket', async () => {
    const server = http.createServer();
    const service = new NotificationService(
      auth.authTokenService,
      new NoRedisProvider(
        redisConnectionConfigFromHostPort({ host: 'localhost', port: 6379 }),
        'inprocess',
      ),
    );
    (service as any).sessionRefusal = sinon.stub().resolves(null);
    // Set, not stubbed: another test file may have loaded the module a second time.
    const mode = process.env.REDIS_MODE;
    process.env.REDIS_MODE = 'inprocess';
    try {
      service.initialize(server);
    } finally {
      if (mode === undefined) delete process.env.REDIS_MODE;
      else process.env.REDIS_MODE = mode;
    }
    try {
      const handshake = (token: string) =>
        new Promise<unknown>((resolve) => {
          const socket = {
            handshake: { auth: { token: `Bearer ${token}` } },
            data: {},
          };
          (service as any).io.sockets._fns[0](socket, resolve);
        });
      expect(await handshake(sessionShaped())).to.be.instanceOf(Error);
      // The same handshake with a person's session is let in, so the refusal is the scope's.
      expect(await handshake(sessionToken(ADMIN, 'admin'))).to.equal(undefined);
    } finally {
      (service as any).io.close();
    }
  });

  it('opens no desktop relay socket', async () => {
    const gateway = new DesktopProxySocketGateway(
      auth.authTokenService as never,
    ) as any;
    const socket = {
      handshake: { auth: { token: `Bearer ${sessionShaped()}` } },
      data: {} as Record<string, unknown>,
    };
    expect(await gateway.authenticateHandshake(socket)).to.be.instanceOf(Error);
    expect(socket.data.userId).to.equal(undefined);
  });

  it('is sent to sign in by the authorization page', async () => {
    const redirect = sinon.stub();
    const next = sinon.stub();
    await createOAuthRedirectMiddleware(
      auth.authTokenService,
      logger as never,
      'http://frontend.invalid',
    )(
      {
        headers: { authorization: `Bearer ${sessionShaped()}` },
        query: {},
      } as never,
      { redirect } as never,
      next,
    );
    expect(redirect.calledOnce).to.equal(true);
    expect(next.called).to.equal(false);
  });

  it('is refused by the OAuth middleware and token checks, and on a marked route that is switched off', async () => {
    const app = express();
    const ok: express.RequestHandler = (_req, res) => void res.json({});
    app.get('/oauth', auth.oauthAuthMiddleware.authenticate, ok);
    app.get('/plain', auth.authMiddleware.authenticate, ok);
    let on = true;
    app.get(
      '/marked',
      acceptsIngestToken(async () => on),
      auth.authMiddleware.authenticate,
      ok,
    );
    app.use(jsonErrors);
    const server = app.listen(0, '127.0.0.1');
    await new Promise((resolve) => server.once('listening', resolve));
    const get = async (path: string, token = pushToken()) =>
      (
        await fetch(
          `http://127.0.0.1:${(server.address() as AddressInfo).port}${path}`,
          { headers: { authorization: `Bearer ${token}` } },
        )
      ).status;
    try {
      expect(await get('/oauth')).to.equal(401);
      expect(await get('/plain')).to.equal(401);
      expect(await get('/marked')).to.equal(200);
      on = false;
      expect(await get('/marked')).to.equal(401);
    } finally {
      server.closeAllConnections();
      server.close();
    }
    const error = await auth.tokenService
      .verifyAccessToken(pushToken())
      .then(() => null, (e: Error) => e);
    expect(error?.message).to.contain('only push content');
  });
});

describe('push clients', () => {
  const OTHER_ORG = '64b0000000000000000000b2';
  const SERVICE_ACCOUNT = '64b000000000000000000009';
  let repo: {
    create: sinon.SinonStub;
    findByClientId: sinon.SinonStub;
    softDeleteIngestClient: sinon.SinonStub;
  };
  let tokens: { revokeAllTokensForApp: sinon.SinonStub };
  let service: OAuthAppService;
  let usable: sinon.SinonStub;

  beforeEach(() => {
    stubStores();
    repo = {
      create: sinon.stub().resolves({}),
      findByClientId: sinon.stub(),
      softDeleteIngestClient: sinon.stub().resolves(),
    };
    setOAuthAppRepository(repo as unknown as OAuthAppRepository);
    tokens = { revokeAllTokensForApp: sinon.stub().resolves() };
    service = new OAuthAppService(
      createMockLogger() as never,
      { encrypt: (v: string) => `sealed:${v}` } as never,
      new ScopeValidatorService(),
      tokens as never,
    );
    usable = sinon
      .stub(service as any, 'requireUsableServiceAccount')
      .callsFake(async (id: unknown) => id);
  });
  afterEach(() => {
    setOAuthAppRepository();
    sinon.restore();
  });

  const create = () =>
    service.createIngestClient({
      orgId: ORG,
      createdBy: ADMIN,
      serviceAccountId: SERVICE_ACCOUNT,
      name: 'Wiki push',
    });

  it('holds the one scope, for client credentials only, as the service account', async () => {
    const { clientId, clientSecret } = await create();
    expect(clientId).to.match(/^ingest-/);
    expect(usable.calledOnceWith(SERVICE_ACCOUNT, ORG)).to.equal(true);
    expect(repo.create.firstCall.args[0]).to.include({
      clientId,
      clientSecretEncrypted: `sealed:${clientSecret}`,
      orgId: ORG,
      createdBy: ADMIN,
      tokenIdentityUserId: SERVICE_ACCOUNT,
      isConfidential: true,
    });
    expect(repo.create.firstCall.args[0].allowedScopes).to.deep.equal([
      CONNECTOR_INGEST_SCOPE,
    ]);
    expect(repo.create.firstCall.args[0].allowedGrantTypes).to.deep.equal([
      'client_credentials',
    ]);
  });

  it('is not created for an account that may not be used', async () => {
    usable.rejects(new Error('not usable'));
    await create().then(
      () => expect.fail('created'),
      () => undefined,
    );
    expect(repo.create.called).to.equal(false);
  });

  it('is revoked with its tokens, deleted first', async () => {
    repo.findByClientId.resolves({ clientId: CLIENT, orgId: ORG });
    await service.revokeIngestClient({
      orgId: ORG,
      clientId: CLIENT,
      revokedBy: ADMIN,
    });
    expect(
      repo.softDeleteIngestClient.calledOnceWithExactly(ORG, CLIENT, ADMIN),
    ).to.equal(true);
    expect(tokens.revokeAllTokensForApp.calledOnceWith(CLIENT)).to.equal(true);
    expect(
      repo.softDeleteIngestClient.calledBefore(tokens.revokeAllTokensForApp),
    ).to.equal(true);
  });

  for (const [what, clientId, found] of [
    ['another organization', CLIENT, { orgId: OTHER_ORG }],
    ['an unknown client', CLIENT, null],
    ['an ordinary app', 'a-plain-client', { orgId: ORG }],
  ] as const) {
    it(`refuses to revoke ${what}`, async () => {
      repo.findByClientId.resolves(found);
      await service
        .revokeIngestClient({ orgId: ORG, clientId, revokedBy: ADMIN })
        .then(
          () => expect.fail('revoked'),
          (e: Error) => expect(e.message).to.equal('OAuth app not found'),
        );
      expect(repo.softDeleteIngestClient.called).to.equal(false);
      expect(tokens.revokeAllTokensForApp.called).to.equal(false);
    });
  }

  describe('at the token endpoint', () => {
    const grant = async (client: string, scope?: string) => {
      const generateTokens = sinon.stub().resolves({ accessToken: 'a' });
      const controller = Object.create(
        OAuthProviderController.prototype,
      ) as any;
      controller.logger = createMockLogger();
      controller.scopeValidatorService = new ScopeValidatorService();
      controller.oauthTokenService = { generateTokens };
      controller.oauthAppService = {
        verifyClientCredentials: async () => ({
          clientId: client,
          orgId: ORG,
          allowedGrantTypes: ['client_credentials'],
          allowedScopes: [CONNECTOR_INGEST_SCOPE],
        }),
        isGrantTypeAllowed: () => true,
      };
      await controller.handleClientCredentialsGrant(client, 'secret', { scope });
      return generateTokens;
    };

    for (const scope of [undefined, CONNECTOR_INGEST_SCOPE]) {
      it(`a push client gets its scope (asked for: ${scope})`, async () => {
        const generate = await grant(CLIENT, scope);
        expect(String(generate.firstCall.args[3])).to.equal(
          CONNECTOR_INGEST_SCOPE,
        );
      });
    }

    it('a push client that names its scope twice gets it once', async () => {
      const generate = await grant(
        CLIENT,
        `${CONNECTOR_INGEST_SCOPE} ${CONNECTOR_INGEST_SCOPE}`,
      );
      expect(generate.firstCall.args[3]).to.deep.equal([CONNECTOR_INGEST_SCOPE]);
    });

    it('a push client gets nothing beside it', async () => {
      await grant(CLIENT, `${CONNECTOR_INGEST_SCOPE} org:read`).then(
        () => expect.fail('granted'),
        (e: Error) => expect(e.message).to.contain('not allowed'),
      );
    });

    it('any other client cannot ask for it, even if its record holds it', async () => {
      await grant('a-plain-client', CONNECTOR_INGEST_SCOPE).then(
        () => expect.fail('granted'),
        () => undefined,
      );
    });
  });
});
