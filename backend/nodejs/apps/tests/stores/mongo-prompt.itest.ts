/**
 * MongoPromptRepository and the prompt library API against a real MongoDB.
 *
 *   MONGO_IT_URI=mongodb://localhost:27017 npx cross-env TS_NODE_PROJECT=tsconfig.test.json mocha --no-config \
 *     --require reflect-metadata --require ts-node/register --extension ts --exit tests/stores/mongo-prompt.itest.ts
 */
import 'reflect-metadata';
import { randomUUID } from 'crypto';
import { expect } from 'chai';
import mongoose from 'mongoose';
import { MongoService } from '../../src/libs/services/mongo.service';
import { MongoPromptRepository } from '../../src/libs/repositories/prompt/mongo';
import { setPromptRepository } from '../../src/libs/repositories/prompt';
import { Prompt } from '../../src/modules/prompt_library/schema/prompt.schema';
import { describePromptContract } from './contract/prompt.contract';
import { describePromptApi } from '../modules/prompt_library/prompt-api.suite';

describe('MongoPromptRepository against a real MongoDB', function () {
  this.timeout(60000);
  const uri = process.env.MONGO_IT_URI;
  if (!uri) throw new Error('MONGO_IT_URI must be set for the MongoDB tests');
  const dbName = `pipeshub_it_${randomUUID().slice(0, 8)}`;
  let mongo: MongoService;
  const repo = new MongoPromptRepository();
  const newId = (): string => new mongoose.Types.ObjectId().toHexString();

  before(async () => {
    mongo = new MongoService({ uri, db: dbName });
    await mongo.initialize();
    await Prompt.syncIndexes();
    setPromptRepository(repo);
  });

  after(async () => {
    setPromptRepository();
    if (mongo?.isConnected()) {
      await mongo.getConnection().dropDatabase();
      await mongo.destroy();
    }
  });

  describePromptContract(() => ({ repo, newId }));
  describePromptApi(() => ({ newId }));

  describe('stored shape (Mongo)', () => {
    it('has the two list indexes, and no __v', async () => {
      const keys = (await Prompt.collection.indexes()).map((i) => JSON.stringify(i.key));
      expect(keys).to.include('{"orgId":1,"createdBy":1,"updatedAt":-1}');
      expect(keys).to.include('{"orgId":1,"visibility":1,"updatedAt":-1}');
      const p = await repo.create({ orgId: newId(), createdBy: newId(), title: 't', content: 'c' });
      const raw = await Prompt.collection.findOne({ _id: new mongoose.Types.ObjectId(p._id) });
      expect(Object.keys(raw!).sort()).to.deep.equal(['_id', 'content', 'createdAt', 'createdBy', 'orgId', 'title', 'updatedAt', 'visibility']);
    });
  });
});
