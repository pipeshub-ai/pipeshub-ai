import {
  type AskUserQuestionEvent,
  type AskUserQuestionPayload,
  coerceAskUserQuestionEvent,
  formatAskUserQuestionMrkdwn,
  isAskUserQuestionToolName,
} from './ask-user-format';
import type { SlackAGUICallbacks } from './agui-stream';

type Obj = Record<string, unknown>;
const isObj = (value: unknown): value is Obj =>
  typeof value === 'object' && value !== null && !Array.isArray(value);

/**
 * Whether a card asks about records. Slack shows such a card from the conversation the turn ends with, where the
 * server names each record the reader can read now, never from the live frame (which holds neutral names only).
 */
export const holdsRecordOptions = (event: AskUserQuestionEvent): boolean =>
  (event.toolData?.questions ?? []).some((q) =>
    // Options are not checked by `coerceAskUserQuestionEvent`: any item may be malformed.
    (q.options as unknown[]).some((o) => isObj(o) && o.recordId !== undefined),
  );

/** The newest card in `conversation` that asks only questions of `live` (the reader's copy may drop some). */
const cardInConversation = (
  conversation: unknown,
  live: AskUserQuestionEvent,
): AskUserQuestionEvent | null => {
  const messages = isObj(conversation) ? conversation.messages : undefined;
  if (!Array.isArray(messages)) return null;
  const asked = new Set((live.toolData?.questions ?? []).map((q) => q.uuid));
  for (let i = messages.length - 1; i >= 0; i--) {
    const message: unknown = messages[i];
    const tools = isObj(message) ? message.tools : undefined;
    if (!Array.isArray(tools)) continue;
    for (const tool of tools as unknown[]) {
      if (
        !isObj(tool) ||
        typeof tool.toolName !== 'string' ||
        !isAskUserQuestionToolName(tool.toolName)
      )
        continue;
      const card = coerceAskUserQuestionEvent(tool.toolResult);
      const questions = card?.toolData?.questions ?? [];
      if (questions.length > 0 && questions.every((q) => asked.has(q.uuid)))
        return card;
    }
  }
  return null;
};

/**
 * The card Slack shows. A card of records is shown as the end-of-turn conversation holds it for this reader; when that
 * conversation came without it (the reader can read none of its records, or the check could not answer), nothing is
 * shown. Only when no conversation came (`null`: the deadline passed, the stream failed) is the live card shown, in its
 * neutral form. Any other card as it arrived.
 */
export const slackCard = (
  live: AskUserQuestionEvent,
  conversation: unknown,
): AskUserQuestionEvent | null => {
  if (!holdsRecordOptions(live)) return live;
  if (conversation === null || conversation === undefined) return live;
  return cardInConversation(conversation, live);
};

/**
 * Posted when the conversation the turn ended with says card choices were hidden because access to their documents
 * could not be checked (`recordAccessUnchecked`): the same fixed line the web chat shows, and nothing about which.
 */
export const CARD_ACCESS_UNCHECKED_TEXT =
  "Some choices are hidden because access can't be checked right now";

const accessUnchecked = (conversation: unknown): boolean =>
  isObj(conversation) && conversation.recordAccessUnchecked === true;

/**
 * The shown card as it is kept to read the reply by: the same options in the same order, each record option under its
 * neutral name from the live card, so no record's name is kept.
 */
export const withoutRecordNames = (
  shown: AskUserQuestionPayload,
  live: AskUserQuestionPayload,
): AskUserQuestionPayload => {
  // Options are not checked by `coerceAskUserQuestionEvent`: any item may be malformed.
  const neutral = new Map(
    live.questions.flatMap((q) =>
      q.options.filter(isObj).map((o) => [o.id, o.label] as const),
    ),
  );
  return {
    ...shown,
    questions: shown.questions.map((q) => ({
      ...q,
      options: q.options.map((o, index) =>
        !isObj(o) || o.recordId === undefined
          ? o
          : { ...o, label: neutral.get(o.id) ?? `Option ${String(index + 1)}` },
      ),
    })),
  };
};

/**
 * The question card of one bot turn. A card of records is held until the turn ends and then shown from the
 * conversation the turn ended with (`wrap` keeps it from the stream's `onComplete`); any other card is shown when it
 * arrives. `show` posts the text and keeps the card the reply is read by, which never holds a record's name.
 */
export interface CardTurn {
  /** The turn's stream callbacks, keeping the conversation the turn ends with. */
  wrap: (callbacks: SlackAGUICallbacks) => SlackAGUICallbacks;
  /**
   * A card frame: a card of records is held to the end of the turn, any other is shown now. A frame read from the
   * model's call (`fromToolCall`) has none of the ids the server's card saves, so it is shown, as questions only, at the
   * end of the turn only when the server's card never came. The first card of the turn is the one shown.
   */
  frame: (payload: unknown, fromToolCall?: boolean) => void;
  /**
   * The turn ended, or its stream failed: the held card, if this reader's conversation holds it. Says whether a held
   * card was shown, or withheld (the turn then ends as one with no card), or there was none.
   */
  end: () => 'none' | 'shown' | 'withheld';
}

export const createCardTurn = (
  show: (text: string, kept: AskUserQuestionPayload | undefined) => void,
  options: boolean,
): CardTurn => {
  let held: AskUserQuestionEvent | null = null;
  let fromCall: AskUserQuestionEvent | null = null;
  let carded = false;
  let conversation: unknown = null;
  const text = (card: AskUserQuestionEvent): string | null =>
    formatAskUserQuestionMrkdwn(card, { options });
  return {
    wrap: (callbacks: SlackAGUICallbacks): SlackAGUICallbacks => ({
      ...callbacks,
      onComplete: (completed) => {
        conversation = completed;
        callbacks.onComplete?.(completed);
      },
    }),
    frame: (payload: unknown, fromToolCall = false): void => {
      const live = coerceAskUserQuestionEvent(payload);
      if (live === null || carded) return;
      if (fromToolCall) {
        fromCall ??= live;
        return;
      }
      carded = true;
      fromCall = null;
      if (holdsRecordOptions(live)) {
        held = live;
        return;
      }
      const shown = text(live);
      if (shown !== null) show(shown, live.toolData);
    },
    end: () => {
      const live = held;
      const asked = fromCall;
      held = null;
      fromCall = null;
      const questions =
        asked === null ? null : formatAskUserQuestionMrkdwn(asked);
      if (questions !== null) {
        show(questions, undefined);
        return 'shown';
      }
      if (live?.toolData === undefined) return 'none';
      const card = slackCard(live, conversation);
      const shown = card?.toolData === undefined ? null : text(card);
      const unchecked = accessUnchecked(conversation);
      if (card?.toolData === undefined || shown === null) {
        // An outage is said, not read as a card with nothing to offer; a refusal says nothing.
        if (unchecked) show(CARD_ACCESS_UNCHECKED_TEXT, undefined);
        return 'withheld';
      }
      show(
        unchecked ? `${shown}\n\n_${CARD_ACCESS_UNCHECKED_TEXT}_` : shown,
        withoutRecordNames(card.toolData, live.toolData),
      );
      return 'shown';
    },
  };
};
