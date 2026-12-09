/**
 * PostgreSQL implementation of the Slack thread repository (`DOC_STORE=postgres`). The bot has no session: with an org in context
 * the link is that org's, otherwise it is the install's organisation's (an extension that serves several organisations replaces
 * this repository with one that finds the organisation of a thread).
 */
import { MissingOrgContext } from '../../context/orgContext';
import { installOrg } from '../oauth-app/pg-org';
import { stripNul } from '../strip-nul';
import { asOrg, inUnit, orgForKey } from '../pg-util';
import type { SlackThreadRepository } from './types';
import type { Importable, ImportStats, NeutralDoc } from '../import';
import { importSlackThreadDocs } from './pg-import';
import { kernelTx } from '../pg';
import type { Tx } from '../uow';

export class PgSlackThreadRepository
  implements SlackThreadRepository, Importable
{
  /** The migration copy: documents as they were stored (see ./pg-import.ts). */
  importBatch(
    _collection: string,
    docs: NeutralDoc[],
    tx: Tx,
  ): Promise<ImportStats> {
    return importSlackThreadDocs(kernelTx(tx), docs);
  }
  async getConversationId(
    threadId: string,
    botId: string,
    email: string,
  ): Promise<string | null> {
    const [thread, bot, mail] = stripNul(
      [threadId, botId, email],
      'slack-thread',
      'key',
    );
    const org = await orgForKey(installOrg);
    if (!org) return null;
    // The link's lifetime counts from its last use, not from its creation.
    return asOrg(org, () =>
      inUnit(undefined, { write: true }, async (k) => {
        const { rows } = await k.query<{ conversation_id: string }>(
          '/* pipeshub:integrations.slack_thread_get */ UPDATE integrations.slack_threads SET updated_at = $5 WHERE org_id = $1 AND thread_id = $2 AND bot_id = $3 AND email = $4 RETURNING conversation_id',
          [k.orgId, thread, bot, mail, new Date()],
        );
        return rows[0]?.conversation_id ?? null;
      }),
    );
  }

  async deleteByConversationIds(
    orgId: string,
    conversationIds: readonly string[],
  ): Promise<number> {
    if (conversationIds.length === 0) return 0;
    return asOrg(orgId, () =>
      inUnit(undefined, { write: true }, async (k) => {
        const r = await k.query(
          '/* pipeshub:integrations.slack_thread_delete_by_conversation */ DELETE FROM integrations.slack_threads WHERE org_id = $1 AND conversation_id = ANY($2::text[])',
          [k.orgId, [...conversationIds]],
        );
        return r.rowCount ?? 0;
      }),
    );
  }

  async saveConversationId(row: {
    threadId: string;
    conversationId: string;
    botId: string;
    email: string;
  }): Promise<void> {
    const r = stripNul(row, 'slack-thread', 'row');
    const org = await orgForKey(installOrg);
    if (!org)
      throw new MissingOrgContext(
        'a Slack thread is saved for an organisation: the install has none yet',
      );
    await asOrg(org, () =>
      inUnit(undefined, { write: true }, async (k) => {
        const now = new Date();
        await k.query(
          `/* pipeshub:integrations.slack_thread_save */ INSERT INTO integrations.slack_threads (org_id, thread_id, bot_id, email, conversation_id, created_at, updated_at)
             VALUES ($1, $2, $3, $4, $5, $6, $6)
             ON CONFLICT (org_id, thread_id, bot_id, email) DO UPDATE SET conversation_id = EXCLUDED.conversation_id, updated_at = EXCLUDED.updated_at`,
          [k.orgId, r.threadId, r.botId, r.email, r.conversationId, now],
        );
      }),
    );
  }
}
