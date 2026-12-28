/// <reference types="mocha" />
/**
 * A source's push credential: Node makes the client and its service account, the connectors service (stood in
 * for by a real HTTP server) decides who may and which client the source accepts.
 */
import 'reflect-metadata';
import { expect } from 'chai';
import { readFileSync } from 'fs';
import http from 'http';
import { join } from 'path';
import yaml from 'js-yaml';
import sinon from 'sinon';
import type { AddressInfo } from 'net';
import express from 'express';
import {
  createCredentialRouter,
  CredentialDeps,
} from '../../../src/modules/custom_source/credential.routes';
import {
  ForbiddenError,
  UnauthorizedError,
} from '../../../src/libs/errors/http.errors';
import * as encryptorModule from '../../../src/libs/encryptor/encryptor';
import { KeyValueStoreService } from '../../../src/libs/services/keyValueStore.service';
import * as cmConfig from '../../../src/modules/configuration_manager/config/config';
import { onGraphStore } from '../../helpers/graph-store';
import { isCustomSourcesEnabled } from '../../../src/modules/custom_source/feature';
import { registerUpstreams } from '../../../src/libs/http/upstream-call';
import { deleteConnectorInstance } from '../../../src/modules/tokens_manager/controllers/connector.controllers';
import type { AppConfig } from '../../../src/modules/tokens_manager/config/config';
import { ErrorMiddleware } from '../../../src/libs/middlewares/error.middleware';
import {
  makeOrgContext,
  runWithOrgContext,
} from '../../../src/libs/context/orgContext';

const SOURCE = '0b6f3c1e-9d2a-4b7e-8c51-2f4a6d9e1b30';
const BASE = `/api/v1/connectors/${SOURCE}/ingest-admin/credentials`;
const OLD = new Date('2026-01-01T00:00:00Z');
const OTHER = { name: 'Push credential of another-source' };

interface Client {
  clientId: string;
  orgId: string;
  tokenIdentityUserId: string;
  name: string;
  createdAt: Date;
}

class World {
  bound: string[] = [];
  clients = new Map<string, Client>();
  accounts = new Map<
    string,
    { _id: string; orgId: string; fullName: string; isDeleted: boolean }
  >();
  revoked: string[] = [];
  removedAccounts: string[] = [];
  asked: string[] = [];
  /** A status the connectors service answers one method with, instead of doing it. */
  refuse: Partial<Record<string, [number, string]>> = {};
  private next = 0;

  add(clientId: string, account: string, over: Partial<Client> = {}): void {
    this.clients.set(clientId, {
      clientId,
      orgId: 'org-1',
      tokenIdentityUserId: account,
      name: `Push credential of ${SOURCE}`,
      createdAt: OLD,
      ...over,
    });
  }

  /** How the connectors service answers the delete of a source. */
  answerDelete: (res: http.ServerResponse) => void = (res) =>
    res.writeHead(202).end('{}');

  python(req: http.IncomingMessage, res: http.ServerResponse): void {
    if (req.method === 'DELETE' && !req.url!.includes('/credentials')) {
      this.answerDelete(res);
      return;
    }
    const [, id] = /\/credentials(?:\/([^/]+))?$/.exec(req.url!) ?? [];
    this.asked.push(`${req.method} ${id ?? ''}`.trim());
    const refusal = this.refuse[req.method!];
    const answer = (status: number, body?: object): void => {
      res.writeHead(status, body ? { 'content-type': 'application/json' } : {});
      res.end(body ? JSON.stringify(body) : undefined);
    };
    if (refusal && refusal[1] === '') {
      // An answer with no code, as a proxy in between gives one.
      res.writeHead(refusal[0], { 'retry-after': '7' }).end('busy');
    } else if (refusal) {
      answer(refusal[0], { detail: { reasonCode: refusal[1], message: 'no' } });
    } else if (req.method === 'GET') {
      answer(200, { clientIds: this.bound });
    } else if (req.method === 'PUT') {
      const replaced = this.bound;
      this.bound = [id!];
      answer(200, { replaced });
    } else {
      this.bound = this.bound.filter((c) => c !== id);
      answer(204);
    }
  }

  deps(connectorUrl: () => string): CredentialDeps {
    return {
      enabled: async () => true,
      authenticate: (req: any, _res, next) => {
        const who = req.headers.authorization;
        if (!who) return next(new UnauthorizedError('Sign in.'));
        req.user = {
          userId: 'admin-1',
          orgId: 'org-1',
          isOAuth: who === 'Bearer token',
        };
        // As the real middleware does: the org is bound for the rest of the request.
        runWithOrgContext(
          makeOrgContext({
            orgId: req.user.orgId,
            userId: req.user.userId,
            kind: 'user',
            source: 'jwt',
          }),
          next,
        );
      },
      // Stands in for the scoped-token check: the token is the org it was signed for.
      authenticateService: (req: any, _res, next) => {
        const token = /^Bearer (.+)$/.exec(req.headers.authorization ?? '');
        if (!token) return next(new UnauthorizedError('No token provided'));
        req.tokenPayload = { orgId: token[1] };
        runWithOrgContext(
          makeOrgContext({
            orgId: token[1]!,
            userId: undefined,
            kind: 'service',
            source: 'jwt',
          } as never),
          next,
        );
      },
      removeAccount: async (orgId, accountId) => {
        for (const account of this.accounts.values()) {
          if (account._id === accountId && account.orgId === orgId) {
            account.isDeleted = true;
            this.removedAccounts.push(accountId);
          }
        }
      },
      connectorUrl,
      findAccount: async (orgId, slug) => {
        const account = this.accounts.get(`${orgId}/${slug}`);
        return account && !account.isDeleted
          ? { id: account._id, fullName: account.fullName }
          : null;
      },
      createAccount: async (orgId, { slug, fullName }) => {
        const account = {
          _id: `sa-${slug}`,
          orgId,
          fullName,
          isDeleted: false,
        };
        this.accounts.set(`${orgId}/${slug}`, account);
        return account._id;
      },
      createClient: async ({ serviceAccountId, name }) => {
        const clientId = `ingest-${String(++this.next)}`;
        this.add(clientId, serviceAccountId, { name, createdAt: new Date() });
        return { clientId, clientSecret: `secret-${clientId}` };
      },
      revokeClient: async ({ orgId, clientId }) => {
        if (this.clients.get(clientId)?.orgId !== orgId)
          throw new ForbiddenError('not yours');
        this.clients.delete(clientId);
        this.revoked.push(clientId);
      },
      listClientIds: async (orgId) =>
        [...this.clients.values()]
          .filter((c) => c.orgId === orgId)
          .map((c) => c.clientId),
      findClient: async (clientId) => this.clients.get(clientId) ?? null,
    };
  }
}

describe('custom source push credentials', function () {
  this.timeout(30_000);
  onGraphStore('neo4j');

  let world: World;
  let base: string;
  let python: string;
  let enabled: boolean;
  const servers: http.Server[] = [];

  const listen = async (server: http.Server): Promise<string> => {
    servers.push(server);
    await new Promise<void>((resolve) =>
      server.listen(0, '127.0.0.1', resolve),
    );
    return `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
  };

  beforeEach(async () => {
    world = new World();
    enabled = true;
    python = await listen(
      http.createServer((req, res) => world.python(req, res)),
    );
    registerUpstreams({ connector: [python] });
    const app = express();
    app.use(
      '/api/v1/connectors',
      createCredentialRouter({
        ...world.deps(() => python),
        enabled: async () => enabled,
      }),
    );
    // The connector router's sign-in, then its real delete handler, which asks the connectors service.
    app.delete(
      '/api/v1/connectors/:connectorId',
      (req: any, _res, next) => {
        req.user = { userId: 'admin-1', orgId: 'org-1' };
        next();
      },
      deleteConnectorInstance(
        { connectorBackend: python } as AppConfig,
        { removeJobsForConnector: async () => {} } as never,
      ),
    );
    app.use(ErrorMiddleware.handleError());
    base = await listen(http.createServer(app as http.RequestListener));
  });

  afterEach(() => {
    registerUpstreams({});
    for (const server of servers.splice(0)) {
      server.closeAllConnections();
      server.close();
    }
  });

  const send = async (
    method: string,
    path = '',
    who: string | null = 'session',
  ) => {
    const res = await fetch(`${base}${BASE}${path}`, {
      method,
      headers: who ? { authorization: `Bearer ${who}` } : {},
    });
    const text = await res.text();
    return {
      status: res.status,
      headers: res.headers,
      text,
      json: text ? (JSON.parse(text) as any) : undefined,
    };
  };

  it('makes a client for the source, binds it, and shows its secret once', async () => {
    const made = await send('POST');

    expect(made.status, made.text).to.equal(201);
    expect(made.json).to.have.keys('clientId', 'clientSecret', 'createdAt');
    expect(made.headers.get('location')).to.equal(
      `${BASE}/${made.json.clientId}`,
    );
    expect(made.headers.get('cache-control')).to.equal('no-store');
    expect(world.bound).to.deep.equal([made.json.clientId]);
    const [account] = [...world.accounts.keys()];
    expect(account).to.include(`push-${SOURCE}`);

    const listed = await send('GET');
    expect(listed.json).to.deep.equal({
      credentials: [
        {
          clientId: made.json.clientId,
          createdAt: made.json.createdAt,
          lastUsedAt: null,
        },
      ],
    });
    expect(listed.text).to.not.include('secret');
  });

  it('replaces the client before it with the same account, and revokes that one', async () => {
    const first = (await send('POST')).json.clientId;
    const second = (await send('POST')).json.clientId;

    expect(world.bound).to.deep.equal([second]);
    expect(world.revoked).to.deep.equal([first]);
    expect(world.accounts.size).to.equal(1);
  });

  it('revokes a client left unbound by a process that died, and no other', async () => {
    await send('POST');
    const account = [...world.accounts.values()][0]!._id;
    world.add('ingest-orphan', account);
    world.add('ingest-being-made', account, { createdAt: new Date() });
    world.add('ingest-of-another-source', 'sa-other', OTHER);
    world.revoked.length = 0;

    await send('POST');

    expect(world.revoked).to.include('ingest-orphan');
    expect(world.clients.has('ingest-being-made')).to.equal(true);
    expect(world.clients.has('ingest-of-another-source')).to.equal(true);
  });

  it('leaves no client behind when the source does not take the binding', async () => {
    world.refuse.PUT = [409, 'source_deleting'];

    const answer = await send('POST');

    expect(answer.status).to.equal(409);
    expect(
      answer.json.error.reasonCode ?? answer.json.error.metadata?.reasonCode,
    ).to.equal('source_deleting');
    expect(answer.text).to.not.include('secret-');
    expect(world.clients.size).to.equal(0);
  });

  it('says that the source is busy, leaves no client, and keeps the one that works', async () => {
    const first = (await send('POST')).json.clientId;
    world.refuse.PUT = [503, 'server_busy'];

    const answer = await send('POST');

    expect(answer.status).to.equal(503);
    expect(answer.json).to.deep.equal({
      error: {
        code: 'HTTP_SERVICE_UNAVAILABLE',
        message: 'no',
        reasonCode: 'server_busy',
      },
    });
    expect(answer.headers.get('retry-after')).to.equal('5');
    expect(answer.text).to.not.include('secret-');
    expect([...world.clients.keys()]).to.deep.equal([first]);
    expect(world.bound).to.deep.equal([first]);

    world.refuse = { DELETE: [503, 'server_busy'] };
    expect((await send('DELETE', `/${first}`)).status).to.equal(503);
    expect([...world.clients.keys()]).to.deep.equal([first]);
  });

  for (const status of [503, 504]) {
    it(`keeps a ${status} without a code, and its Retry-After`, async () => {
      world.refuse.GET = [status, ''];

      const answer = await send('GET');

      expect(answer.status).to.equal(status);
      expect(answer.headers.get('retry-after')).to.equal('7');
    });
  }

  it('makes nothing when the connectors service says there is no such source', async () => {
    world.refuse.GET = [404, 'not_found'];

    for (const method of ['GET', 'POST'])
      expect((await send(method)).status).to.equal(404);
    expect(world.clients.size + world.accounts.size).to.equal(0);
    expect(world.asked).to.deep.equal(['GET', 'GET']);
  });

  it('refuses a service account of that name that was not made for the source, and leaves it', async () => {
    world.accounts.set(`org-1/push-${SOURCE}`, {
      _id: 'made-by-hand',
      orgId: 'org-1',
      fullName: 'Nightly sync',
      isDeleted: false,
    });

    const answer = await send('POST');

    expect(answer.status).to.equal(409);
    expect(world.clients.size).to.equal(0);
    expect(await remove('org-1')).to.equal(204);
    expect(world.removedAccounts).to.deep.equal([]);
  });

  it('unbinds and revokes a client, again with no error', async () => {
    const clientId = (await send('POST')).json.clientId;

    for (let i = 0; i < 2; i += 1) {
      expect((await send('DELETE', `/${clientId}`)).status).to.equal(204);
    }
    expect(world.bound).to.deep.equal([]);
    expect(world.revoked).to.deep.equal([clientId]);
  });

  it('answers with the success statuses the API description promises', async () => {
    const file = join(__dirname, '../../../src/modules/api-docs/pipeshub-openapi.yaml');
    const { paths } = yaml.load(readFileSync(file, 'utf8')) as any;
    const path = '/connectors/{connectorId}/ingest-admin/credentials';
    const promised = (operation: any): string[] =>
      Object.keys(operation.responses).filter((status) => status.startsWith('2'));

    const made = await send('POST');
    const listed = await send('GET');
    const revoked = await send('DELETE', `/${made.json.clientId}`);

    expect([String(made.status)]).to.deep.equal(promised(paths[path].post));
    expect([String(listed.status)]).to.deep.equal(promised(paths[path].get));
    expect([String(revoked.status)]).to.deep.equal(
      promised(paths[`${path}/{clientId}`].delete),
    );
  });

  it('does not revoke the client of another source through this one', async () => {
    await send('POST');
    world.add('ingest-of-another-source', 'sa-other', OTHER);

    expect((await send('DELETE', '/ingest-of-another-source')).status).to.equal(
      204,
    );
    expect(world.clients.has('ingest-of-another-source')).to.equal(true);
  });

  for (const [who, status] of [
    [null, 401],
    ['token', 403],
  ] as const) {
    it(`asks nothing of anyone for ${who ?? 'nobody'}`, async () => {
      for (const [method, path] of [
        ['GET', ''],
        ['POST', ''],
        ['DELETE', '/ingest-1'],
      ] as const) {
        expect((await send(method, path, who)).status, method).to.equal(status);
      }
      expect(world.asked).to.deep.equal([]);
      expect(world.clients.size).to.equal(0);
    });
  }

  const removing = (orgId: string | null, source = SOURCE) =>
    fetch(
      `${base}/api/v1/connectors/internal/custom-sources/${source}/remove-access`,
      {
        method: 'POST',
        headers: orgId ? { authorization: `Bearer ${orgId}` } : {},
      },
    );

  const remove = async (orgId: string | null) => (await removing(orgId)).status;

  it('revokes nothing when the delete of a source is only accepted', async () => {
    await send('POST');
    world.revoked.length = 0;
    world.answerDelete = (answered) => answered.writeHead(202).end('{}');

    const res = await fetch(`${base}/api/v1/connectors/${SOURCE}`, {
      method: 'DELETE',
    });
    await new Promise((resolve) => setTimeout(resolve, 50));

    expect(res.status).to.equal(202);
    expect(world.revoked).to.deep.equal([]);
    expect(world.removedAccounts).to.deep.equal([]);
  });

  it('removes every client and the account of a removed source, again with no error, also with the feature off', async () => {
    const clientId = (await send('POST')).json.clientId;
    const account = [...world.accounts.values()][0]!;
    world.add('ingest-orphan', account._id);
    world.add('ingest-of-another-source', 'sa-other', OTHER);
    enabled = false;

    for (let i = 0; i < 2; i += 1) expect(await remove('org-1')).to.equal(204);

    expect(world.revoked).to.have.members([clientId, 'ingest-orphan']);
    expect([...world.clients.keys()]).to.deep.equal([
      'ingest-of-another-source',
    ]);
    expect(world.removedAccounts).to.deep.equal([account._id]);
  });

  it('removes nothing for the token of another org, and nothing without a service token', async () => {
    await send('POST');
    world.revoked.length = 0;

    expect(await remove('org-2')).to.equal(204);
    expect(await remove(null)).to.equal(401);

    expect(world.revoked).to.deep.equal([]);
    expect(world.removedAccounts).to.deep.equal([]);
    expect(world.clients.size).to.equal(1);
  });

  it('refuses a malformed source id and revokes nothing, after asking for the service token', async () => {
    await send('POST');
    world.revoked.length = 0;

    for (const source of ['bad.id', 'a'.repeat(129)]) {
      const refused = await removing('org-1', source);
      expect(refused.status).to.equal(400);
      const body = (await refused.json()) as { error: { code: string } };
      expect(body.error.code).to.equal('VALIDATION_ERROR');
      expect((await removing(null, source)).status).to.equal(401);
    }

    expect(world.revoked).to.deep.equal([]);
    expect(world.removedAccounts).to.deep.equal([]);
    expect(world.clients.size).to.equal(1);
  });

  it('makes no credential while custom sources are off', async () => {
    enabled = false;

    expect((await send('POST')).status).to.equal(404);
    expect(world.asked).to.deep.equal([]);
  });

  it('still lists and revokes while custom sources are off', async () => {
    const { clientId } = (await send('POST')).json;
    enabled = false;

    const listed = await send('GET');
    expect(listed.status).to.equal(200);
    expect(listed.json.credentials).to.have.length(1);
    expect((await send('DELETE', `/${clientId}`)).status).to.equal(204);
    expect(world.revoked).to.include(clientId);
  });

  for (const flag of [true, false]) {
    it(`makes none on a graph store custom sources are not offered on, with the flag ${flag ? 'on' : 'off'}`, async () => {
      const { clientId } = (await send('POST')).json;
      enabled = flag;
      process.env.DATA_STORE = 'arangodb';
      world.asked = [];

      const refused = await send('POST');
      expect(refused.status).to.equal(409);
      expect(refused.json.error.message).to.equal('Custom sources are not supported on ArangoDB yet.');
      expect(refused.text).to.include('"reasonCode":"not_supported_yet"');
      expect((await send('POST', '', null)).status).to.equal(401);
      expect((await send('POST', '', 'token')).status).to.equal(403);
      expect([world.asked, world.clients.size]).to.deep.equal([[], 1]);

      expect((await send('GET')).status).to.equal(200);
      expect((await send('DELETE', `/${clientId}`)).status).to.equal(204);
      expect(world.revoked).to.deep.equal([clientId]);
    });
  }

  it('is switched by the stored flag, read by the real function', async () => {
    let stored = `encrypted:${JSON.stringify({ featureFlags: { ENABLE_CUSTOM_SOURCES: true } })}`;
    sinon.stub(cmConfig, 'loadConfigurationManagerConfig').returns({} as never);
    sinon.stub(encryptorModule.EncryptionService, 'getInstance').returns({
      decrypt: (value: string) => value.replace('encrypted:', ''),
    } as never);
    sinon.stub(KeyValueStoreService, 'getInstance').returns({
      isConnected: () => true,
      get: async () => stored,
    } as never);
    const app = express();
    app.use(
      '/api/v1/connectors',
      createCredentialRouter({
        ...world.deps(() => python),
        enabled: isCustomSourcesEnabled,
      }),
    );
    app.use(ErrorMiddleware.handleError());
    base = await listen(http.createServer(app as http.RequestListener));
    try {
      expect((await send('POST')).status).to.equal(201);
      stored = 'encrypted:{}';
      expect((await send('POST')).status).to.equal(404);
    } finally {
      sinon.restore();
    }
  });
});
