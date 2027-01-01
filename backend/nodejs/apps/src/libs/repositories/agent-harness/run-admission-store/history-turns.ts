import type { ConversationHistory } from '../../../../modules/agent-harness/domain/session-import';
import {
  projectHistoryTurns,
  withoutSandboxCommands,
} from '../../../../modules/agent-harness/domain/session-audience';
import { answersOnlyTurns } from '../../../../modules/enterprise_search/utils/earlier-turns';
import type { UserTurn } from '../../../../modules/agent-harness/ports/conversation-writer';
import {
  checkedHistoryCardAnswers,
  historyOpenCardReply,
} from '../../../utils/card-options-access';

type CardAnswer = NonNullable<UserTurn['answers']>[number];

/** The conversation's turns as stored, before any are stubbed for a sender: what another reader of it sees. */
export const storedHistoryTurns = (
  history: ConversationHistory,
): Array<Record<string, unknown>> =>
  withoutSandboxCommands(history.messages.flatMap((m) => m.turns));

/**
 * The history turns a run reads, from the conversation as the history source read it: no sandbox command, every turn
 * another person sent stubbed when the session has an audience (`senderRef` sends, `ownerRef` owns), and in a chat
 * others read the earlier answers' text only (the worker gives the journal's turns the same way).
 */
export const runHistoryTurns = (
  history: ConversationHistory,
  audience: { senderRef: string; ownerRef: string } | null,
  readByOthers: boolean,
): Array<Record<string, unknown>> => {
  const turns = storedHistoryTurns(history);
  const own =
    audience === null
      ? turns
      : projectHistoryTurns(turns, audience.senderRef, audience.ownerRef);
  return readByOthers ? answersOnlyTurns(own) : own;
};

/**
 * A card reply's option ids as far as they check against the cards `cardTurns` showed: the run's input gets those,
 * the user's turn keeps those, and ids that do not check reach neither. `answersACard` false (`idsMayAnswerACard`):
 * the message is a request of its own, and no id is kept. A regenerate restores the turn's stored ids before this
 * check, so a turn whose ids no longer check loses them too. `withheld`: ids sent while no live worker reads them;
 * the turn keeps those that check, and the input gets none.
 */
export const withCheckedCardAnswers = <
  I extends { cardAnswers?: CardAnswer[] },
>(
  input: I,
  turn: UserTurn,
  cardTurns: ReadonlyArray<Record<string, unknown>>,
  answersACard: boolean,
  withheld?: CardAnswer[],
): { input: I; turn: UserTurn } => {
  const sent = input.cardAnswers ?? withheld;
  if (sent === undefined) return { input, turn };
  const kept = answersACard
    ? checkedHistoryCardAnswers(cardTurns, sent)
    : undefined;
  const { cardAnswers: _sent, ...restInput } = input;
  const { answers: _stored, ...restTurn } = turn;
  return kept === undefined
    ? { input: restInput as I, turn: restTurn }
    : {
        input:
          input.cardAnswers === undefined
            ? input
            : { ...input, cardAnswers: kept },
        turn: { ...restTurn, answers: kept },
      };
};

/**
 * Whether `query`, typed after the history's last card, answers it, as of the run's admission (`nowMs`). A question
 * asked again (`askedAgain`, the regenerated turn as stored) keeps the decision it was stored with, never one made
 * against the later clock: a reply typed while its card was open stays the card's reply after the card expires. One
 * stored before that was decided is the card's reply, as every reader of the history counts it (`isCardReply`).
 * Text typed after a card another person's turn showed (`stored`, the turns before the sender's were stubbed) is a
 * request of its own (false): the sender never saw that card, and a reader who does would otherwise read the message
 * as its reply. Undefined when there is nothing to decide (`historyOpenCardReply`).
 */
export const admittedOpenCardReply = (
  turns: ReadonlyArray<Record<string, unknown>>,
  query: string,
  nowMs: number,
  askedAgain: Pick<UserTurn, 'openCardReply'> | undefined,
  stored: ReadonlyArray<Record<string, unknown>> = turns,
): boolean | undefined => {
  const fresh = historyOpenCardReply(turns, query, nowMs);
  if (fresh === undefined)
    return historyOpenCardReply(stored, query, nowMs) === undefined
      ? undefined
      : false;
  if (askedAgain === undefined) return fresh;
  return askedAgain.openCardReply ?? true;
};

/** `input` carrying `open` as its `openCardReply`, or none when `open` is undefined: never a value the client sent. */
export const withOpenCardReply = <I extends { openCardReply?: boolean }>(
  input: I,
  open: boolean | undefined,
): I => {
  const { openCardReply: _sent, ...rest } = input;
  return (open === undefined ? rest : { ...rest, openCardReply: open }) as I;
};
