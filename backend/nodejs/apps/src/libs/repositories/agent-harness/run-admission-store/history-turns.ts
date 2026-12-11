import type { ConversationHistory } from '../../../../modules/agent-harness/domain/session-import';
import {
  projectHistoryTurns,
  withoutSandboxCommands,
} from '../../../../modules/agent-harness/domain/session-audience';
import { answersOnlyTurns } from '../../../../modules/enterprise_search/utils/earlier-turns';
import type { UserTurn } from '../../../../modules/agent-harness/ports/conversation-writer';
import { checkedHistoryCardAnswers } from '../../../utils/card-options-access';

type CardAnswer = NonNullable<UserTurn['answers']>[number];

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
  const turns = withoutSandboxCommands(
    history.messages.flatMap((m) => m.turns),
  );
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
 * check, so a turn whose ids no longer check loses them too.
 */
export const withCheckedCardAnswers = <
  I extends { cardAnswers?: CardAnswer[] },
>(
  input: I,
  turn: UserTurn,
  cardTurns: ReadonlyArray<Record<string, unknown>>,
  answersACard: boolean,
): { input: I; turn: UserTurn } => {
  if (input.cardAnswers === undefined) return { input, turn };
  const kept = answersACard
    ? checkedHistoryCardAnswers(cardTurns, input.cardAnswers)
    : undefined;
  const { cardAnswers: _sent, ...restInput } = input;
  const { answers: _stored, ...restTurn } = turn;
  return kept === undefined
    ? { input: restInput as I, turn: restTurn }
    : {
        input: { ...input, cardAnswers: kept },
        turn: { ...restTurn, answers: kept },
      };
};
