import type { NextFunction, RequestHandler, Response } from 'express';
import { getConversationRepository } from '../../../libs/repositories/conversation';
import type { SessionScope } from '../../../libs/repositories/conversation/types';
import { isValidId } from '../../../libs/repositories/ids';
import { getCurrentOrgId } from '../../../libs/context/orgContext';
import { ConflictError } from '../../../libs/errors/http.errors';
import { Logger } from '../../../libs/services/logger.service';
import type { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import {
  parseAnswerChoices,
  resolveAnswerChoice,
  type AnswerChoicesMessage,
  type ChosenAnswerChoice,
} from '../../../libs/utils/answer-choices';

const logger = Logger.getInstance({ service: 'Answer Choice Turn' });

/**
 * The body field a pick from an answer-choices block is carried in, set only here: the validators strip it from a
 * client's body, and this step removes any that is left before it decides. A turn that has it is not served by the
 * durable harness (an unknown body field keeps a turn on today's loop), which is the engine whose re-answer is
 * read-only.
 */
export const ANSWER_CHOICE_FIELD = 'answerChoice';

/** What Python is told of the pick: the block and the options picked with their records (resolved from the saved block). */
export const chosenAnswerChoiceOf = (
  body: Record<string, unknown>,
):
  | {
      blockId: string;
      options: ChosenAnswerChoice['options'];
      question: string;
    }
  | undefined => {
  const raw = body[ANSWER_CHOICE_FIELD];
  if (typeof raw !== 'object' || raw === null) return undefined;
  const { blockId, options, question } = raw as Partial<ChosenAnswerChoice>;
  const kept = parseAnswerChoices({
    id: blockId,
    label: 'x',
    options,
  });
  return kept !== undefined && typeof question === 'string' && question !== ''
    ? { blockId: kept.id, options: kept.options, question }
    : undefined;
};

/** Picks being run, so one made twice at once (two tabs) runs once even before the first is saved. */
const inFlight = new Set<string>();

/**
 * On the add-message routes, after validation: when `answers` names an answer-choices block saved on this
 * conversation, the ids are checked against the block and the turn becomes a read-only re-answer of the original
 * question, taken from the saved history and not from the client's text. A block already picked from is refused
 * (409). Answers that do not check against the block are dropped and the message goes on as a plain follow-up. A
 * lookup that fails refuses the turn.
 */
export const answerChoiceTurn =
  (scopeOf: (req: AuthenticatedUserRequest) => SessionScope): RequestHandler =>
  async (rawReq, res: Response, next: NextFunction): Promise<void> => {
    const req = rawReq as AuthenticatedUserRequest;
    const body = req.body as Record<string, unknown> | null | undefined;
    if (body === undefined || body === null || typeof body !== 'object') {
      next();
      return;
    }
    Reflect.deleteProperty(body, ANSWER_CHOICE_FIELD);
    if (!Array.isArray(body.answers) || body.answers.length === 0) {
      next();
      return;
    }
    let claimed: string | undefined;
    try {
      const conversationId = req.params.conversationId ?? '';
      const userId: unknown = req.user?.userId;
      // The org the request is bound to (the verified token's), never a field a body or a caller could set.
      const orgId = getCurrentOrgId();
      if (
        !isValidId(conversationId) ||
        typeof userId !== 'string' ||
        userId === '' ||
        !orgId
      ) {
        next();
        return;
      }
      const repo = getConversationRepository();
      const session = await repo.findForTurn(scopeOf(req), conversationId, {
        orgId,
        userId,
      });
      // Not the owner's conversation: the route's own check refuses it.
      if (session === null) {
        next();
        return;
      }
      const rows = await repo.listMessages(session._id, { orgId });
      const messages = rows.map((row) => row.dto as AnswerChoicesMessage);
      const resolved = resolveAnswerChoice(messages, body.answers);
      if (resolved.kind === 'refused') {
        logger.warn('Answer choice ids do not check; answers ignored');
        delete body.answers;
      } else if (resolved.kind === 'already_chosen') {
        next(new ConflictError('This choice was already used'));
        return;
      } else if (resolved.kind === 'chosen') {
        const key = `${orgId}:${conversationId}:${resolved.choice.blockId}`;
        if (inFlight.has(key)) {
          next(new ConflictError('This choice is already being used'));
          return;
        }
        inFlight.add(key);
        claimed = key;
        const release = (): void => {
          inFlight.delete(key);
        };
        res.once('close', release);
        res.once('finish', release);
        body[ANSWER_CHOICE_FIELD] = resolved.choice;
      }
      next();
    } catch (error) {
      // A lookup that failed is no answer: the turn is refused, never run without the pick's read-only restriction.
      if (claimed !== undefined) inFlight.delete(claimed);
      delete body.answers;
      Reflect.deleteProperty(body, ANSWER_CHOICE_FIELD);
      next(error);
    }
  };
