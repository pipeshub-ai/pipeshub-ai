/** The routes of dashboards on a real MongoDB (`npm run test:itest`). PostgreSQL: tests/stores/pg-dashboard-routes.itest.ts. */
import 'reflect-metadata';
import { randomUUID } from 'node:crypto';
import mongoose from 'mongoose';
import { APP_MONGO_DEFAULT_OPTIONS } from '../../../src/libs/repositories/fence';
import { Dashboard } from '../../../src/modules/dashboards/schema/dashboard.schema';
import { OAuthApp } from '../../../src/modules/oauth_provider/schema/oauth.app.schema';
import { Org } from '../../../src/modules/user_management/schema/org.schema';
import { Users } from '../../../src/modules/user_management/schema/users.schema';
import { describeEditInChat } from '../../stores/contract/dashboard-edit-in-chat.contract';
import { describeDashboardRoutes, type RoutesWorld } from '../../stores/contract/dashboard-routes.contract';
import { describeSharingRoutes } from '../../stores/contract/dashboard-sharing-routes.contract';

const uri = process.env.MONGO_IT_URI;
if (!uri) throw new Error('MONGO_IT_URI must be set for the MongoDB tests');
const docStore = process.env.DOC_STORE;
const id = (v: string): mongoose.Types.ObjectId => new mongoose.Types.ObjectId(v);

const world: RoutesWorld = {
  store: 'MongoDB',
  start: async () => {
    delete process.env.DOC_STORE;
    await mongoose.connect(uri, { ...APP_MONGO_DEFAULT_OPTIONS, dbName: `pipeshub_it_${randomUUID().slice(0, 8)}` });
    await Dashboard.syncIndexes();
  },
  stop: async () => {
    await mongoose.connection.dropDatabase();
    await mongoose.disconnect();
    if (docStore !== undefined) process.env.DOC_STORE = docStore;
  },
  newId: () => new mongoose.Types.ObjectId().toHexString(),
  newOrg: async () => {
    const name = randomUUID().slice(0, 8);
    const org = await Org.create({ domain: `${name}.example.com`, contactEmail: `owner-${name}@example.com`, accountType: 'business', registeredName: 'Matrix' });
    return String(org._id);
  },
  newPerson: async (orgId, role = 'member', fullName = 'Person') => {
    const user = await Users.create({ orgId, email: `${randomUUID()}@example.com`, fullName, role });
    return { orgId, userId: String(user._id) };
  },
  demote: (p) => Users.updateOne({ _id: p.userId }, { $set: { role: 'member' } }),
  appOf: async ({ orgId, userId }) => {
    await OAuthApp.collection.deleteMany({});
    await OAuthApp.collection.insertOne({ clientId: 'client-1', orgId: id(orgId), createdBy: id(userId), status: 'active', isDeleted: false });
  },
  states: {
    disabled: (p) => Users.updateOne({ _id: p.userId }, { $set: { isDisabled: true } }),
    deleted: (p) => Users.updateOne({ _id: p.userId }, { $set: { isDeleted: true } }),
    'turned into a service account': (p) => Users.collection.updateOne({ _id: id(p.userId) }, { $set: { kind: 'service' } }),
    'gone for good': (p) => Users.collection.deleteOne({ _id: id(p.userId) }),
    'of a removed organisation': (p) => Org.updateOne({ _id: p.orgId }, { $set: { isDeleted: true } }),
    'moved to another organisation': async (p) => Users.collection.updateOne({ _id: id(p.userId) }, { $set: { orgId: id(await world.newOrg()) } }),
  },
  stored: () => Dashboard.collection.find({}).sort({ _id: 1 }).toArray(),
  as: (_person, fn) => fn(),
};

describeDashboardRoutes(world);
describeSharingRoutes(world);
describeEditInChat(world);
