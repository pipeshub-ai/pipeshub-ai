import type { Request, RequestHandler } from 'express';
import { carriesThreadText } from '../../../../../integrations/slack-bot/src/utils/thread-text';
import { pinTurnHistory } from '../../../../agent-harness/transport/pinned-history';

const threadTurns = new WeakSet<Request>();

/** Slack's own ids for a direct message with the bot; a channel's and a group message's start with another letter. */
const DIRECT_MESSAGE = /^D[A-Z0-9]+$/;

/** Whether the turn came from the bot's own direct message with the person, as the thread it names says. */
const inDirectMessage = (body: unknown): boolean => {
  const thread = (body as { slackThread?: { channel?: unknown } } | undefined)
    ?.slackThread;
  return (
    typeof thread?.channel === 'string' && DIRECT_MESSAGE.test(thread.channel)
  );
};

/** Whether the turn is given only what its thread says (`threadTurn`). */
export const isThreadTurn = (req: object | undefined): boolean =>
  req !== undefined && threadTurns.has(req as Request);

/**
 * Whether the turn's question repeats what its thread says, whose sources nobody names: with no turn of the chat given
 * to it, it was given something all the same.
 */
export const repeatsThread = (req: object | undefined): boolean =>
  isThreadTurn(req) &&
  carriesThreadText(
    ((req as Request).body as { query?: unknown } | undefined)?.query,
  );

/**
 * A Slack turn is answered in its thread. The bot sends what the thread says with the question, so outside a direct
 * message the turn is given that alone: no turn the chat keeps, and no memory. A turn that names no thread counts as
 * one outside a direct message. Mounted on the bot's stream routes, after validation and before the harness.
 */
export const threadTurn: RequestHandler = (req, _res, next) => {
  if (!inDirectMessage(req.body)) {
    threadTurns.add(req);
    const unnamedWords = repeatsThread(req);
    pinTurnHistory(req, () =>
      Promise.resolve({
        previousConversations: [],
        ...(unnamedWords && { unnamedWords: true as const }),
      }),
    );
  }
  next();
};
