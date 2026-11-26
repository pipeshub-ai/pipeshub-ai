import { Schema, model } from 'mongoose';
import { slackThreadLinkTtlSeconds } from '../types';

export interface SlackThreadDocument {
  threadId: string;
  conversationId: string;
  botId: string;
  /** The link's organisation, for a repository that serves several (`installSlackBotEdition`); unset here. */
  orgId?: string;
  email: string;
  createdAt?: Date;
  updatedAt?: Date;
}

const slackThreadSchema = new Schema<SlackThreadDocument>(
  {
    threadId: { type: String, required: true },
    conversationId: { type: String, required: true },
    botId: { type: String, required: true },
    orgId: { type: String },
    email: { type: String, required: true },
  },

  { timestamps: true },
);

/** Indexes the bot's start-up clean-up of legacy indexes leaves in place. */
export const SLACK_THREAD_INDEXES = ['link_ttl', 'by_conversation'] as const;

// Read once at build: a changed lifetime needs `collMod` on the existing index.
slackThreadSchema.index(
  { updatedAt: 1 },
  { name: 'link_ttl', expireAfterSeconds: slackThreadLinkTtlSeconds() },
);
slackThreadSchema.index({ conversationId: 1 }, { name: 'by_conversation' });

export const SlackThread = model<SlackThreadDocument>(
  'Conversation',
  slackThreadSchema,
  'slack_conversations',
);
