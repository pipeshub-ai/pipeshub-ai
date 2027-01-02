import type { ConversationRepository } from '../../../libs/repositories/conversation';
import { isValidId } from '../../../libs/repositories/ids';
import { Logger } from '../../../libs/services/logger.service';
import { canonicalJson } from '../../../libs/utils/canonical-json';
import {
  DASHBOARD_PROPOSAL_PART,
  proposalIn,
} from '../../agent-harness/domain/dashboard-proposals';
import { idOf } from '../../enterprise_search/services/conversation/privacy/visibility';
import {
  askerOf,
  type ViewerMessage,
} from '../../enterprise_search/utils/viewer-redaction';

const logger = Logger.getInstance({ service: 'Dashboard proposals' });

/** What the audit line of a save may say of where the dashboard came from. */
export type DashboardOrigin = 'proposal' | 'page';

/** A dashboard a person saved, and the card the page says it was saved from. */
export interface SavedDashboard {
  /** Of the token, never of the body. */
  orgId: string;
  userId: string;
  /** The dashboard that was saved over; absent for a new one. */
  dashboardId?: string;
  definition: unknown;
  /** Where the page says the card is. Read as a hint: nothing is believed that the answer itself does not hold. */
  conversationId?: string;
  messageId?: string;
  proposalId?: string;
}

/** Whether a saved dashboard is one an answer suggested to the person who saved it. */
export interface ProposalOrigin {
  /** Never rejects: what cannot be found or read came from the page. */
  originOf(saved: SavedDashboard): Promise<DashboardOrigin>;
}

type Chats = Pick<ConversationRepository, 'findMessage' | 'findById'>;
type Json = Record<string, unknown>;

const isObject = (value: unknown): value is Json =>
  value !== null && typeof value === 'object' && !Array.isArray(value);

/**
 * Whether `saved` says what was suggested. A new tile is suggested without an id and saved with the one it was given, so
 * the id counts only where the suggestion has one.
 */
const sameContent = (suggested: Json, saved: unknown): boolean => {
  if (!isObject(saved)) return false;
  const { tiles: suggestedTiles, ...suggestedRest } = suggested;
  const { tiles, ...rest } = saved;
  if (!Array.isArray(suggestedTiles) || !Array.isArray(tiles)) return false;
  const kept = (tiles as unknown[]).map((tile, place) => {
    const first: unknown = (suggestedTiles as unknown[])[place];
    if (!isObject(tile) || !isObject(first) || 'id' in first) return tile;
    const { id: _given, ...said } = tile;
    return said;
  });
  return (
    canonicalJson([suggestedRest, suggestedTiles]) ===
    canonicalJson([rest, kept])
  );
};

/** Whether `saved`'s person asked for the row, as the reader rules take it: a row that names nobody is its chat's owner's. */
const askedBy = async (
  chats: Chats,
  row: ViewerMessage,
  { conversationId, orgId, userId }: SavedDashboard,
): Promise<boolean> => {
  const chat = await chats.findById(conversationId as string);
  const ownerId = idOf(chat?.userId);
  return (
    idOf(chat?.orgId) === orgId &&
    ownerId !== undefined &&
    askerOf(row, userId, ownerId) === userId
  );
};

/**
 * Looks at the one answer the page names. A saved dashboard keeps no link to it: whoever reads the dashboard later is
 * told nothing of the chat it came from.
 */
export const proposalsInChats = (chatsOf: () => Chats): ProposalOrigin => ({
  async originOf(saved) {
    const { conversationId, messageId, proposalId } = saved;
    if (
      typeof conversationId !== 'string' ||
      typeof messageId !== 'string' ||
      !isValidId(conversationId) ||
      !isValidId(messageId)
    )
      return 'page';
    try {
      const chats = chatsOf();
      const row = await chats.findMessage(
        conversationId,
        saved.orgId,
        messageId,
      );
      if (
        row === null ||
        (row.messageType !== 'bot_response' && row.messageType !== 'error')
      )
        return 'page';
      const parts: unknown = row.parts;
      const proposal = (Array.isArray(parts) ? (parts as unknown[]) : [])
        .filter(
          (part) => isObject(part) && part.type === DASHBOARD_PROPOSAL_PART,
        )
        .map(proposalIn)
        .find((one) => one?.proposalId === proposalId);
      return proposal !== undefined &&
        proposal.dashboardId === saved.dashboardId &&
        sameContent(proposal.definition, saved.definition) &&
        (await askedBy(chats, row, saved))
        ? 'proposal'
        : 'page';
    } catch (error) {
      logger.warn('dashboard.proposal_unread', {
        error_type: error instanceof Error ? error.name : typeof error,
      });
      return 'page';
    }
  },
});
