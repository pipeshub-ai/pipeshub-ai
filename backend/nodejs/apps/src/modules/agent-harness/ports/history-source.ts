import type { CardOptionAccess } from '../../../libs/utils/card-options-access';
import {
  AccountedConversation,
  ConversationHistory,
} from '../domain/session-import';
import { ConversationRef } from './conversation-writer';

/**
 * The conversation as history (P1b T3), read inside the admission
 * transaction; browser-supplied history is never used.
 */
export interface HistorySource<Tx = unknown> {
  /**
   * Each message's history entries, and what the harness has accounted for:
   * `accounted` when the transaction already holds it (the session's bind),
   * else read from the session. `ownerId`: the session's owner, when the caller holds it; a turn whose row names
   * anyone else says whose it is (`sender`). `neverHandedOver`: as the bind saw it (`SessionBinding`). `access`:
   * which card options that name a record the entries keep; by default none, as a run's history and import must be
   * (`NO_RECORD_OPTIONS`).
   */
  read(
    ref: ConversationRef & { ownerId?: string; neverHandedOver?: boolean },
    tx: Tx,
    accounted?: AccountedConversation,
    access?: CardOptionAccess,
  ): Promise<ConversationHistory>;
}
