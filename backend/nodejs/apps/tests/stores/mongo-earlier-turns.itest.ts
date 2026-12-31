/**
 * What the model is told of a chat's earlier turns, over a real MongoDB.
 *
 *   MONGO_IT_URI=mongodb://localhost:27017/?replicaSet=rs0 REPLICA_SET_AVAILABLE=true
 *   MONGO_IT_URI=mongodb://localhost:27017                 REPLICA_SET_AVAILABLE=false
 */
import 'reflect-metadata';
import { randomUUID } from 'crypto';
import mongoose from 'mongoose';
import { isReplicaSet } from '../../src/libs/utils/replica-set';
import { MongoService } from '../../src/libs/services/mongo.service';
import { MongoConversationRepository } from '../../src/libs/repositories/conversation/mongo';
import { setConversationRepository } from '../../src/libs/repositories/conversation';
import { ChatSessionMessage } from '../../src/modules/enterprise_search/schema/chat.session.message.schema';
import { describeEarlierTurnsContract } from './contract/earlier-turns.contract';

describe('the earlier turns a model is told of, on MongoDB', function () {
  this.timeout(60_000);
  const uri = process.env.MONGO_IT_URI;
  if (!uri) throw new Error('MONGO_IT_URI must be set for the MongoDB tests');
  const mongo = new MongoService({ uri, db: `pipeshub_it_${randomUUID().slice(0, 8)}` });
  const repo = new MongoConversationRepository();

  before(async () => {
    await mongo.initialize();
    // Collections must exist before a transaction touches them.
    for (const model of Object.values(mongoose.models)) await model.createCollection().catch(() => undefined);
    setConversationRepository(repo);
  });
  after(async () => {
    setConversationRepository();
    if (mongo.isConnected()) {
      await mongo.getConnection().dropDatabase();
      await mongo.destroy();
    }
  });

  describeEarlierTurnsContract({
    repo, newId: () => new mongoose.Types.ObjectId().toHexString(), transactional: isReplicaSet(), branches: true,
    withoutVersions: async (sessionId) => {
      await ChatSessionMessage.collection.updateMany({ sessionId: new mongoose.Types.ObjectId(sessionId) }, { $unset: { labelVer: '' } });
    },
  });
});
