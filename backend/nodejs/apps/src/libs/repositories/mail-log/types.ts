/**
 * Mail log repository: the audit record of each email the server sent.
 */
export interface MailLogEntry {
  orgId?: string;
  subject?: string;
  from: string;
  // Required by the store; a missing one fails the write, which the caller logs.
  to?: string[];
  cc?: string[];
  emailTemplateType: string;
}

export interface MailLogRepository {
  record(entry: MailLogEntry): Promise<void>;
  /**
   * Deletes up to `limit` entries of `orgId` written before `cutoff`, oldest first; with `dryRun` only counts them.
   * Null is the entries with no organisation (none on PostgreSQL). Returns how many (would) go.
   */
  purgeBatch(
    orgId: string | null,
    opts: { cutoff: Date; limit: number; dryRun: boolean },
  ): Promise<{ deleted: number }>;
}
