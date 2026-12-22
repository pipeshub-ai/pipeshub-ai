import mongoose, { connect as __connect, ConnectOptions } from 'mongoose';
import { MONGO_DB_NAME } from '../../enums/db.enum';
import { fenceClientOptions, installMongoFence } from '../fence';
import {
  SLACK_THREAD_INDEXES,
  SlackThread,
} from './schema/slack-thread.schema';
import type { SlackThreadRepository } from './types';
import { getCurrentOrgId } from '../../context/orgContext';
import { getIdentityPort } from '../identity';

/** Opens this process's connection (the Slack bot runs apart from the API). */
export const connect = async (
  url: string = process.env.MONGO_URI ?? '',
  opts: ConnectOptions = {},
): Promise<void> => {
  if (url === '') {
    throw new Error('MONGO_URI environment variable is not set.');
  }
  // the bot writes the same MongoDB as the API: with DOC_STORE_FENCE=on its writes check the store fence too, and its connections carry
  // the armed name, so a move can see that every writer is fenced
  installMongoFence(mongoose.mongo.Collection);
  try {
    await __connect(url, {
      dbName: MONGO_DB_NAME,
      ...fenceClientOptions(),
      ...opts,
    });
    console.log('mongodb running'); // Consider using a proper logger
  } catch (err) {
    console.error('mongodb connection error:', err); // Consider using a proper logger
    throw err; // Re-throw the error to ensure the app fails to start if DB connection fails
  }
};

/**
 * Checks for and drops every index but `_id` and the schema's own (legacy thread/bot indexes).
 */
export const dropLegacyThreadBotIndex = async (): Promise<void> => {
  try {
    const indexes = await SlackThread.collection.getIndexes();
    const kept = new Set<string>(['_id_', ...SLACK_THREAD_INDEXES]);
    for (const [indexName] of Object.entries(indexes)) {
      if (kept.has(indexName)) {
        continue;
      }

      console.log(`Dropping legacy index: ${indexName}`);
      await SlackThread.collection.dropIndex(indexName);
      console.log(`Successfully dropped legacy index: ${indexName}`);
    }
  } catch {
    console.warn(
      'Error checking/dropping legacy index/the index does not exist',
    );
  }
};

export class MongoSlackThreadRepository implements SlackThreadRepository {
  async getConversationId(
    threadId: string,
    botId: string,
    email: string,
  ): Promise<string | null> {
    // The link's lifetime counts from its last use, not from its creation.
    const record = await SlackThread.findOneAndUpdate(
      { threadId, botId, email },
      { $set: { updatedAt: new Date() } },
      { timestamps: false },
    );
    return record ? record.conversationId : null;
  }

  async deleteByConversationIds(
    orgId: string,
    conversationIds: readonly string[],
  ): Promise<number> {
    if (conversationIds.length === 0) return 0;
    // A link saved before links named their organisation matches by conversation alone (ids are unique; it expires anyway).
    const removed = await SlackThread.deleteMany({
      conversationId: { $in: [...conversationIds] },
      $or: [{ orgId }, { orgId: { $exists: false } }],
    });
    return removed.deletedCount;
  }

  async saveConversationId({
    threadId,
    conversationId,
    botId,
    email,
  }: {
    threadId: string;
    conversationId: string;
    botId: string;
    email: string;
  }): Promise<void> {
    // the bound organisation, else the install's, as the PostgreSQL store keys it
    const orgId = getCurrentOrgId() ?? (await getIdentityPort().oldestOrgId());
    await SlackThread.updateOne(
      { threadId, botId, email },
      { $set: { conversationId, ...(orgId ? { orgId } : {}) } },
      { upsert: true },
    );
  }
}
