/**
 * Who may pin what, on a real MongoDB with the real sign-in: every kind of token and state of the account on every route, and two
 * people with the same items. Runs with the MongoDB of `npm run test:itest`.
 */
import 'reflect-metadata';
import { randomUUID } from 'node:crypto';
import { expect } from 'chai';
import jwt from 'jsonwebtoken';
import mongoose from 'mongoose';
import sinon from 'sinon';
import { setDashboardRepository } from '../../../src/libs/repositories/dashboard';
import { MongoDashboardRepository } from '../../../src/libs/repositories/dashboard/mongo';
import { APP_MONGO_DEFAULT_OPTIONS } from '../../../src/libs/repositories/fence';
import { setItemPinRepository } from '../../../src/libs/repositories/item-pin';
import { AuthMiddleware } from '../../../src/libs/middlewares/auth.middleware';
import { AuthTokenService } from '../../../src/libs/services/authtoken.service';
import { Logger } from '../../../src/libs/services/logger.service';
import { DashboardsFeature } from '../../../src/modules/dashboards/feature';
import { ItemPin } from '../../../src/modules/pins/schema/item-pin.schema';
import { Org } from '../../../src/modules/user_management/schema/org.schema';
import { Users } from '../../../src/modules/user_management/schema/users.schema';
import { definition } from '../../stores/contract/dashboard.contract';
import { PIN_OPERATIONS, PinsHttp } from './support/pins-http';

const SECRET = 'pins-access-matrix-secret-0123456789';
const seconds = (): number => Math.floor(Date.now() / 1000);

interface Person {
  orgId: string;
  userId: string;
}

const bearer = (token: string): Record<string, string> => ({ authorization: `Bearer ${token}` });
const session = ({ orgId, userId }: Person, extra: object = { tokenClass: 'session' }): string =>
  jwt.sign({ userId, orgId, email: `${userId}@example.com`, role: 'member', iat: seconds() - 60, sst: (seconds() - 60) * 1000, ...extra }, SECRET, { expiresIn: '1h' });
const oauth = ({ orgId, userId }: Person, clientId = 'client-1', user = userId): string =>
  jwt.sign(
    { userId: user, orgId, iss: 'https://issuer.invalid', iat: seconds() - 60, exp: seconds() + 3600, jti: randomUUID(), scope: 'dashboard:read kb:read kb:write org:admin', client_id: clientId, tokenType: 'oauth' },
    SECRET,
  );

/** Every token but the app's own session. */
const REFUSED: Record<string, (p: Person) => Record<string, string>> = {
  'the app session, called by a tool': (p) => ({ ...bearer(session(p)), 'x-pipeshub-mcp-relay': 'any' }),
  "a run's copy of the session": (p) => bearer(session(p, { tokenClass: 'run' })),
  'a session of no class': (p) => bearer(session(p, {})),
  'a personal token': (p) => bearer(`phpat_${oauth(p, 'pat-1')}`),
  'an OAuth token': (p) => bearer(oauth(p)),
  "an app's own token": (p) => bearer(oauth(p, 'client-1', 'client-1')),
  "a service account's token": (p) => bearer(`phsvc_${oauth(p, 'svc-system:1')}`),
  'a forged session': (p) => bearer(jwt.sign({ ...p, role: 'member', tokenClass: 'session' }, 'another secret')),
  'no token': () => ({}),
};

describe('who may pin what, on a real MongoDB', function () {
  this.timeout(60_000);
  const uri = process.env.MONGO_IT_URI;
  if (!uri) throw new Error('MONGO_IT_URI must be set for the MongoDB tests');
  const api = new PinsHttp();
  const docStore = process.env.DOC_STORE;

  const newOrg = async (): Promise<string> => {
    const name = randomUUID().slice(0, 8);
    return String((await Org.create({ domain: `${name}.example.com`, contactEmail: `owner-${name}@example.com`, accountType: 'business', registeredName: 'Pins' }))._id);
  };
  const newPerson = async (orgId: string): Promise<Person> => {
    const user = await Users.create({ orgId, email: `${randomUUID()}@example.com`, fullName: 'Person', role: 'member' });
    return { orgId, userId: String(user._id) };
  };
  const make = async (owner: Person, title: string): Promise<string> => {
    const made = await new MongoDashboardRepository().create({ owner, definition: definition(title) });
    if (typeof made === 'string') throw new Error(made);
    return made._id;
  };
  const stored = (): Promise<unknown[]> => ItemPin.collection.find({}).sort({ _id: 1 }).toArray();
  const pinned = async (who: Person): Promise<string[]> => (await api.call('GET', '', bearer(session(who)))).body.items.map((i: { id: string }) => i.id);

  before(async () => {
    delete process.env.DOC_STORE;
    setDashboardRepository();
    setItemPinRepository();
    await mongoose.connect(uri, { ...APP_MONGO_DEFAULT_OPTIONS, dbName: `pipeshub_it_${randomUUID().slice(0, 8)}` });
    await ItemPin.syncIndexes();
    const verified = { verifyAccessToken: async (token: string) => jwt.verify(token, SECRET) as never };
    await api.start(new AuthMiddleware(Logger.getInstance(), new AuthTokenService(SECRET, `${SECRET}-scoped`), () => verified as never));
    api.connectors.files.set('a-file', { state: 'open', name: 'Chart' });
  });
  after(async () => {
    await api.stop();
    await mongoose.connection.dropDatabase();
    await mongoose.disconnect();
    setDashboardRepository();
    setItemPinRepository();
    if (docStore !== undefined) process.env.DOC_STORE = docStore;
  });
  beforeEach(() => {
    sinon.stub(DashboardsFeature, 'isOn').resolves(true);
    api.connectors.asked.length = 0;
  });
  afterEach(() => sinon.restore());

  it('only the app session of a person reads, adds or takes off a pin', async () => {
    const ada = await newPerson(await newOrg());
    const item = `dashboard/${await make(ada, 'Mine')}`;
    for (const { method, path } of PIN_OPERATIONS(item)) expect((await api.call(method, path, bearer(session(ada)))).status, method).to.be.oneOf([200, 204]);
    await api.call('PUT', `/${item}`, bearer(session(ada)));
    const before = await stored();
    api.connectors.asked.length = 0;
    for (const [name, headers] of Object.entries(REFUSED))
      for (const { method, path } of [...PIN_OPERATIONS(item), ...PIN_OPERATIONS('artifact/a-file')]) {
        const got = await api.call(method, path, headers(ada));
        expect(got.status, `${name}, ${method}: ${got.text}`).to.be.oneOf([401, 403]);
      }
    expect(await stored()).to.deep.equal(before);
    expect(api.connectors.asked, 'nobody was asked about a file').to.deep.equal([]);
  });

  it('an account that is no longer in good standing: nothing', async () => {
    const states: Record<string, object> = { disabled: { isDisabled: true }, deleted: { isDeleted: true }, 'a service account': { kind: 'service' }, 'of another organisation': { orgId: new mongoose.Types.ObjectId() } };
    for (const [state, change] of Object.entries(states)) {
      const ada = await newPerson(await newOrg());
      const item = `dashboard/${await make(ada, 'Mine')}`;
      await api.call('PUT', `/${item}`, bearer(session(ada)));
      await Users.collection.updateOne({ _id: new mongoose.Types.ObjectId(ada.userId) }, { $set: change });
      const before = await stored();
      for (const { method, path } of PIN_OPERATIONS(item)) expect((await api.call(method, path, bearer(session(ada)))).status, `${state}, ${method}`).to.be.oneOf([401, 403]);
      expect(await stored(), state).to.deep.equal(before);
    }
  });

  it("nobody sees, changes or is told of somebody else's pin, the owner of the item neither", async () => {
    const orgId = await newOrg();
    const [ada, bob, eve] = [await newPerson(orgId), await newPerson(orgId), await newPerson(await newOrg())];
    const id = await make(ada, 'Of Ada');
    for (const item of [`dashboard/${id}`, 'artifact/a-file']) expect((await api.call('PUT', `/${item}`, bearer(session(ada)))).status).to.equal(200);
    for (const other of [bob, eve]) {
      expect((await api.call('PUT', `/dashboard/${id}`, bearer(session(other)))).status, 'one she alone can open').to.equal(404);
      expect(await pinned(other)).to.deep.equal([]);
      expect((await api.call('DELETE', '/artifact/a-file', bearer(session(other)))).status).to.equal(204);
      await api.call('PUT', '/artifact/a-file', bearer(session(other)));
      expect(await pinned(other)).to.deep.equal(['a-file']);
    }
    expect(await pinned(ada)).to.deep.equal(['a-file', id]);
  });

  it('a reader pins what is shared with them; it is out of their list while it is not, and back in its place when it is again', async () => {
    const orgId = await newOrg();
    const [ada, bob] = [await newPerson(orgId), await newPerson(orgId)];
    const [first, second] = [await make(ada, 'Of Ada'), await make(bob, 'Of Bob')];
    const repo = new MongoDashboardRepository();
    const reads = { type: 'user' as const, id: bob.userId };
    const pin = async (id: string): Promise<number> => (await api.call('PUT', `/dashboard/${id}`, bearer(session(bob)))).status;
    const change = (shareRevision: number, how: 'add' | 'remove') => repo.setShares(ada, first, { version: 1, shareRevision }, { [how]: [reads] });
    expect(await pin(first), 'not shared yet').to.equal(404);
    await change(0, 'add');
    expect([await pin(first), await pin(second)]).to.deep.equal([200, 200]);
    expect(await pinned(bob)).to.deep.equal([second, first]);
    await change(1, 'remove');
    const before = await stored();
    expect(await pinned(bob)).to.deep.equal([second]);
    expect(await stored(), 'the pin is kept').to.deep.equal(before);
    await change(2, 'add');
    expect(await pinned(bob)).to.deep.equal([second, first]);
    await repo.unshareAll(orgId, first, ada.userId);
    expect(await pinned(bob), 'stopped by an administrator').to.deep.equal([second]);
  });

  it('a dashboard that went to somebody else is out of the list and back in it with the dashboard; the pin of a deleted one stays, as that of a closed one does', async () => {
    const orgId = await newOrg();
    const [ada, bob] = [await newPerson(orgId), await newPerson(orgId)];
    const id = await make(ada, 'Goes round');
    const repo = new MongoDashboardRepository();
    await api.call('PUT', `/dashboard/${id}`, bearer(session(ada)));
    await repo.handOver(orgId, ada.userId, bob.userId, 'all');
    expect(await pinned(ada)).to.deep.equal([]);
    await repo.giveBack(orgId, ada.userId);
    expect(await pinned(ada)).to.deep.equal([id]);
    await repo.remove(ada, id);
    expect(await pinned(ada)).to.deep.equal([]);
    expect(await ItemPin.countDocuments({ itemId: id })).to.equal(1);
    expect((await api.call('DELETE', `/dashboard/${id}`, bearer(session(ada)))).status).to.equal(204);
    expect(await ItemPin.countDocuments({ itemId: id })).to.equal(0);
  });
});
