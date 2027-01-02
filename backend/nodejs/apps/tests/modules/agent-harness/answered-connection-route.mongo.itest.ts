/** A schedule's answered card through the real conversation router, on a MongoDB replica set. */
import 'reflect-metadata';
import mongoose, { Model } from 'mongoose';
import { ChatSession } from '../../../src/modules/enterprise_search/schema/chat.session.schema';
import { ChatSessionMessage } from '../../../src/modules/enterprise_search/schema/chat.session.message.schema';
import { OutboxEvent } from '../../../src/libs/repositories/outbox/schema/outbox.schema';
import { describeAnsweredConnectionRoute } from './support/answered-connection-route';
import {
  connectHarnessMongo,
  disconnectHarnessMongo,
  registerHarnessModels,
  resetHarnessMongo,
} from './support/harness-mongo';

registerHarnessModels([ChatSession, ChatSessionMessage, OutboxEvent] as unknown as Array<Model<never>>);

describe('a schedule’s answered card on a MongoDB replica set', function () {
  this.timeout(120_000);
  before(connectHarnessMongo);
  after(disconnectHarnessMongo);
  beforeEach(resetHarnessMongo);

  describeAnsweredConnectionRoute(() => String(new mongoose.Types.ObjectId()));
});
