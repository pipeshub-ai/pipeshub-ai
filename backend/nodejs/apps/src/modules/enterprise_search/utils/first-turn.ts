import { searchedScopeOf } from './ai-chat-payload';
import {
  scheduledTurnOf,
  scheduledTurnOrigin,
} from '../../agent-harness/transport/scheduled-turn-mark';
import { CONVERSATION_STATUS } from '../constants/constants';
import type { NewSession } from '../../../libs/repositories/conversation';
import { conversationExtensions } from '../services/conversation/conversation-extensions';
import {
  AppendedTurn,
  FirstTurnInput,
} from '../services/conversation/turn/turn-extension';
import { withUnnamedWords } from '../../agent-harness/domain/sources-given';
import { repeatsThread } from '../services/conversation/http/thread-turn';
import { FollowUpBody } from './follow-up-turn';
import { openConversation } from './non-streaming-chat';
import { sentRunId } from '../services/conversation/turn/turn-run';
import { conversationTitleFromQuery } from './quoted-selection';
import { BadRequestError } from '../../../libs/errors/http.errors';
import { TEMPORARY_CHAT_TITLE, temporaryExpiry } from './temporary-chat';
import {
  buildUserQueryMessage,
  extractModelInfo,
  storedScopeOf,
} from './utils';
import { givenWithPicks, viewerOf } from './viewer-redaction';

export type { FirstTurnInput } from '../services/conversation/turn/turn-extension';

/**
 * A schedule's classic turn (ADR-SCH-02 D3): its conversation takes the id derived from the firing, so a second start
 * of the firing meets the one the first made, is named after the schedule and records which schedule made it.
 */
const scheduledSessionFields = (
  input: FirstTurnInput,
): Pick<NewSession, 'id' | 'title' | 'metadata'> => {
  const mark = scheduledTurnOf(input.req);
  if (mark === null) return {};
  return {
    id: mark.conversationId,
    title: mark.title,
    metadata: { origin: scheduledTurnOrigin(mark) },
  };
};

const sessionFields = (
  input: FirstTurnInput,
  authorUserId: string,
  orgId: string,
): NewSession => {
  const { target, link } = input;
  const body = input.body as FollowUpBody;
  const isTemporary = target.kind === 'assistant' && body.temporary === true;
  if (isTemporary && link.projectId) {
    throw new BadRequestError('Temporary chats cannot be added to a project');
  }
  return {
    orgId,
    userId: authorUserId,
    initiator: authorUserId,
    title: isTemporary
      ? TEMPORARY_CHAT_TITLE
      : conversationTitleFromQuery(body.query),
    lastActivityAt: Date.now(),
    status: CONVERSATION_STATUS.INPROGRESS,
    modelInfo: extractModelInfo(body),
    ...(target.kind === 'agent'
      ? {
          agentKey: target.agentKey,
          sessionType: 'agent',
          // The unified chatSessions schema cannot default this: it also backs plain chats.
          conversationSource: 'agent_chat',
        }
      : { sessionType: 'chat' }),
    ...scheduledSessionFields(input),
    ...(isTemporary ? { isTemporary: true, expiresAt: temporaryExpiry() } : {}),
    ...(link.projectId
      ? {
          // The id of the project that passed the access check: a request may spell it in capitals, which listings
          // of the project never match.
          projectId: link.project?._id ?? link.projectId,
          projectVisibility: link.projectVisibility,
        }
      : {}),
  };
};

/** Creates the conversation and the caller's first `user_query` together. */
export async function createPlainFirstTurn(
  input: FirstTurnInput,
): Promise<AppendedTurn> {
  const body = input.body as FollowUpBody;
  const authorUserId = String(input.userId);
  const orgId = String(input.orgId);
  const userMessage = buildUserQueryMessage(
    body.query,
    storedScopeOf(body, input.link.projectId != null),
    body.chatMode,
    input.attachments,
    input.command,
    // The run's id too, so its asker can still stop it after a reload.
    { authorUserId, ...sentRunId(body) },
    body.reasoningEffort,
  );
  const session = sessionFields(input, authorUserId, orgId);
  const [{ conversation, userRow }, given] = await Promise.all([
    openConversation(session, userMessage),
    // Said, not left out: an answer with none is from before it was kept, or can't say what it was given.
    givenWithPicks(
      input.deps.appConfig,
      viewerOf(authorUserId, orgId),
      userMessage.appliedFilters,
      { recordIds: [], complete: true },
      // A project's own sources are no more its asker's pick than an agent's are.
      {
        agentChat:
          input.target.kind === 'agent' || session.projectId !== undefined,
        sent: searchedScopeOf(body as Record<string, unknown>),
      },
    ),
  ]);
  const unnamedWords = repeatsThread(input.req);
  return {
    conversation,
    userRow,
    run: {
      requestedBy: authorUserId,
      inReplyTo: userRow._id,
      sourcesGiven: unnamedWords ? withUnnamedWords(given) : given,
      ...(unnamedWords && { unnamedWords: true as const }),
      ...sentRunId(body),
    },
  };
}

/** Creates the conversation with the caller's first message, through the turn extension. */
export const createFirstTurn = (input: FirstTurnInput): Promise<AppendedTurn> =>
  conversationExtensions().turns.createFirstTurn(input);
