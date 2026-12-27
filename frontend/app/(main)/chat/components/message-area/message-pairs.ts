import { answerChoicesOf, type AnswerChoicesBlock } from '../../answer-choices';
import type {
  AppliedFilters,
  AskUserQuestionAnswer,
  AskUserQuestionPayload,
  AttachmentRef,
  MessagePart,
  ConfidenceLevel,
  ConversationMessage,
  ModelInfo,
  BudgetScope,
  ChatCollectionAttachment,
} from '../../types';
import type { CitationMaps } from './response-tabs/citations';
import { messageRunId } from '../../activity';
import type { SentCommand } from '../../commands';
import type { ChatStreamErrorInfo } from '../../stream-error';
import type { CutShortReason } from '@/lib/contracts/harness/generated/core/enums';
import type { AccessNotice } from '@/app/components/feedback/access-notice';
import type { UnavailableTool } from '../../unavailable-tools';
import { chatExtension } from '@/config';
import type { PairMessage, RowCustom } from '../../chat-extension';
import { resendScope } from '../../utils/restore-applied-filters';
import { hasAnyFilter } from '../../utils/tree-selection';

export interface MessagePair {
  key: string;
  /** Backend _id of the bot_response message (used for regenerate) */
  messageId?: string;
  question: string;
  answer: string;
  citationMaps: CitationMaps;
  confidence?: ConfidenceLevel;
  searchDegraded?: boolean;
  accessNotices?: AccessNotice[];
  isStreaming: boolean;
  modelInfo?: ModelInfo;
  feedbackInfo?: { value?: 'like' | 'dislike' };
  /** Collections attached to this message (from user message metadata) */
  collections?: Array<{ id: string; name: string }>;
  appliedFilters?: AppliedFilters;
  /** Where in `question` the server wrote the word for a source the reader can't open (drawn as a locked chip). */
  withheldSources?: number[];
  /** ISO timestamp of when the user sent this query */
  createdAt?: string;
  /** Attachments uploaded with this user query (PDF / JPEG / PNG). */
  attachments?: AttachmentRef[];
  /** The /command the question was sent as (SLASH1). */
  command?: SentCommand;
  /** Persisted ask_user_question payload from a historical tool_call (read-only display) */
  persistedAskUserQuestion?: AskUserQuestionPayload;
  persistedAskUserQuestionAnswers?: Record<string, AskUserQuestionAnswer>;
  /** The card was answered, but none of what was picked is readable here (it is withheld from this reader). */
  persistedAskUserQuestionAnswerWithheld?: boolean;
  /** Persisted agent-activity transcript (absent for older / legacy-protocol messages) */
  persistedParts?: MessagePart[];
  /** The durable run that wrote this answer, when it is known. */
  runId?: string;
  /** Copied from another conversation by a fork: its run views stay with the original. */
  copied?: boolean;
  /** Set when this response was cut short by a user-initiated Stop. */
  status?: 'stopped';
  /** The limit that cut the run's work short (BUDGETEND): the answer shows a notice. */
  truncatedBy?: CutShortReason;
  /** With `truncatedBy` `budget`: which budget beyond the run's own ran out (C9.06, WP-51). */
  budgetScope?: BudgetScope;
  /** ANSWER-CONTRACT-FU-2: the saved message's not-found fact (its final part may be a live one). */
  notFound?: unknown;
  /** The saved answer was removed because a record it used was deleted. */
  sourceRemoved?: boolean;
  /** R32REPO-FU-1: the saved message's "could not do" fact. */
  limits?: unknown;
  /** Choices the server saved under this answer, resolved for this reader (ids and a label). */
  answerChoices?: AnswerChoicesBlock;
  /** The server's error code and details when this reply is a failed run (live turns only). */
  streamError?: ChatStreamErrorInfo;
  /** The server withheld this answer (a record it used is no longer readable, or access was not confirmed). */
  answerHidden?: ConversationMessage['answerHidden'];
  /** Tools the person asking had not connected; the answer went on without them. */
  unavailableTools?: UnavailableTool[];
  /** The run failed: `answer` holds the error text, not an answer. */
  failed?: boolean;
  /** No assistant row follows this question — render the question alone, no answer area. */
  unanswered?: boolean;
  /**
   * The answer is running on the server and this page joined it part-way (it was reloaded mid-answer): its trail
   * shows no elapsed time, since this page did not see the run start.
   */
  resumed?: boolean;
}

type MessageContent = readonly { type: string; text?: string }[];

type AssistantCustom = {
  messageId?: string;
  citationMaps?: CitationMaps;
  confidence?: ConfidenceLevel;
  modelInfo?: ModelInfo;
  feedbackInfo?: { value?: 'like' | 'dislike' };
  persistedAskUserQuestion?: AskUserQuestionPayload;
  persistedAskUserQuestionAnswers?: Record<string, AskUserQuestionAnswer>;
  persistedAskUserQuestionAnswerWithheld?: boolean;
  persistedParts?: MessagePart[];
  /** Its question card was answered and the server is still running the reply (the page was reloaded meanwhile). */
  resumesOnServer?: boolean;
  status?: 'stopped';
  truncatedBy?: CutShortReason;
  budgetScope?: BudgetScope;
  notFound?: unknown;
  sourceRemoved?: boolean;
  limits?: unknown;
  answerChoices?: unknown;
  streamError?: ChatStreamErrorInfo;
  copied?: boolean;
  answerHidden?: ConversationMessage['answerHidden'];
  /** A search behind this answer was answered from a partial search. */
  searchDegraded?: boolean;
  accessNotices?: AccessNotice[];
  unavailableTools?: UnavailableTool[];
  failed?: boolean;
};

type UserCustom = {
  collections?: Array<{ id: string; name: string }>;
  appliedFilters?: AppliedFilters;
  withheldSources?: number[];
  createdAt?: string;
  attachments?: AttachmentRef[];
  command?: SentCommand;
};

export interface BuildMessagePairsOptions {
  isStreaming: boolean;
  streamingQuestion: string;
  pendingCollections: Array<{ id: string; name: string }>;
  regenerateMessageId: string | null;
  /**
   * The server is still running the newest question's answer, though this tab holds no stream for it (the page was
   * reloaded mid-answer). That question shows the live "thinking" state, not a bare question.
   */
  remoteRunInProgress?: boolean;
  /** Stable empty value, so unchanged rows keep their identity across renders. */
  emptyCitationMaps: CitationMaps;
}

/**
 * Extract text content from assistant-ui message content array
 */
export function extractTextContent(content: MessageContent): string {
  return content
    .filter((part) => part.type === 'text' && part.text)
    .map((part) => part.text)
    .join('');
}

const isStandalone = (msg: PairMessage | null | undefined): boolean =>
  msg != null && chatExtension.pairs.isStandalone(msg);

/** The nearest row before/after `index` that is not standalone: such a row between a question and its answer does not break the pair. */
function neighbour(messages: readonly PairMessage[], index: number, step: 1 | -1): PairMessage | null {
  for (let j = index + step; j >= 0 && j < messages.length; j += step) {
    if (!isStandalone(messages[j])) return messages[j];
  }
  return null;
}

/** Build message pairs (user question + assistant answer) in chronological order. */
export function buildMessagePairs(
  messages: readonly PairMessage[],
  options: BuildMessagePairsOptions
): MessagePair[] {
  const {
    isStreaming,
    streamingQuestion,
    pendingCollections,
    regenerateMessageId,
    remoteRunInProgress = false,
    emptyCitationMaps,
  } = options;
  const pairs: MessagePair[] = [];
  // Only the *last* assistant in the thread can be the live SSE target for a
  // new send. (Never use `!content` alone: agent threads can retain empty
  // `content` on older rows after a bad load or edge case, which would paint
  // the current stream + citations onto every such row.)
  let lastAssistantIndex = -1;
  for (let j = 0; j < messages.length; j += 1) {
    if (messages[j].role === 'assistant') {
      lastAssistantIndex = j;
    }
  }

  for (let i = 0; i < messages.length; i++) {
    const msg = messages[i];
    if (isStandalone(msg)) {
      const pair = chatExtension.pairs.standalonePair(msg, i, { emptyCitationMaps });
      if (pair) pairs.push(pair);
      continue;
    }
    if (msg.role === 'user' && neighbour(messages, i, 1)?.role !== 'assistant') {
      // A question with no assistant message after it. A row is otherwise
      // only emitted per assistant message, so this question would not be
      // drawn at all: Stop before the first token drops the empty assistant
      // placeholder (`buildStoppedMessages`), and a reload drops the empty
      // stopped reply the backend saved (`loadHistoricalMessages`). The
      // question is real conversation state -- it is stored, and later turns
      // are answered in its context -- so it stays, in the place it was
      // asked rather than at the end.
      const userCustom = msg.metadata?.custom as UserCustom | undefined;
      // The newest question, with its run still going on the server: show the live state at once, as a send does.
      const runsOnServer = remoteRunInProgress && !isStreaming && neighbour(messages, i, 1) === null;
      pairs.push(chatExtension.pairs.decorate({
        key: msg.id ?? `user-${i}`,
        question: extractTextContent(msg.content as MessageContent),
        answer: '',
        citationMaps: emptyCitationMaps,
        isStreaming: runsOnServer,
        collections: userCustom?.collections,
        appliedFilters: userCustom?.appliedFilters,
        withheldSources: userCustom?.withheldSources,
        createdAt: userCustom?.createdAt,
        attachments: userCustom?.attachments,
        command: userCustom?.command,
        unanswered: !runsOnServer,
        ...(runsOnServer ? { resumed: true } : {}),
      }, { user: userCustom as RowCustom | undefined, standaloneBefore: 0 }));
      continue;
    }
    if (msg.role === 'assistant') {
      const content = extractTextContent(msg.content as MessageContent);

      const metadata = msg.metadata?.custom as AssistantCustom | undefined;

      // Find preceding user message
      const prevMsg = neighbour(messages, i, -1);
      const question = prevMsg?.role === 'user'
        ? extractTextContent(prevMsg.content as MessageContent)
        : 'Question';

      let standaloneBefore = 0;
      for (let j = i - 1; j >= 0 && isStandalone(messages[j]); j -= 1) standaloneBefore += 1;
      if (prevMsg?.role !== 'user') standaloneBefore = 0;

      // Check if this message is being regenerated
      const isBeingRegenerated = Boolean(
        regenerateMessageId &&
        (metadata?.messageId === regenerateMessageId || msg.id === regenerateMessageId),
      );

      // New sends attach to the last assistant. Ask-user resume can target an
      // older card row when a later turn (e.g. "hiii") is now last — then the
      // last pair's question is not `streamingQuestion`.
      const isLastAssistant = i === lastAssistantIndex;
      const beforeLast = lastAssistantIndex > 0 ? neighbour(messages, lastAssistantIndex, -1) : null;
      const lastQuestion = beforeLast?.role === 'user'
        ? extractTextContent(beforeLast.content as MessageContent)
        : '';
      const isCurrentlyStreaming =
        isStreaming &&
        question === streamingQuestion &&
        (isLastAssistant || lastQuestion !== streamingQuestion);
      // An answered card whose reply the server still runs: shown running with the steps so far, as a send is.
      const resumesOnServer = remoteRunInProgress && !isStreaming && Boolean(metadata?.resumesOnServer);

      // appliedFilters from the preceding user message metadata
      const userMsgCustom = prevMsg?.metadata?.custom as UserCustom | undefined;

      pairs.push(chatExtension.pairs.decorate({
        key: msg.id ?? `asst-${i}`,
        messageId: metadata?.messageId,
        question,
        answer: isBeingRegenerated ? '' : content,
        citationMaps: (isCurrentlyStreaming || isBeingRegenerated)
          ? emptyCitationMaps
          : (metadata?.citationMaps || emptyCitationMaps),
        confidence: metadata?.confidence,
        searchDegraded: metadata?.searchDegraded === true,
        ...(metadata?.accessNotices?.length ? { accessNotices: metadata.accessNotices } : {}),
        isStreaming: isCurrentlyStreaming || isBeingRegenerated || resumesOnServer,
        ...(resumesOnServer ? { resumed: true } : {}),
        modelInfo: metadata?.modelInfo,
        feedbackInfo: metadata?.feedbackInfo,
        collections: isCurrentlyStreaming
          ? (pendingCollections.length > 0 ? pendingCollections : userMsgCustom?.collections)
          : userMsgCustom?.collections,
        appliedFilters: userMsgCustom?.appliedFilters,
        withheldSources: userMsgCustom?.withheldSources,
        createdAt: userMsgCustom?.createdAt,
        attachments: userMsgCustom?.attachments,
        command: userMsgCustom?.command,
        persistedAskUserQuestion: metadata?.persistedAskUserQuestion,
        persistedAskUserQuestionAnswers: metadata?.persistedAskUserQuestionAnswers,
        persistedAskUserQuestionAnswerWithheld: metadata?.persistedAskUserQuestionAnswerWithheld,
        persistedParts: metadata?.persistedParts,
        runId: messageRunId(msg.metadata?.custom) ?? undefined,
        ...(metadata?.copied === true ? { copied: true } : {}),
        status: metadata?.status,
        truncatedBy: metadata?.truncatedBy,
        budgetScope: metadata?.budgetScope,
        notFound: metadata?.notFound,
        sourceRemoved: metadata?.sourceRemoved,
        limits: metadata?.limits,
        ...(answerChoicesOf(metadata?.answerChoices) ? { answerChoices: answerChoicesOf(metadata?.answerChoices)! } : {}),
        streamError: metadata?.streamError,
        answerHidden: metadata?.answerHidden,
        unavailableTools: metadata?.unavailableTools,
        ...(metadata?.failed ? { failed: true } : {}),
      }, {
        user: userMsgCustom as RowCustom | undefined,
        assistant: metadata as RowCustom | undefined,
        standaloneBefore,
      }));
    }
  }

  return pairs;
}

/** Rows equal field by field to the previous build keep their old object, so memoised rows skip re-rendering. */
export function keepUnchangedPairs(
  previous: ReadonlyMap<string, MessagePair>,
  next: MessagePair[]
): MessagePair[] {
  return next.map((pair) => {
    const old = previous.get(pair.key);
    if (!old) return pair;
    const keys = Object.keys(pair) as (keyof MessagePair)[];
    const same =
      keys.length === Object.keys(old).length && keys.every((k) => Object.is(pair[k], old[k]));
    return same ? old : pair;
  });
}

export type RetryTurn = Pick<MessagePair, 'question' | 'attachments' | 'collections' | 'appliedFilters'> & {
  /** The turn's own scope and nothing else: a turn asked with none is not given what the composer has selected. */
  exactScope?: boolean;
  /** The failed reply the question is asked again from: its turn leaves the chat once the question goes. */
  failedReply?: string;
};

/**
 * The rows without the failed turn whose reply is `key`, when only this tab holds it (its question has no stored id):
 * Try again asks that question anew, so it shows once. Null when there is nothing to drop.
 */
export function withoutFailedTurn<M extends PairMessage>(messages: readonly M[], key: string): M[] | null {
  const at = messages.findIndex((m) => m.id === key);
  const reply = messages[at];
  if (reply?.role !== 'assistant' || (reply.metadata?.custom as AssistantCustom | undefined)?.failed !== true) return null;
  let asked = at - 1;
  while (asked >= 0 && isStandalone(messages[asked])) asked -= 1;
  if (messages[asked]?.role !== 'user' || messages[asked].id !== undefined) return null;
  return messages.filter((_, i) => i !== asked && i !== at);
}

/**
 * The user message that asks a failed turn again, with its attachments and knowledge scope: the scope it was sent with
 * (`resendFilters`, folders, records and groups included), not what the composer has selected since.
 */
/**
 * A project question stored with no place was asked with every project source turned off (`noSources`, runtime.ts),
 * unless it says that nobody narrowed them (an API caller's, limited by dates or people alone). A source shown without
 * its id is not sent again, so a question that lists only those counts as one with no place too.
 */
export function allProjectSourcesOff(
  slot: { projectId?: string | null; threadAgentId?: string | null } | null | undefined,
  appliedFilters: MessagePair['appliedFilters'],
): boolean {
  return Boolean(
    slot?.projectId &&
      !slot.threadAgentId &&
      appliedFilters &&
      appliedFilters.narrowed !== false &&
      !hasAnyFilter(resendScope(appliedFilters, false))
  );
}

export function retryTurnMessage(turn: RetryTurn) {
  // Reloaded turns carry only `appliedFilters`; the send path reads `collections`.
  const collections: ChatCollectionAttachment[] = turn.collections?.length
    ? turn.collections
    : [
        ...(turn.appliedFilters?.apps ?? []).map(({ id, name }) => ({ id, name, kind: 'collectionRoot' as const })),
        ...(turn.appliedFilters?.kb ?? []).map(({ id, name }) => ({ id, name, kind: 'recordGroup' as const })),
      ];
  return {
    role: 'user' as const,
    content: [{ type: 'text' as const, text: turn.question }],
    metadata: {
      custom: {
        collections: collections.length > 0 ? collections : undefined,
        attachments: turn.attachments?.length ? turn.attachments : undefined,
        failedReply: turn.failedReply,
        resendFilters: turn.exactScope
          ? turn.appliedFilters ?? { apps: [], kb: [] }
          : hasAnyFilter(turn.appliedFilters)
            ? turn.appliedFilters
            : undefined,
      },
    },
    startRun: true,
  };
}
