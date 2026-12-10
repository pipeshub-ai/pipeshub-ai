/**
 * Slack thread repository: which assistant conversation a Slack thread (per
 * bot and person) continues.
 */
export interface SlackThreadRepository {
  /** The conversation id for this thread, bot and person; null when none. A hit renews the link's lifetime. */
  getConversationId(
    threadId: string,
    botId: string,
    email: string,
  ): Promise<string | null>;
  /** Creates or replaces the link. */
  saveConversationId(row: {
    threadId: string;
    conversationId: string;
    botId: string;
    email: string;
  }): Promise<void>;
  /** Removes the links to these conversations of the org (their purge); how many it removed. */
  deleteByConversationIds(
    orgId: string,
    conversationIds: readonly string[],
  ): Promise<number>;
}

const SLACK_THREAD_LINK_DAYS = 90;

/**
 * How long a thread's link to its conversation lasts after its last use: 90 days, or `SLACK_THREAD_MAP_TTL_SECONDS`
 * (tests). A thread quiet for longer starts a new conversation.
 */
export function slackThreadLinkTtlSeconds(
  env: NodeJS.ProcessEnv = process.env,
): number {
  const raw = Number(env.SLACK_THREAD_MAP_TTL_SECONDS);
  return Number.isInteger(raw) && raw > 0
    ? raw
    : SLACK_THREAD_LINK_DAYS * 24 * 3600;
}
