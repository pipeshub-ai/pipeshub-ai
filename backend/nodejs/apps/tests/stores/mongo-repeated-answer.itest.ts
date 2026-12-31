/** The contract in ./contract/repeated-answer.contract on a real MongoDB replica set (MONGO_IT_URI). */
import 'reflect-metadata';
import mongoose from 'mongoose';
import { MongoService } from '../../src/libs/services/mongo.service';
import { setConversationRepository } from '../../src/libs/repositories/conversation';
import { MongoConversationRepository } from '../../src/libs/repositories/conversation/mongo';
import { ChatSessionMessage } from '../../src/modules/enterprise_search/schema/chat.session.message.schema';
import { describeRepeatedAnswerContract } from './contract/repeated-answer.contract';

(process.env.MONGO_IT_URI ? describe : describe.skip)('an answer that repeats an earlier one, on MongoDB', function () {
  this.timeout(120_000);
  const mongo = new MongoService({ uri: process.env.MONGO_IT_URI!, db: 'repeated_answer_itest' } as never);
  const repo = new MongoConversationRepository();
  before(async () => {
    await mongo.initialize();
    for (const model of Object.values(mongoose.models)) await model.createCollection().catch(() => undefined);
    setConversationRepository(repo);
  });
  after(async () => {
    setConversationRepository();
    await mongoose.connection.dropDatabase().catch(() => undefined);
    await mongo.destroy();
  });
  describeRepeatedAnswerContract({
    repo,
    newId: () => new mongoose.Types.ObjectId().toHexString(),
    asStoredBefore: (id) => ChatSessionMessage.collection.updateMany(
      { sessionId: new mongoose.Types.ObjectId(id) },
      {
        $unset: {
          provenance: 1, labelVer: 1, labelHistory: 1, sourcesRead: 1, sourcesGiven: 1, earlierResults: 1, memoryServable: 1,
          runId: 1, runOutcome: 1, inReplyTo: 1, requestedBy: 1, authorUserId: 1,
        },
      },
    ),
  });
});
