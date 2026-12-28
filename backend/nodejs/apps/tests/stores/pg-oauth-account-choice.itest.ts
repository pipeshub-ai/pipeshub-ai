/**
 * An administrator chooses the service account of an application of the organisation that they can open. The real router,
 * sign-in check, controller, services and document store, once on MongoDB and once on PostgreSQL behind PgBouncer: who may
 * choose, what follows for the application's tokens, what stays with its creator, and two writers at once. CI: pg-stores.
 *
 *   MONGO_IT_URI=... PG_TEST_BINS=... PG_TEST_PGBOUNCER=... PG_TEST_MIGRATE_PYTHON=... mocha ... tests/stores/pg-oauth-account-choice.itest.ts
 */
import 'reflect-metadata';
import { randomUUID } from 'crypto';
import express from 'express';
import type { AddressInfo } from 'node:net';
import { expect } from 'chai';
import sinon from 'sinon';
import mongoose from 'mongoose';
import { AuthMiddleware } from '../../src/config';
import { AuthTokenService } from '../../src/libs/services/authtoken.service';
import { MongoService } from '../../src/libs/services/mongo.service';
import { getOAuthAppRepository } from '../../src/libs/repositories/oauth-app';
import { getUserRepository } from '../../src/libs/repositories/user';
import { OAuthAppController } from '../../src/modules/oauth_provider/controller/oauth.app.controller';
import { createOAuthClientsRouter } from '../../src/modules/oauth_provider/routes/oauth.clients.routes';
import { OAuthAppService } from '../../src/modules/oauth_provider/services/oauth.app.service';
import { ScopeValidatorService } from '../../src/modules/oauth_provider/services/scope.validator.service';
import { OAuthTokenService } from '../../src/modules/oauth_provider/services/oauth_token.service';
import { editionGiveEveryRight } from '../support/edition-stores';
import { PG_BINS, PgStack, haveStack, inOrg, newId, startPgStack } from './pg-store-harness';
import { resetRepositoryChoices } from './reset-repositories';

const oid = (id: string) => new mongoose.Types.ObjectId(id);
const quiet = { debug() {}, info() {}, warn() {}, error() {} } as never;
const SCOPES = ['user:read', 'user:write'];

interface Person { role?: 'admin' | 'member'; org?: string; service?: boolean; disabled?: boolean; deleted?: boolean }

const suite = haveStack ? describe : describe.skip;
for (const STORE of ['mongo', 'postgres'] as const)
suite(`who chooses the service account of an application, on ${STORE}`, function () {
  this.timeout(180_000);
  let savedStore: string | undefined;
  let mongo: MongoService | undefined;
  let stack: PgStack | undefined;
  let tokens: AuthTokenService;
  let oauth: OAuthTokenService;
  let server: ReturnType<express.Express['listen']>;
  let base = '';
  const org = newId();
  const other = newId();
  const orgOf: Record<string, string> = {};
  let admin = '', admin2 = '', member = '', foreignAdmin = '', account = '', account2 = '', foreignAccount = '', offAccount = '', goneAccount = '';

  const addOrg = async (id: string): Promise<void> => {
    if (stack) {
      await stack.admin((c) => c.query(
        `INSERT INTO identity.orgs (org_id, domain, contact_email, account_type, registered_name, created_at, updated_at) VALUES ($1, $2, $3, 'business', 'Test', now(), now())`,
        [id, `${id}.example`, `a@${id}.example`]));
      return;
    }
    const now = new Date();
    await mongoose.connection.collection('org').insertOne({ _id: oid(id), slug: `org-${id}`, registeredName: 'Test', domain: `${id}.example`, contactEmail: `a@${id}.example`, accountType: 'business', isDeleted: false, onBoardingStatus: 'configured', createdAt: now, updatedAt: now } as never);
  };
  const addPerson = async (p: Person): Promise<string> => {
    const id = newId(); const o = p.org ?? org; orgOf[id] = o; const role = p.role ?? 'member'; const kind = p.service ? 'service' : 'human';
    if (stack) {
      await stack.admin((c) => c.query(
        `INSERT INTO identity.users (org_id, id, slug, email, full_name, role, kind, is_disabled, is_deleted, has_logged_in, created_at, updated_at)
         VALUES ($1, $2, $3, $4, 'Test', $5, $6, $7, $8, true, now(), now())`,
        [o, id, `user-${id}`, `${id}@test.example`, role, kind, p.disabled ?? false, p.deleted ?? false]));
      return id;
    }
    const now = new Date();
    await mongoose.connection.collection('users').insertOne({ _id: oid(id), orgId: oid(o), slug: `user-${id}`, email: `${id}@test.example`, fullName: 'Test', role, kind, isDisabled: p.disabled ?? false, isDeleted: p.deleted ?? false, hasLoggedIn: true, createdAt: now, updatedAt: now } as never);
    return id;
  };
  before(async () => {
    savedStore = process.env.DOC_STORE;
    process.env.DOC_STORE = STORE;
    resetRepositoryChoices();
    if (STORE === 'postgres') {
      stack = await startPgStack(PG_BINS[0]!, 'account_choice', {});
    } else {
      if (!process.env.MONGO_IT_URI) throw new Error('MONGO_IT_URI must be set');
      mongo = new MongoService({ uri: process.env.MONGO_IT_URI, db: `account_choice_${randomUUID().slice(0, 8)}` });
      await mongo.initialize();
    }
    tokens = new AuthTokenService('q'.repeat(40), 's'.repeat(40));
    oauth = new OAuthTokenService(quiet, { algorithm: 'HS256', secret: 'q'.repeat(40) } as never, 'https://issuer.example');
    await addOrg(org); await addOrg(other);
    admin = await addPerson({ role: 'admin' }); admin2 = await addPerson({ role: 'admin' });
    member = await addPerson({}); await editionGiveEveryRight(stack, org, member);
    foreignAdmin = await addPerson({ role: 'admin', org: other });
    account = await addPerson({ service: true }); account2 = await addPerson({ service: true });
    foreignAccount = await addPerson({ service: true, org: other });
    offAccount = await addPerson({ service: true, disabled: true }); goneAccount = await addPerson({ service: true, deleted: true });

    const service = new OAuthAppService(quiet, { encrypt: (s: string) => s, decrypt: (s: string) => s } as never, new ScopeValidatorService(), oauth);
    const parts: Record<string, unknown> = {
      Logger: quiet, AppConfig: { maxOAuthClientRequestsPerMinute: 100000 }, OAuthAppController: new OAuthAppController(service, oauth, {} as never),
      AuthMiddleware: new AuthMiddleware(quiet, tokens, () => oauth),
    };
    const app = express();
    app.use(express.json());
    app.use('/api/v1/oauth-clients', createOAuthClientsRouter({ get: (k: string) => parts[k] } as never));
    // eslint-disable-next-line @typescript-eslint/no-unused-vars -- Express takes a handler for errors by its four arguments.
    app.use((e: any, _q: any, res: any, _n: any) => {
      // The assertions show statuses: say why a request broke.
      if (!e.statusCode && e.message !== 'store is down') process.stderr.write(`unexpected: ${String(e.message)}\n`);
      res.status(e.statusCode ?? 500).json({ message: e.message });
    });
    server = await new Promise((ok) => { const s = app.listen(0, '127.0.0.1', () => ok(s)); });
    base = `http://127.0.0.1:${(server.address() as AddressInfo).port}/api/v1/oauth-clients`;
  });
  after(async () => {
    server?.close();
    if (mongo) { await mongo.getConnection().dropDatabase(); await mongo.destroy(); }
    await stack?.stop();
    if (savedStore === undefined) delete process.env.DOC_STORE;
    else process.env.DOC_STORE = savedStore;
    resetRepositoryChoices();
  });
  afterEach(() => sinon.restore());

  const session = (user: string, role: 'admin' | 'member' = 'admin'): string =>
    tokens.generateToken({ userId: user, orgId: orgOf[user], email: `${user}@test.example`, fullName: 'Test', accountType: 'business', role });
  const newApp = (createdBy: string, over: Record<string, unknown> = {}, o = org): Promise<any> => inOrg(o, () => getOAuthAppRepository().create({
    clientId: randomUUID(), clientSecretEncrypted: 'the-secret', name: 'Test', orgId: o, createdBy, redirectUris: [],
    allowedGrantTypes: ['client_credentials', 'authorization_code'], allowedScopes: SCOPES, isConfidential: true,
    accessTokenLifetime: 3600, refreshTokenLifetime: 3600, ...over } as never));
  const stored = (app: any, o = org): Promise<any> => inOrg(o, () => getOAuthAppRepository().findLiveByClientId(app.clientId));
  const mint = async (app: any, user: string | null, scopes = SCOPES): Promise<string> =>
    (await inOrg(org, () => oauth.generateTokens(app, user, org, scopes, false))).accessToken;
  const call = async (method: string, url: string, token: string, body?: unknown): Promise<{ status: number; text: string }> => {
    const r = await fetch(base + url, { method, headers: { authorization: `Bearer ${token}`, 'content-type': 'application/json' }, ...(body !== undefined && { body: JSON.stringify(body) }) });
    return { status: r.status, text: await r.text() };
  };
  const choose = async (label: string, app: any, token: string, id: unknown) => {
    const r = await call('PUT', `/${String(app._id)}/token-identity`, token, { serviceAccountId: id }).catch((e: Error) => {
      throw new Error(`${label}: ${e.message}`);
    });
    return r;
  };
  const identity = async (app: any, o = org): Promise<string | null> => {
    const row = await stored(app, o);
    return row?.tokenIdentityUserId ? String(row.tokenIdentityUserId) : null;
  };

  it('lets an administrator choose for an application of their own, of a member, of another administrator', async () => {
    for (const [who, creator] of [['own', admin], ["member's", member], ["other administrator's", admin2]] as const) {
      const app = await newApp(creator);
      expect((await call('GET', `/${String(app._id)}`, session(admin))).status, `opens the ${who}`).to.equal(200);
      const r = await choose(`administrator, ${who} application`, app, session(admin), account);
      expect(r.status, who).to.equal(200);
      expect(await identity(app)).to.equal(account);
      const row = await stored(app);
      expect(String(row.createdBy), 'the creator stays').to.equal(creator);
      expect(r.text, 'no secret in the answer').to.not.contain('the-secret');
      expect((await choose(`administrator, ${who} application, another account`, app, session(admin), account2)).status).to.equal(200);
      expect(await identity(app)).to.equal(account2);
    }
  });

  it('ends the tokens the application had, and the next one acts as the account', async () => {
    const app = await newApp(member);
    const own = await mint(app, null); const persons = await mint(app, member);
    await inOrg(org, () => oauth.verifyAccessToken(own));
    expect((await choose('tokens of the application before the change', app, session(admin), account)).status).to.equal(200);
    for (const [name, old] of [['own', own], ["a person's", persons]] as const)
      expect(await inOrg(org, () => oauth.verifyAccessToken(old)).then(() => 'lives', () => 'ended'), `${name} token`).to.equal('ended');
    const next = await mint(await stored(app), null);
    const who = await inOrg(org, () => oauth.verifyAccessToken(next)) as any;
    expect(JSON.stringify(who), 'the next token names the account').to.contain(account);
  });

  it('puts the former account back when the tokens cannot be ended', async () => {
    for (const [who, creator] of [['own', admin], ["member's", member]] as const) for (const before of [account2, undefined]) {
      const app = await newApp(creator, before ? { tokenIdentityUserId: before } : {});
      const stub = sinon.stub(oauth, 'revokeAllTokensForApp').rejects(new Error('store is down'));
      const r = await choose(`tokens cannot be ended, ${who}, ${before ? 'with' : 'without'} a former account`, app, session(admin), account);
      stub.restore();
      expect(r.status, who).to.equal(500);
      expect(r.text, `${who}: refused because the tokens could not be ended`).to.contain('store is down');
      expect(stub.callCount, who).to.equal(1);
      expect(await identity(app), `${who}: unchanged`).to.equal(before ?? null);
    }
  });

  it('refuses everybody else, and changes nothing', async () => {
    const bad: string[] = [];
    const pat = await newApp(admin, { clientId: `pat-system:${org}` }); const svc = await newApp(admin, { clientId: `svc-system:${org}` });
    const adminsApp = await newApp(admin);
    const demoted = await addPerson({ role: 'admin' }); const demotedSession = session(demoted);
    await inOrg(org, () => getUserRepository().setRole(org, demoted, 'member'));
    const off = await addPerson({ role: 'admin', disabled: true });
    const callers: Array<[string, string, number[]]> = [
      ["another organization's administrator", session(foreignAdmin), [404]],
      ['a member with every other right (creator)', session(member, 'member'), [403]],
      ['a member whose session says administrator', session(member, 'admin'), [403]],
      ['an administrator who lost the role, old session', demotedSession, [403]],
      ['a disabled administrator', session(off), [401]],
      ["the administrator's application token", await mint(adminsApp, admin), [403]],
      ["the administrator's personal token", await mint(pat, admin), [403]],
      ["the application's own token", await mint(adminsApp, null), [401, 403]],
      ['a service token', await mint(svc, account), [401, 403]],
      ['no token', '', [401]],
    ];
    for (const [name, token, want] of callers) for (const [whose, creator] of [["member's", member], ["administrator's", admin]] as const) {
      const app = await newApp(creator);
      const r = await choose(`${name}, ${whose} application`, app, token, account);
      if (!want.includes(r.status)) bad.push(`${name}, ${whose}: ${r.status}`);
      if ((await identity(app)) !== null) bad.push(`${name}, ${whose}: CHANGED`);
    }
    // the other organization's administrator with an account of his own organization, and his application asked for from here
    const app = await newApp(member);
    if ((await choose('foreign administrator with his own account', app, session(foreignAdmin), foreignAccount)).status !== 404) bad.push('foreign administrator, own account');
    const theirs = await newApp(foreignAdmin, {}, other);
    if ((await choose("administrator, another organization's application", theirs, session(admin), account)).status !== 404) bad.push("another organization's application");
    if ((await identity(app)) !== null || (await identity(theirs, other)) !== null) bad.push('CHANGED across organizations');
    expect(bad).to.deep.equal([]);
  });

  it('refuses an account that is not a usable service account of this organization', async () => {
    const bad: string[] = [];
    for (const [name, id, want] of [
      ["another organization's account", foreignAccount, 404], ['a disabled account', offAccount, 400], ['a deleted account', goneAccount, 404],
      ['a person', member, 404], ['the administrator', admin, 404], ['nobody', newId(), 404], ['no id', 'abc', 400], ['an operator', { $ne: null }, 400], ['a list', [account], 400],
    ] as Array<[string, unknown, number]>) for (const former of [undefined, account2]) {
      const app = await newApp(member, former ? { tokenIdentityUserId: former } : {});
      const r = await choose(`${name}, ${former ? 'with' : 'without'} a former account`, app, session(admin), id);
      if (r.status !== want) bad.push(`${name}: ${r.status}, wanted ${want}`);
      if ((await identity(app)) !== (former ?? null)) bad.push(`${name}: CHANGED`);
    }
    expect(bad).to.deep.equal([]);
  });

  it('follows what the administrator can open: suspended yes and still suspended, deleted and internal ones no', async () => {
    const bad: string[] = [];
    const patch = (app: any, p: Record<string, unknown>) => inOrg(org, () => getOAuthAppRepository().updateOwned(org, member, String(app._id), p as never));
    const suspended = await newApp(member); await patch(suspended, { status: 'suspended' });
    const deleted = await newApp(member); await patch(deleted, { isDeleted: true, deletedBy: admin, deletedAt: Date.now() });
    const rows: Array<[string, any]> = [
      ['suspended', suspended], ['deleted', deleted], ['registered by a client itself', await newApp(member, { isDynamic: true, allowedGrantTypes: ['authorization_code'] })],
      ['behind personal tokens', await newApp(admin, { clientId: `pat-system:${newId()}` })], ['behind service tokens', await newApp(admin, { clientId: `svc-system:${newId()}` })], ['that does not exist', { _id: newId(), clientId: 'none' }],
    ];
    for (const [name, app] of rows) {
      const opens = (await call('GET', `/${String(app._id)}`, session(admin))).status;
      const r = await choose(`application ${name} (opens: ${opens})`, app, session(admin), account);
      if (opens !== (name === 'suspended' ? 200 : 404)) bad.push(`${name}: opens ${opens}`);
      if (r.status !== opens) bad.push(`${name}: opens ${opens}, chooses ${r.status}`);
      if (opens !== 200 && app.clientId !== 'none' && (await identity(app)) !== null) bad.push(`${name}: CHANGED`);
    }
    const row = await stored(suspended);
    if (row?.status !== 'suspended') bad.push(`suspended application is now ${row?.status}`);
    expect(bad).to.deep.equal([]);
  });

  it('takes an account away only for the creator, and never while the application may use its own tokens', async () => {
    for (const [name, creator, grants, want] of [
      ["another person's, own tokens allowed", member, ['client_credentials'], 404], ["another person's, no own tokens", member, ['authorization_code'], 404],
      ['own, own tokens allowed', admin, ['client_credentials'], 400], ['own, no own tokens', admin, ['authorization_code'], 200],
    ] as Array<[string, string, string[], number]>) {
      const app = await newApp(creator, { allowedGrantTypes: grants, tokenIdentityUserId: account2 });
      expect((await choose(`account taken away: ${name}`, app, session(admin), null)).status, name).to.equal(want);
      expect(await identity(app), name).to.equal(want === 200 ? null : account2);
    }
  });

  it('opens nothing else of the application to the administrator, and nothing new to its creator', async () => {
    const app = await newApp(member); const id = String(app._id);
    expect((await choose('chosen, then the neighbouring routes', app, session(admin), account)).status).to.equal(200);
    const rows: Array<[string, string, string, string, unknown, number[]]> = [
      ['administrator changes the name', 'PUT', `/${id}`, session(admin), { name: 'mine' }, [404]],
      ['administrator changes the redirect addresses', 'PUT', `/${id}`, session(admin), { redirectUris: ['https://evil.example/cb'] }, [404]],
      ['administrator renews the secret', 'POST', `/${id}/regenerate-secret`, session(admin), {}, [404]],
      ['creator (member) asks for an administrator scope', 'PUT', `/${id}`, session(member, 'member'), { allowedScopes: ['org:admin'] }, [400, 403]],
      ['creator (member) chooses another account', 'PUT', `/${id}/token-identity`, session(member, 'member'), { serviceAccountId: account2 }, [403]],
      ['creator (member) takes the account away', 'PUT', `/${id}/token-identity`, session(member, 'member'), { serviceAccountId: null }, [403]],
      ['creator changes the name', 'PUT', `/${id}`, session(member, 'member'), { name: 'still mine' }, [200]],
    ];
    const bad: string[] = [];
    for (const [name, method, url, token, body, want] of rows) {
      const r = await call(method, url, token, body);
      if (!want.includes(r.status)) bad.push(`${name}: ${r.status}`);
    }
    expect(bad).to.deep.equal([]);
    const row = await stored(app);
    expect([row.name, String(row.createdBy), String(row.tokenIdentityUserId), row.clientSecretEncrypted]).to.deep.equal(['still mine', member, account, 'the-secret']);
  });

  it('two administrators at once, and one against a deletion: one whole answer', async () => {
    for (let i = 0; i < 15; i++) {
      const app = await newApp(member);
      const [a, b] = await Promise.all([call('PUT', `/${String(app._id)}/token-identity`, session(admin), { serviceAccountId: account }), call('PUT', `/${String(app._id)}/token-identity`, session(admin2), { serviceAccountId: account2 })]);
      expect([a.status, b.status].filter((s) => s === 200).length, `${a.status} ${b.status}`).to.be.greaterThan(0);
      expect([a.status, b.status].some((s) => s >= 500), `${a.status} ${b.status}`).to.equal(false);
      expect([account, account2]).to.include(await identity(app));
      const gone = await newApp(member);
      const [c, d] = await Promise.all([call('PUT', `/${String(gone._id)}/token-identity`, session(admin), { serviceAccountId: account }), call('DELETE', `/${String(gone._id)}`, session(admin2))]);
      expect([200, 404, 409], `chooses ${c.status}`).to.include(c.status);
      expect([200, 204, 409], `deletes ${d.status}`).to.include(d.status);
      if (d.status < 300) expect((await call('GET', `/${String(gone._id)}`, session(admin))).status, 'a deleted application stays deleted').to.equal(404);
    }
  });
});
