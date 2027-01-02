import { AIServiceCommand } from '../../../../../libs/commands/ai_service/ai.service.command';
import { HttpMethod } from '../../../../../libs/enums/http-methods.enum';
import { createPlainFirstTurn } from '../../../utils/first-turn';
import {
  appendPlainFollowUp,
  plainFollowUpContext,
} from '../../../utils/follow-up-turn';
import { conversationTitleFromQuery } from '../../../utils/quoted-selection';
import { DEFAULT_RUN_LIMITS } from '../../../utils/turn-stream';
import { formatPreviousConversations } from '../../../utils/utils';
import { answersOnlyTurns, readByOthers } from '../../../utils/earlier-turns';
import { TurnExtension } from './turn-extension';

/** A conversation with one author: the route guard is the only precondition and its own assistant or agent answers. */
export const defaultTurnExtension: TurnExtension = {
  screenFirstSend: () => undefined,
  prepareFirstSend: ({ target }) => Promise.resolve({ responder: { target } }),
  createFirstTurn: (input) => createPlainFirstTurn(input),
  replyWithoutRun: () => Promise.resolve(false),
  responderFor: (_req, target) => ({ target }),
  respondingAgentKeyOf: () => undefined,
  appendFollowUp: (input) => appendPlainFollowUp(input),
  followUpContext: (req, turn, deps) => plainFollowUpContext(turn, deps, req),
  regenerationContext: ({ conversation, history }) => {
    const turns = formatPreviousConversations(history);
    return Promise.resolve({
      // In a chat others read, the earlier answers' text only: what their tools returned is never given again.
      previousConversations: readByOthers(conversation)
        ? answersOnlyTurns(turns)
        : turns,
      aiPayload: {},
    });
  },
  createdFrameFields: () => ({}),
  aiPayloadFields: () => ({}),
  cancelRun: ({ req, appConfig, conversationId, runId }) =>
    new AIServiceCommand<unknown>({
      uri: `${appConfig.aiBackend}/api/v1/chat/cancel`,
      method: HttpMethod.POST,
      headers: {
        ...(req.headers as Record<string, string>),
        'Content-Type': 'application/json',
      },
      body: { runId, conversationId },
    }).execute(),
  toolCardFor: () => undefined,
  relayedCustomEvents: new Set<string>(['user_input', 'steer_read']),
  streamFor: () => ({
    respondingAgentView: () => Promise.resolve(undefined),
    runLimits: () => DEFAULT_RUN_LIMITS,
  }),
  queryForValidation: (query) => query,
  titleRule: () => Promise.resolve(conversationTitleFromQuery),
};
