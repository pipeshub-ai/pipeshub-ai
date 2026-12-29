/**
 * The push credential of a custom source over MongoDB.
 *
 *   MONGO_IT_URI=mongodb://localhost:27017/?replicaSet=rs0
 */
import 'reflect-metadata';
import { randomUUID } from 'crypto';
import mongoose from 'mongoose';
import { MongoService } from '../../../src/libs/services/mongo.service';
import { setUserRepository } from '../../../src/libs/repositories/user';
import { MongoUserRepository } from '../../../src/libs/repositories/user/mongo';
import { setGroupRepository } from '../../../src/libs/repositories/group';
import { MongoGroupRepository } from '../../../src/libs/repositories/group/mongo';
import { setOAuthAppRepository } from '../../../src/libs/repositories/oauth-app';
import { MongoOAuthAppRepository } from '../../../src/libs/repositories/oauth-app/mongo';
import { setOAuthTokenRepository } from '../../../src/libs/repositories/oauth-token';
import { MongoOAuthTokenRepository } from '../../../src/libs/repositories/oauth-token/mongo';
import { setIdentityLookup } from '../../../src/libs/repositories/identity-lookup';
import { MongoIdentityLookup } from '../../../src/libs/repositories/identity-lookup/mongo';
import { makeOrgContext, runWithOrgContext } from '../../../src/libs/context/orgContext';
import { Users } from '../../../src/modules/user_management/schema/users.schema';
import { UserGroups } from '../../../src/modules/user_management/schema/userGroup.schema';
import { OAuthApp } from '../../../src/modules/oauth_provider/schema/oauth.app.schema';
import { OAuthAccessToken } from '../../../src/modules/oauth_provider/schema/oauth.access_token.schema';
import { describeSourceCredentials } from '../../stores/contract/custom-source-credential.contract';

describe('custom source credentials on MongoDB', function () {
  this.timeout(120_000);
  const uri = process.env.MONGO_IT_URI;
  if (!uri) throw new Error('MONGO_IT_URI must be set for the MongoDB tests');
  let mongo: MongoService;

  before(async () => {
    mongo = new MongoService({ uri, db: `pipeshub_it_${randomUUID().slice(0, 8)}` });
    await mongo.initialize();
    for (const m of [Users, UserGroups, OAuthApp, OAuthAccessToken]) {
      await m.createCollection();
      await m.init();
    }
    setUserRepository(new MongoUserRepository());
    setGroupRepository(new MongoGroupRepository());
    setOAuthAppRepository(new MongoOAuthAppRepository());
    setOAuthTokenRepository(new MongoOAuthTokenRepository());
    setIdentityLookup(new MongoIdentityLookup());
  });

  after(async () => {
    setUserRepository();
    setGroupRepository();
    setOAuthAppRepository();
    setOAuthTokenRepository();
    setIdentityLookup();
    if (mongo?.isConnected()) {
      await mongo.getConnection().dropDatabase();
      await mongo.destroy();
    }
  });

  describeSourceCredentials({
    org: async () => String(new mongoose.Types.ObjectId()),
    inOrg: async (orgId, fn) =>
      await runWithOrgContext(makeOrgContext({ orgId, userId: 'u1', kind: 'user', source: 'jwt' }), fn),
  });
});
