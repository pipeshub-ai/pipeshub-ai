'use client';

/**
 * Chat extension points. `@/config` exports the active `chatExtension` (plain functions) and
 * `chatSlots` (hooks and components); the defaults below are today's chat.
 */

import React, { forwardRef } from 'react';
import dynamic from 'next/dynamic';
import { Flex, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import type { ComponentType, ForwardRefExoticComponent, ReactNode, RefAttributes, RefObject } from 'react';
import type { ThreadMessageLike } from '@assistant-ui/react';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import type { ShareAdapter, SharedMember } from '@/app/components/share/types';
import { StreamError } from '@/lib/api/stream-errors';
import { useChatStore } from './store';
import { selectAgentHarnessEnabled, useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import { useAuthStore } from '@/config';
import { useUserStore } from '@/lib/store/user-store';
import { createChatShareAdapter } from './share-adapter';
import type {
  AppliedFilterNode,
  AttachmentRef,
  ChatKnowledgeFilters,
  ChatSlot,
  Conversation,
  ConversationMessage,
  ConversationsListResponse,
  MessagePart,
  PendingAskUserQuestion,
  QueuedSend,
  ResponseTab,
  SSEChunkCitation,
  SSEConnectedEvent,
  StreamChatRequest,
  UploadedFile,
} from './types';
import type { MessagePair } from './components/message-area/message-pairs';
import type { RoomToolbar } from './components/message-area/message-actions';
import type { CitationMaps } from './components/message-area/response-tabs/citations/types';
import type { ComposerInputHandle, ComposerInputProps } from './components/composer/composer-input.types';
import { ComposerField as TextareaComposerField } from './components/composer/composer-field';
import type { MentionNode } from './utils/node-mentions';
import type { MentionGroupView, MentionMenuItem } from './utils/mention-groups';
import type { QueuedMessage } from './utils/queued-send';
import { useQueuedSends } from './hooks/use-send-when-free';
import { useAnswerSlotId } from './components/message-area/answer-slot-scope';

/** Extra fields stored in a thread row's `metadata.custom`. */
export type RowCustom = Record<string, unknown>;

/** A thread row as `buildMessagePairs` reads it. */
export interface PairMessage {
  readonly id?: string;
  readonly role: string;
  readonly content: unknown;
  readonly metadata?: { custom?: unknown };
}

/** What a list or detail response says about one conversation, beyond the shared fields. */
export interface ConversationSummaryInput {
  access?: { isOwner: boolean; accessLevel?: string };
}

export interface HistoryLoadOptions {
  /** Revision of the conversation the rows were read at. */
  rev?: number;
  /** The server was still running the conversation's latest turn when the rows were read (a reload mid-answer). */
  runInProgress?: boolean;
}

/** State for one send, created by `stream.begin`. Absent members keep today's behaviour. */
export interface ChatStreamSession {
  /** Merged into the optimistic user row's `metadata.custom`. */
  userRowCustom?: RowCustom;
  /** Merged into the placeholder assistant row's `metadata.custom`. */
  assistantRowCustom?: RowCustom;
  /** Slot fields set when the send starts. */
  startFields?: Partial<ChatSlot>;
  /** The run id the server sends (header or first frame) replaces the client's. */
  adoptServerRunId?: boolean;
  /**
   * The stored row is what this send stored (its question, or its answer to a card). Unset: the text it sent, on a row
   * the chat did not have before.
   */
  isOwnRow?(row: ConversationMessage): boolean;
  /** Messages to show once the run completed; `null` keeps the server's list. */
  completeMessages?(
    slotBefore: ChatSlot | undefined,
    finalMessages: ThreadMessageLike[],
    ctx: { pendingAssistantId: string },
  ): ThreadMessageLike[] | null;
  /** The server refused the send; `true` when this session put the slot back in shape itself. */
  onRejected?(
    slotId: string,
    error: unknown,
    ctx: { baseMessages: ThreadMessageLike[]; query: string; request: StreamChatRequest },
  ): boolean;
  /** An answer to a question card failed. */
  onResumeFailed?(slotId: string, error: unknown): void;
  /** The run completed in `convId`. */
  onCompleted?(convId: string): void;
}

/** What a running answer shows: its text so far, its steps, and what its numbered citations point at. */
export interface LiveRunDraw {
  text: string;
  parts: MessagePart[];
  citations?: SSEChunkCitation[];
}

export interface ChatSendContext {
  slotId: string;
  slot: ChatSlot;
  query: string;
  attachments?: AttachmentRef[];
  message: ThreadMessageLike;
}

/** The questions queue (`utils/queued-send.ts`): what waits, what goes with it, and when it may go. */
export interface ChatQueueExtension {
  /**
   * A send to this slot waits in its queue instead of going out now; `queued`: questions already wait there. The
   * default queues behind them, and while this tab's answer streams.
   */
  shouldQueue(slot: ChatSlot, queued: boolean): boolean;
  /** The first queued question may not go yet, although nothing runs in the slot. */
  isHeld(slot: ChatSlot): boolean;
  /** A new slot for the chat takes back what this tab had queued in it before a reload. */
  restoresKept(slot: ChatSlot): boolean;
  /** Fields a queued question keeps from its send, besides its text and files. */
  itemFields(message: QueuedMessage): Partial<QueuedSend>;
  /** Request fields of a queued question as it goes out. */
  requestFields(item: QueuedSend): Partial<StreamChatRequest>;
  /** The slot whose queue is listed and capped with this slot's; `null` when there is none. */
  pairedSlotId(slots: Readonly<Record<string, ChatSlot>>, slotId: string): string | null;
  /**
   * The reason a queued question the server refused waits with, first in its queue, until it is retried, edited or
   * removed; `null` shows the error in the thread, as for any send.
   */
  refusedReason(error: unknown): string | null;
  /** A question taken off the queue to be edited is on its way to the box, with its files: what else it carries goes back too. */
  toBox(slot: ChatSlot, item: QueuedSend): void;
}

export interface ChatExtension {
  /** Title as shown in lists and headers. */
  formatConversationTitle(title: string | undefined): string | undefined;
  /** Fields a list or detail row adds to the mapped conversation. */
  conversationFields(
    /** A list row (API or project list). */
    row: object,
    opts?: { archived?: boolean; /** The row's `access` decides `isOwner`. */ ownerFromAccess?: boolean },
  ): Partial<Conversation>;
  /** Fields the agent stream body forwards from the request. */
  agentStreamBodyFields(request: StreamChatRequest): Record<string, unknown>;
  /** Base path of a conversation's routes; its detail, stream, regenerate and cancel calls build on it. */
  conversationPath(conversationId: string, agentId?: string | null): string;
  /** A chat left this person's lists (archived, left, deleted, removed, moved into a project): forget what is kept of it beside them. */
  conversationRemoved(conversationId: string): void;
  slot: {
    /** Fields of a fresh slot. */
    defaults(isNew: boolean): Partial<ChatSlot>;
    /**
     * Fields of a chat the user just created, as its first run ends; `slot` is the slot just before, which may already
     * hold what the page learned while the run went on (the chat was shared from the header meanwhile).
     */
    ownerFields(slot?: ChatSlot): Partial<ChatSlot>;
    /** The slot stays on screen while active but is never handed out again for its conversation. */
    isRetired(slot: ChatSlot): boolean;
    /** Shown beside the active slot: never evicted, and streamed at the active slot's rate. */
    isOnScreen(slot: ChatSlot, activeSlotId: string | null): boolean;
    /** The slot of the chat this one is shown inside, if any: its finished answers open, and mark, that chat. */
    hostOf(slot: ChatSlot): string | undefined;
    /** A run of this chat goes on that the slot does not stream: one the page follows another way. */
    runGoing(slot: ChatSlot): boolean;
    /** The question card is put to the person at this screen. */
    asksViewer(card: PendingAskUserQuestion): boolean;
  };
  send: {
    /** `true` when the send was taken over (held for later); nothing is streamed now. */
    hold(ctx: ChatSendContext): boolean;
    /** Selected sources that go with the message being sent from this slot alone: a reopened chat does not go on with them. */
    pickedForMessage(slotId: string): ReadonlySet<string>;
    /** Request fields for a composer send. */
    requestFields(slot: ChatSlot, message: ThreadMessageLike, ctx: { isAgent: boolean }): Partial<StreamChatRequest>;
    /** Request fields for a new message appended to the thread. */
    newMessageFields(request: StreamChatRequest, message: ThreadMessageLike): Partial<StreamChatRequest>;
    /** `metadata.custom` of a message another page's composer handed to the chat page (`PendingChatContext.extra`). */
    handoffCustom(extra: ComposerSendExtra | undefined): RowCustom;
  };
  history: {
    /** Options for the detail fetch. */
    loadOptions(): { quietWhenGone?: boolean };
    /** Slot fields from a loaded detail response; `slot` as it was before it. */
    detailFields(conversation: ConversationSummaryInput, slot?: ChatSlot): Partial<ChatSlot>;
    /** Slot fields after a failed load; `null` when the failure is an ordinary error. */
    loadFailureFields(error: unknown): Partial<ChatSlot> | null;
    /** Rows before they are mapped. */
    prepare(messages: ConversationMessage[]): ConversationMessage[];
    /** Extra `metadata.custom` fields of a mapped row. */
    rowCustom(msg: ConversationMessage, opts: HistoryLoadOptions): RowCustom;
    /**
     * The `rowCustom` fields a card's row takes when the reply to its answer is folded onto it (`answer`, of that
     * reply); `card` is the row's own. The row keeps the card's place in the thread.
     */
    foldedRowCustom(answer: RowCustom, card: RowCustom): RowCustom;
    /** A tool row that adds fields to its turn's answer; `null` when it is not one. */
    turnCustomFromToolRow(msg: ConversationMessage): RowCustom | null;
    /** A row type the base mapping does not know: the row to show, `null` to drop it, `undefined` when not handled. */
    mapRow(msg: ConversationMessage, opts: HistoryLoadOptions): ThreadMessageLike | null | undefined;
    /** Extra fields of an unanswered question card. */
    askCardFields(
      msg: ConversationMessage,
      ctx: { messages: ConversationMessage[]; index: number; cardRowId?: string },
    ): Partial<PendingAskUserQuestion>;
    /** The viewer can answer this question card; one they can answer stays open when a newer one they can't follows. */
    cardIsAnswerable(card: Partial<PendingAskUserQuestion>): boolean;
    /** A card answer row (`User selections:`) answers this card; it closes only the card it answers. */
    answersCard(answer: ConversationMessage, card: Partial<PendingAskUserQuestion>): boolean;
    /** An approval card's answer (`Tool approval:`) carries on the reply in this row, given by its `rowCustom` fields. */
    approvalCarriesOn(answer: ConversationMessage, row: RowCustom): boolean;
    /** A new question closes this open card: its person asked something else instead of answering it. */
    questionClosesCard(question: ConversationMessage, card: Partial<PendingAskUserQuestion>): boolean;
    /** A question typed while this card is still open answered it, so it shows as replied in the chat. */
    typedReplyClosesCard(question: ConversationMessage, card: Partial<PendingAskUserQuestion>): boolean;
    /**
     * The composer may take its filters back from this question: a stored row, or a thread row's `metadata.custom`.
     * The latest question with filters that it allows wins. `isOwner`: the viewer owns the conversation.
     */
    restoresFiltersOf(question: ConversationMessage | RowCustom, conversation: { isOwner: boolean }): boolean;
  };
  stream: {
    /** Per-send state; `null` sends as today. */
    begin(slotId: string, slot: ChatSlot, request: StreamChatRequest): ChatStreamSession | null;
    /** Slot fields reset when any run starts. */
    startFields(): Partial<ChatSlot>;
    /** An AG-UI `CUSTOM` event the shared handler does not know. */
    onCustomEvent(slotId: string, name: string, value: unknown): void;
    /** The first frame says no answer follows. */
    skipsAnswer(data: SSEConnectedEvent | undefined): boolean;
    /** Adjusts the completed thread rows in place. */
    finalizeMessages(messages: ThreadMessageLike[], request: StreamChatRequest, convKey: string): void;
    /** Any run completed. */
    onCompleted(request: StreamChatRequest): void;
    /**
     * The viewer's own answer finished (not stopped), in view or not: `inView` says whether its chat is on screen in
     * the chat page. Unset: only the shared "Answer ready" toast, for one out of view.
     */
    onAnswerReady?(answer: { conversationId: string; answerId?: string | null; href: string; inView: boolean; title?: string }): void;
    /**
     * This tab lost the stream of a run the server goes on with: `draw` gets what the row shows each time more of the
     * run comes another way, until the returned function is called. `shown` is what the row shows now, `runId` the id
     * the server has the run under, as far as it is known. Unset: nothing more of it comes until it ends.
     */
    followLive?(runId: () => string | null, shown: () => LiveRunDraw, draw: (next: LiveRunDraw) => void): () => void;
    /** Toast text for a failed answer to a question card; `null` for the default text. */
    resumeFailedMessage(error: unknown): string | null;
    /** Whether a refused card answer closes the card instead of leaving it to send again. */
    resumeClosesCard(error: unknown): boolean;
    /**
     * A guard for a refusal code whose server text stays on a failed row even when it does not read as a sentence.
     * The shared refusal path (`streamHttpError`) marks only readable text as the server's, so this decides nothing
     * there; it matters for a `StreamError` built elsewhere (an extension) with technical `serverText`.
     */
    knowsErrorCode(code: string | undefined): boolean;
    /**
     * The words for a refusal the extension knows better than the shared text, on a failed row and in the toast of a
     * refused regenerate or edit. Unset or `null`: the shared words.
     */
    refusalText?(error: unknown): string | null;
  };
  queue: ChatQueueExtension;
  pairs: {
    /** A row that is not part of a question/answer pair and does not break one. */
    isStandalone(msg: PairMessage): boolean;
    /** The pair drawn for a standalone row. */
    standalonePair(msg: PairMessage, index: number, ctx: { emptyCitationMaps: CitationMaps }): MessagePair | null;
    /** Adds fields to a built pair. */
    decorate(
      pair: MessagePair,
      ctx: { user?: RowCustom; assistant?: RowCustom; standaloneBefore: number },
    ): MessagePair;
    /**
     * More of what a question was scoped to, drawn with its applied filters: as chips under the question
     * (`question`), or as rows of the answer panel's Context tab (`context`). Null when there is none.
     */
    filterExtras(pair: MessagePair, place: 'question' | 'context'): ReactNode;
  };
  question: {
    truncate(text: string, limit: number): string;
    /** Text that goes to the clipboard. */
    toPlainText(text: string): string;
  };
  answer: {
    /**
     * The stored answer as the markdown renderer gets it. Text the extension draws itself is wrapped in
     * `ANSWER_INLINE_MARK` pairs, which reach `AnswerInlineText` in place of plain text.
     */
    toMarkdown(text: string): string;
    /** The stored answer as it goes to the clipboard, before markdown is stripped. */
    toPlainText(text: string): string;
    /** Who asked a question row (`metadata.custom`) when it was not the viewer; `null` labels it as the viewer's. */
    questionAuthorName(custom: RowCustom): string | null;
  };
}

/** Delimits an answer's inline text the extension draws (`answer.toMarkdown`); a private-use character, never typed. */
export const ANSWER_INLINE_MARK = '';

const NO_FIELDS = Object.freeze({}) as Record<string, never>;

const NO_IDS: ReadonlySet<string> = new Set();

export const defaultChatExtension: ChatExtension = {
  formatConversationTitle: (title) => title,
  conversationFields: () => NO_FIELDS,
  agentStreamBodyFields: () => NO_FIELDS,
  conversationPath: (conversationId, agentId) =>
    agentId ? `/api/v1/agents/${agentId}/conversations/${conversationId}` : `/api/v1/conversations/${conversationId}`,
  conversationRemoved: () => undefined,
  slot: {
    defaults: () => NO_FIELDS,
    ownerFields: () => NO_FIELDS,
    isRetired: () => false,
    isOnScreen: () => false,
    hostOf: () => undefined,
    runGoing: () => false,
    asksViewer: () => true,
  },
  send: {
    hold: () => false,
    pickedForMessage: () => NO_IDS,
    requestFields: () => NO_FIELDS,
    newMessageFields: () => NO_FIELDS,
    handoffCustom: () => NO_FIELDS,
  },
  history: {
    loadOptions: () => NO_FIELDS,
    detailFields: () => NO_FIELDS,
    loadFailureFields: () => null,
    prepare: (messages) => messages,
    rowCustom: () => NO_FIELDS,
    foldedRowCustom: (answer) => answer,
    turnCustomFromToolRow: () => null,
    mapRow: () => undefined,
    askCardFields: () => NO_FIELDS,
    cardIsAnswerable: () => true,
    answersCard: () => true,
    approvalCarriesOn: () => true,
    questionClosesCard: () => false,
    typedReplyClosesCard: () => true,
    // The composer takes back only the viewer's own last question: one that names another author is not theirs, and
    // one that names none is its owner's.
    restoresFiltersOf: (question, { isOwner }) => {
      const author = (question as { author?: { userId?: string } | null }).author;
      if (author === undefined) return isOwner;
      return author !== null && author.userId === useUserStore.getState().profile?.userId;
    },
  },
  stream: {
    begin: () => null,
    startFields: () => NO_FIELDS,
    onCustomEvent: () => {},
    skipsAnswer: () => false,
    finalizeMessages: () => {},
    onCompleted: () => {},
    resumeFailedMessage: () => null,
    resumeClosesCard: () => false,
    knowsErrorCode: () => false,
  },
  // A chat shared with you is read-only (no box, `useOwnerAccess`): nothing is queued there, nor taken back.
  queue: {
    shouldQueue: (slot, queued) => (queued || (slot.isStreaming && !slot.stopping)) && slot.isOwner !== false,
    isHeld: () => false,
    restoresKept: (slot) => slot.isOwner !== false,
    itemFields: () => NO_FIELDS,
    requestFields: () => NO_FIELDS,
    pairedSlotId: () => null,
    // Refused before the answer began (the request came back with an HTTP error): nothing was answered, so it waits.
    refusedReason: (error) => (error instanceof StreamError && error.status !== undefined ? error.message : null),
    toBox: () => {},
  },
  pairs: {
    isStandalone: () => false,
    standalonePair: () => null,
    decorate: (pair) => pair,
    filterExtras: () => null,
  },
  question: {
    truncate: (text, limit) => text.slice(0, limit),
    toPlainText: (text) => text,
  },
  answer: {
    toMarkdown: (text) => text,
    toPlainText: (text) => text,
    questionAuthorName: () => null,
  },
};

// ── Slots: hooks and components ─────────────────────────────────────

export interface ChatAccess {
  /** `null` until the conversation's detail arrives. */
  isOwner: boolean | null;
  canShare: boolean;
  showComposer: boolean;
  /**
   * In the composer's place, once the chat is known not to be the viewer's: it was shared with them, they can only
   * read it, and New chat. Off where an extension draws its own note there.
   */
  readOnlyNote: boolean;
  /** Agent threads offer Share too. */
  shareAgentChats: boolean;
  /**
   * `MessageList` draws the chat without `renderDefault`: the list keeps the room the top bar takes, and it docks the
   * composer it is given at its own foot.
   */
  ownMessageList?: boolean;
}

export interface ChatHeaderOptions {
  slotId: string | null;
  conversationId: string | null;
  /** Agent of the open thread (history and share routes). */
  threadAgentId: string | null;
  /** `?agentId=` of the page. */
  pageAgentId: string | null;
  showConversationShare: boolean;
  openShare(): void;
}

export interface ChatHeaderExtension {
  /** The header group around the Share control (`null` when Share is not offered); the page positions it. */
  render(shareGroup: ReactNode): ReactNode;
  /** Total people in the chat, shown next to Share. */
  peopleCount?: number;
  /** Search text the share sidebar opens with. */
  shareInitialSearch?: string;
  onShareOpenChange?(open: boolean): void;
  /** Members after a successful share. */
  onShareMembers?(members: SharedMember[]): void;
  /** Other sidebars and dialogs of the page. */
  sidebars?: ReactNode;
}

/** What a composer send carries besides its text and attachments. */
export interface ComposerSendExtra {
  [key: string]: unknown;
}

export interface ComposerSendOptions {
  isAgentChat: boolean;
  agentId: string | null;
}

export interface ComposerSendExtension {
  placeholder?: string;
  /** Sending stays open while the chat's answer streams (no Stop in its place); `intercept` must then take those sends. */
  sendDuringRun?: boolean;
  /**
   * A send made while the chat's answer streams, or behind questions already queued, joins the chat's queue. Defaults
   * to true; `false` keeps the box closed while the answer streams (Stop in place of Send).
   */
  queueSends?: boolean;
  /** Rendered above the composer. */
  accessories: ReactNode;
  /**
   * `false`, or a promise of `true` when the send was handled here and must not reach the thread. `'keep'` handles it
   * too but leaves the message in the composer, for a send the extension did not make (a cancelled confirm).
   */
  intercept(
    message: string,
    attachments: AttachmentRef[] | undefined,
    extra: ComposerSendExtra | undefined,
    /** Knowledge nodes the message names with `@`. */
    mentions?: MentionNode[],
  ): false | Promise<boolean | 'keep'>;
  beforeAppend(extra: ComposerSendExtra | undefined): void;
  /** Extra `metadata.custom` fields of the appended user row. */
  messageCustom(extra: ComposerSendExtra | undefined): RowCustom;
  afterAppend(): void;
}

/** What the project workspace's own composer gets besides the box; it starts a new chat in the project. */
export interface ProjectComposerExtension {
  /** Rendered above the project workspace's composer. */
  accessories: ReactNode;
  /**
   * Fields the question carries to the chat page with its text (`PendingChatContext.extra`), next to what the composer's
   * send carried; `send.handoffCustom` reads them back there. `undefined` adds none.
   */
  sendExtra(): ComposerSendExtra | undefined;
}

export interface ComposerInputOptions {
  composerRef: RefObject<ComposerInputHandle | null>;
  message: string;
  setMessage(text: string): void;
  slotId: string | null;
  /** Files in the composer that a send would carry: uploaded or still uploading, not failed. */
  attachmentCount?: number;
  /** The composer's file chips, and a way to replace them. */
  files?: { list: UploadedFile[]; set(files: UploadedFile[]): void };
}

export interface ComposerInputExtension {
  /** Use the rich editor. */
  rich: boolean;
  /** The text to send, or `null` to hold the send (`resubmit` sends again later). */
  resolveSend(message: string, resubmit: () => void): { text: string; extra?: ComposerSendExtra } | null;
  /** Rendered under the composer field. */
  overlay: ReactNode;
  /**
   * What the empty field teaches after its placeholder, one hint at a time (`useRotatingHint`): `list` follows the
   * plain chat's own hints, or replaces them with `only`. Unset: the plain chat's hints alone.
   */
  hints?: { list: readonly string[]; only?: boolean };
  /** This chat's turns always run on the classic chat, so the composer offers no "New agent harness" switch. */
  classicOnly?: boolean;
}

export interface ComposerFieldProps extends ComposerInputProps {
  rich: boolean;
  /** Dimmed text, used while the composer sits underneath an open overlay panel. */
  muted?: boolean;
  /** The container owns this paste (attachment and pasted-text chips). */
  shouldDeferPaste?(data: DataTransfer | null): boolean;
}

/** Where a composer sits, for its `@` menu. */
export type MentionSurface = 'chat' | 'widget' | 'projectPage';

export interface MentionGroupsContext {
  /** What was typed after `@`. */
  query: string;
  /** The menu is open: the groups may fetch what they list. */
  enabled: boolean;
  /** The field holds chips of other kinds than sources (the rich editor); a plain field takes sources only. */
  richItems: boolean;
  surface: MentionSurface;
}

/** Groups the `@` menu shows besides Sources, in order, already matched to the query. */
export interface MentionGroupsResult {
  groups: MentionGroupView[];
  /** The menu's one footer line; `undefined` leaves the menu its own (the keys, the first time). */
  footer?: ReactNode | null;
  /** Sources come before these groups. */
  sourcesFirst?: boolean;
}

/** What a composer tells the host's trigger menu about the field it sits in. */
export interface ComposerTriggerContext {
  /** The field's text and the caret's place in it. */
  value: string;
  caret: number;
  /** False while another menu is open or the field is read-only: the host fetches nothing and returns `null`. */
  enabled: boolean;
  /** What the chat is scoped to, for the host to tell what the menu may offer beside it. */
  selection?: ChatKnowledgeFilters;
  surface: MentionSurface;
}

/** A menu the host opens at the caret from text it recognises, besides `@`. */
export interface ComposerTriggerMenu {
  /** Where the text it runs on starts, that text as typed (trigger character and query), and the query alone. */
  start: number;
  typed: string;
  query: string;
  /** Rows, already matched to the query. The menu is not shown while they hold no row. */
  groups: MentionGroupView[];
  /** The menu's one footer line; `undefined` shows none. */
  footer?: ReactNode | null;
  /** The list's accessible name. */
  label?: string;
  /** A row was picked. The menu stays open; when it closes after a pick, `typed` is cut from the text. */
  onPick(item: MentionMenuItem): void;
}

/** Row layout passed by a list body to `ChatResponse`. */
export interface ChatResponseLayout {
  [key: string]: unknown;
}

export interface MessageListBodyProps {
  pairs: MessagePair[];
  isStreaming: boolean;
  renderDefault(): ReactNode;
  renderResponse(pair: MessagePair, isLast: boolean, layout?: ChatResponseLayout): ReactNode;
  setMessageRef(key: string, el: HTMLDivElement | null): void;
}

export interface ChatResponseInput {
  pair?: MessagePair;
  layout?: ChatResponseLayout;
  question: string;
  isStreaming: boolean;
  isLastMessage: boolean;
  unanswered: boolean;
}

/** Pieces of a rendered answer, for a row layout that draws them itself. */
export interface ChatResponseParts {
  activeTab: ResponseTab;
  setActiveTab(tab: ResponseTab): void;
  sourcesCount: number;
  citationCount: number;
  /** The question card owns the row (live or stored). */
  askCardOwnsRow: boolean;
  renderTabContent(opts?: { flush?: boolean }): ReactNode;
  renderActions(opts?: { compact?: boolean }): ReactNode;
  filtersAndAttachments: ReactNode;
  previewDialog: ReactNode;
  withRowKey(node: ReactNode): ReactNode;
  onEditQuery(): void;
  /** Knowledge nodes the question names with `@`, drawn as chips in it. */
  questionMentions: AppliedFilterNode[];
  /** Where in the question the server wrote the word for a source the reader can't open. */
  questionWithheld?: readonly number[];
}

export interface ChatResponseExtension {
  hideTabs: boolean;
  hideConfidence: boolean;
  /**
   * Set the question as a headline under a byline: no space above it, sized by its length (18 px when `compact`),
   * 24 px down to what follows, and 8 px from the confidence to the answer.
   */
  headline?: { compact: boolean };
  allowRegenerate: boolean;
  /** Offer Edit on the last question. Unset: the owner rule (not on a chat shared with the viewer). */
  allowEditQuery?: boolean;
  /** Offer Helpful and Not helpful on the answer. Unset: the owner rule (not on an agent chat shared with the viewer). */
  allowFeedback?: boolean;
  /** Offer Fork on the answer. Unset: the owner rule (not on a chat shared with the viewer). */
  allowFork?: boolean;
  /** Show the applied-filter chips under the question when the chat has no right column. Defaults to true. */
  showAppliedFilters?: boolean;
  /** The list draws its own bar over text selected in its rows, so the answer draws none over its own. */
  ownSelectionBar?: boolean;
  /** Replaces the time line under the question. */
  questionMeta?: ReactNode;
  /** Beside the question's own Copy and Edit. */
  questionActions?: ReactNode;
  /** Beside the answer's confidence level, after a dot; alone in its place when the answer has none. */
  confidenceNote?: ReactNode;
  /** Above the tabs. */
  beforeTabs?: ReactNode;
  /** In the answer tab, after the answer. */
  answerExtras?: ReactNode;
  /** After the tab content. */
  afterContent?(activeTab: ResponseTab): ReactNode;
  /** After the answer's own actions, before its model details. */
  leadingActions?: ReactNode;
  /** A group chat's answer row: Sources first, Reply and Share among the actions, the rest behind ⋯. */
  roomToolbar?: RoomToolbar;
  /** The live question card is read-only, waiting for this person. */
  askCardReadOnlyFor?: { name: string | null };
  /** The live question card can be filled in but not sent yet; the text says why. */
  askCardSubmitHeld?: string;
  /**
   * Someone else asked this question: the viewer sees which tools the agent could not use, but cannot connect them
   * for that turn. Unset, the viewer asked it.
   */
  toolsConnectReadOnlyFor?: { agentName: string | null };
  /**
   * The viewer asked this question, so its run acts for them: its connect cards are theirs to connect (`false`:
   * someone else's, read-only). Unset: the conversation's owner's, as when only the owner asks.
   */
  askedByViewer?: boolean;
  /** Who answers the approval card instead of the conversation's owner: this person, or the viewer when `null`. */
  approvalCardReadOnlyFor?: { name: string | null } | null;
  /** Whom the run's questions were put to, by name, when not the reader: "Asked Maya a question". Unset: "you". */
  askedName?: string;
  /** The approval card in this reply still waits, or was passed over. Unset: it waits on the latest reply alone. */
  approvalCardWaits?: boolean;
  /**
   * The question card in this reply still waits on its asker: a new question of theirs passes it over, anyone else's
   * does not. Unset: it waits on the latest reply alone (UXINT-5 D6).
   */
  askCardWaits?: boolean;
  /** When the asker's next question passed the approval card over (epoch ms). Unset: not known. */
  approvalCardClosedAt?: number;
  /** The approval card can be read but not answered yet; the text says why. */
  approvalCardHeld?: string;
  /** Someone else answered their approval card and their run goes on: no line about it, and no actions, until it ends. */
  approvalCardAnswered?: boolean;
  /** The row has no answer of its own to rate, copy or read aloud (only a card or its line): no actions under it. */
  hideActions?: boolean;
  /**
   * Someone else asked this question and stopped its answer: the stopped card's words, naming them. Unset, the viewer
   * stopped it ("You stopped this response").
   */
  stoppedByOther?: { title: string; partialBody: string };
  /**
   * Someone else's message in the chat closed this row's question card: the words that say so, naming them. Unset, the
   * viewer's did ("You replied in the chat.").
   */
  repliedByOther?: string;
  /**
   * Someone else answered this row's question card, and what they picked is withheld from the viewer: the words that
   * say so, naming them. Unset: "Answered".
   */
  answeredByOther?: string;
  /** Adjusts the request that answers a live question card. */
  decorateResumeRequest?(request: StreamChatRequest, pending: PendingAskUserQuestion): void;
  /** A whole row layout; `null` draws the default one. */
  renderRow?(parts: ChatResponseParts): ReactNode | null;
}

export interface ChatRowOptions {
  conversation: Conversation;
  agentId?: string;
  /** Set in a project's list: a chat closed by its row's action goes back to that project. */
  projectId?: string;
  ownerMenu: ReactNode;
  isHovered: boolean;
  /** The row's chat is the one open in the page. */
  isActive?: boolean;
  onMenuOpenChange(open: boolean): void;
  applyProjectChange(projectId: string | null): Promise<void>;
  isMutationBlocked(): boolean;
  /** Pins or unpins the chat in the viewer's own list; unset where the row offers no pin. */
  onTogglePin?(): void;
}

export interface ChatRowExtension {
  rightSlot: ReactNode;
  dialogs: ReactNode;
  /** `true` when the move was taken over (e.g. previewed first). */
  interceptProjectChange(projectId: string | null): boolean;
}

/** How the queue list above the composer draws its rows. */
export interface QueueListExtension {
  /** Replaces the list's hint; `null` keeps it. */
  hint: string | null;
  /** A queued question as its row shows it. */
  rowText(item: QueuedSend): string;
  /**
   * What the row shows after its text. `files` is the row's files tag (`null` without files); `paired`: the question
   * waits in the paired slot's queue.
   */
  rowTags(item: QueuedSend, opts: { paired: boolean; files: ReactNode }): ReactNode;
}

/** The project whose sidebar offers to start a chat with others. */
export interface SharedChatsStartProject {
  projectId: string;
  /** Opens a new chat in the project, as the sidebar's own "New chat" does. */
  openNewChat(): void;
}

/** How the rail's Shared chats section offers to start a chat with others. */
export interface SharedChatsStart {
  /** The heading's +. */
  onAdd(): void;
  /** The +'s accessible name. */
  addLabel: string;
  /** The short line the section shows while it has no chat, as Your chats has its own. */
  emptyText: string;
}

/** A page of one of the rail's lists. */
export interface RailListPage {
  conversations: Conversation[];
  pagination: ConversationsListResponse['pagination'];
}

export interface ChatSlots {
  useChatAccess(slotId: string | null): ChatAccess;
  usePageEffects(slotId: string | null): void;
  /**
   * For as long as the chat rail is up, on every page that shows it (Chat, Agents, All artifacts). Optional: slot
   * sets that have no rail effects leave it out.
   */
  useRailEffects?(): void;
  /**
   * The rail's first read of one of its lists. Slots that follow more of a person's chats than the rail keeps read them
   * with this one request: `read` takes how many rows to ask for, and the rail keeps its own part of what comes back.
   * Unset: the rail asks for its own rows.
   */
  readRailFirst?(source: 'owned' | 'shared', read: (limit?: number) => Promise<RailListPage>): Promise<RailListPage>;
  /**
   * Unset or `null`: Shared chats shows only while it has a chat, with no +. Set: it stays while empty, with its + and
   * `emptyText`. In a project's sidebar it gets that project, and `openNewChat` opens a new chat in it, where the chat
   * it starts goes.
   */
  useSharedChatsStart?(project?: SharedChatsStartProject): SharedChatsStart | null;
  /**
   * Drawn at the end of a rail list's "More": the mark of the loaded chats it hides. Unset: the rail draws the strongest
   * of their row marks.
   */
  useMoreMark?(hidden: Conversation[], currentConversationId: string | null): ReactNode;
  useConversationShareAdapter(conversationId: string | null, agentId: string | null): ShareAdapter | null;
  useChatHeader(opts: ChatHeaderOptions): ChatHeaderExtension;
  /** Replaces the message list of a loaded, empty chat. */
  useEmptyState(opts: { slotId: string | null; onPick(text: string): void }): ReactNode | null;
  /** Above the composer, for as long as the chat is open. It hosts the queue's sending (`useQueuedSends`). */
  ComposerBanners: ComponentType<{ slotId: string | null; hasMessages: boolean }>;
  useComposerSend(opts: ComposerSendOptions): ComposerSendExtension;
  /** The project workspace's composer; the default adds nothing to it. */
  useProjectComposer(projectId: string): ProjectComposerExtension;
  useQueueList(opts: { slotId: string | null; pairedSlotId: string | null }): QueueListExtension;
  useComposerInput(opts: ComposerInputOptions): ComposerInputExtension;
  /** The `@` menu's groups besides Sources; the default adds none, so `@` names sources only. */
  useMentionGroups(ctx: MentionGroupsContext): MentionGroupsResult;
  /** A menu opened from typed text other than `@`; the default opens none. Every composer field asks it, the rich one too. */
  useComposerTrigger(ctx: ComposerTriggerContext): ComposerTriggerMenu | null;
  ComposerField: ForwardRefExoticComponent<ComposerFieldProps & RefAttributes<ComposerInputHandle>>;
  /**
   * The message list of a chat that has messages; `renderDefault` draws the default list, its composer docked in it.
   * A list drawn without it docks `composer` at its foot: the transcript scrolls behind it and fades out there.
   */
  MessageList: ComponentType<{ renderDefault(): ReactNode; composer?: ReactNode }>;
  MessageListBody: ComponentType<MessageListBodyProps>;
  /** Beside the chat column on wide screens, while no file preview is open there. */
  SidePanel: ComponentType<{ slotId: string | null }>;
  useResponseExtension(input: ChatResponseInput): ChatResponseExtension;
  QueryText: ComponentType<{ text: string }>;
  /** The question as the heading draws it, before a source chip or a link cuts it into pieces. */
  useQuestionHeading: (question: string) => string;
  /** An answer's text holding `ANSWER_INLINE_MARK` (`answer.toMarkdown`). */
  AnswerInlineText: ComponentType<{ text: string }>;
  /** Conversations a list may show. */
  useVisibleConversations<T extends { id: string }>(rows: T[]): T[];
  /** Conversations of an agent shared with the user, shown in their own section. */
  useAgentSharedConversations(rows: Conversation[]): Conversation[];
  useChatRow(opts: ChatRowOptions): ChatRowExtension;
}

function useOwnerAccess(slotId: string | null): ChatAccess {
  const isOwner = useChatStore((s) => (slotId ? s.slots[slotId]?.isOwner ?? null : null));
  // Someone a durable chat was shared with for editing sends turns of their own in it while the agent harness takes
  // new turns for the org (its collaborator turns); in an agent's chat, and anywhere else, a chat shared with you is
  // read-only. While the harness is paused their turn would go to today's loop, which serves the owner alone.
  const collaborates = useChatStore((s) => {
    const slot = slotId ? s.slots[slotId] : undefined;
    return slot?.accessLevel === 'write' && slot.durable === true && !slot.threadAgentId;
  });
  const harnessTakesTurns = useFeatureFlagsStore(selectAgentHarnessEnabled);
  // `null` means "not yet known" (loading): keep the composer to avoid a flash.
  const showComposer = isOwner !== false || (collaborates && harnessTakesTurns);
  return {
    isOwner,
    canShare: isOwner === true,
    showComposer,
    readOnlyNote: !showComposer,
    shareAgentChats: true,
  };
}

function useLegacyShareAdapter(conversationId: string | null, agentId: string | null): ShareAdapter | null {
  return React.useMemo(
    () => (conversationId ? createChatShareAdapter(conversationId, agentId ? { agentId } : undefined) : null),
    [conversationId, agentId],
  );
}

// The page's header overlay positions the share group; the default adds nothing around it.
const NO_HEADER: ChatHeaderExtension = { render: (shareGroup) => shareGroup };

const NO_COMPOSER_SEND: ComposerSendExtension = {
  accessories: null,
  intercept: () => false,
  beforeAppend: () => {},
  messageCustom: () => NO_FIELDS,
  afterAppend: () => {},
};

const NO_PROJECT_COMPOSER: ProjectComposerExtension = {
  accessories: null,
  sendExtra: () => undefined,
};

const PLAIN_QUEUE_LIST: QueueListExtension = {
  hint: null,
  rowText: (item) => item.query,
  rowTags: (_item, { files }) => files,
};

/** Above the box: that the new chat the + on a project's Your chats started is one only its author can see. */
function DefaultComposerBanners({ slotId }: { slotId: string | null }) {
  const { t } = useTranslation();
  useQueuedSends(slotId);
  const onlyMe = useChatStore((s) => s.activeSlotId === null && s.onlyMeChatIn !== null && s.onlyMeChatIn === s.activeProjectId);
  if (!onlyMe) return null;
  return (
    <Flex align="center" gap="1" style={{ paddingBottom: 'var(--space-2)' }}>
      <MaterialIcon name="lock" size={14} color="var(--text-secondary)" />
      <Text size="1" color="gray">{t('chat.projects.newOnlyYouChat')}</Text>
    </Flex>
  );
}

const PLAIN_COMPOSER_INPUT: ComposerInputExtension = {
  rich: false,
  resolveSend: (message) => ({ text: message }),
  overlay: null,
};

const NO_MENTION_GROUPS: MentionGroupsResult = { groups: [] };

const DEFAULT_RESPONSE: ChatResponseExtension = { hideTabs: false, hideConfidence: false, allowRegenerate: true };

/** The viewer's own answer in a chat someone else owns: they answer its cards (`null`) and connect what it needs. */
const ASKED_BY_VIEWER: ChatResponseExtension = { ...DEFAULT_RESPONSE, askedByViewer: true, approvalCardReadOnlyFor: null };

/** Who asked the question an answer replies to, as its viewer sees it. */
type AnswerAsker = 'viewer' | 'owner' | 'other';

/** Each stored row's turn by row id: the sender its rows name, or `null` for the chat's owner. */
const askersOfRows = new WeakMap<readonly ConversationMessage[], ReadonlyMap<string, string | null>>();

function turnAskers(rows: readonly ConversationMessage[]): ReadonlyMap<string, string | null> {
  const known = askersOfRows.get(rows);
  if (known) return known;
  const askers = new Map<string, string | null>();
  let asker: string | null = null;
  for (const row of rows) {
    const sender = row.senderId ? String(row.senderId) : null;
    // A question starts its turn: the rows after it answer that question, unless one names a sender of its own.
    if (row.messageType === 'user_query') asker = sender;
    askers.set(row._id, sender ?? asker);
  }
  askersOfRows.set(rows, askers);
  return askers;
}

/**
 * Who asked the question `pair` answers. The agent harness stores the turns of someone the chat was shared with for
 * editing under their id (`senderId`); a turn that names nobody is the owner's. An answer with no stored row is one
 * this tab sent. Without the pair or the stored rows, the chat's owner asked it, as when only the owner could ask.
 */
function answerAsker(slot: ChatSlot | undefined, pair: MessagePair | undefined, viewerId: string | null): AnswerAsker {
  const ownChat = slot?.isOwner !== false;
  if (!slot || !pair || !slot.rawMessages) return ownChat ? 'viewer' : 'owner';
  const askers = turnAskers(slot.rawMessages);
  let id = [pair.key, pair.messageId].find((key) => key !== undefined && askers.has(key));
  if (id === undefined) {
    // A live answer with no stored row: the stored question it answers says who asked, when the run was joined after
    // the question was saved (a reload, or someone else's run followed). Else this tab sent it.
    const last = slot.rawMessages[slot.rawMessages.length - 1];
    if (!pair.isStreaming || last?.messageType !== 'user_query') return 'viewer';
    id = last._id;
  }
  const asker = askers.get(id) ?? null;
  if (asker === null) return ownChat ? 'viewer' : 'owner';
  return asker === viewerId ? 'viewer' : 'other';
}

/**
 * An answer as the default build draws it, by who asked its question. Someone else's answer (the owner's, in a chat
 * shared with the viewer, or a turn another person sent): its stop card does not say the viewer stopped it, the tools
 * its run could not use are listed without the offer to connect them, which is the asker's, and the line for an
 * approval card names who answers it, the owner when the chat's row in the shared lists says who that is. The viewer's
 * own answer in a chat someone else owns is theirs as in their own chat: they answer its cards and connect its tools.
 */
function useDefaultResponseExtension({ pair }: ChatResponseInput): ChatResponseExtension {
  const { t } = useTranslation();
  const slotId = useAnswerSlotId();
  const viewerId = useAuthStore((s) => s.user?.id ?? null);
  const ownChat = useChatStore((s) => (slotId ? s.slots[slotId]?.isOwner !== false : true));
  const asker = useChatStore((s) => answerAsker(slotId ? s.slots[slotId] : undefined, pair, viewerId));
  const ownerName = useChatStore((s) => {
    const convId = slotId ? s.slots[slotId]?.convId : null;
    if (asker !== 'owner' || !convId) return null;
    const row = [...s.sharedConversations, ...s.agentSharedConversations].find((c) => c.id === convId);
    return row?.sharedBy?.name?.trim() || null;
  });
  return React.useMemo(() => {
    if (asker === 'viewer') return ownChat ? DEFAULT_RESPONSE : ASKED_BY_VIEWER;
    const answeredBy = asker === 'other' ? { name: null } : ownerName !== null ? { name: ownerName } : undefined;
    return {
      ...DEFAULT_RESPONSE,
      askedByViewer: false,
      stoppedByOther: {
        title: t('chat.runError.stoppedByOtherTitle'),
        partialBody: t('chat.runError.stoppedByOtherBodyPartial'),
      },
      toolsConnectReadOnlyFor: { agentName: null },
      ...(answeredBy !== undefined && { approvalCardReadOnlyFor: answeredBy }),
    };
  }, [asker, ownChat, ownerName, t]);
}

const PlainComposerField = forwardRef<ComposerInputHandle, ComposerFieldProps>(function PlainComposerField(props, ref) {
  return <TextareaComposerField ref={ref} {...props} />;
});

function DefaultMessageList({ renderDefault }: { renderDefault(): ReactNode }) {
  return <>{renderDefault()}</>;
}

function DefaultMessageListBody({ renderDefault }: MessageListBodyProps) {
  return <>{renderDefault()}</>;
}

// Loaded on first use: it draws answers' sources and files, which a chat that never opens it does not need.
const AnswerSidePanel = dynamic(() => import('./components/answer-panel/answer-panel').then((m) => m.AnswerSidePanel), { ssr: false });

function PlainQueryText({ text }: { text: string }) {
  return <>{text}</>;
}

export const defaultChatSlots: ChatSlots = {
  useChatAccess: useOwnerAccess,
  usePageEffects: () => {},
  useRailEffects: () => {},
  useConversationShareAdapter: useLegacyShareAdapter,
  useChatHeader: () => NO_HEADER,
  useEmptyState: () => null,
  ComposerBanners: DefaultComposerBanners,
  useComposerSend: () => NO_COMPOSER_SEND,
  useProjectComposer: () => NO_PROJECT_COMPOSER,
  useQueueList: () => PLAIN_QUEUE_LIST,
  useComposerInput: () => PLAIN_COMPOSER_INPUT,
  useMentionGroups: () => NO_MENTION_GROUPS,
  useComposerTrigger: () => null,
  ComposerField: PlainComposerField,
  MessageList: DefaultMessageList,
  MessageListBody: DefaultMessageListBody,
  SidePanel: AnswerSidePanel,
  useResponseExtension: useDefaultResponseExtension,
  QueryText: PlainQueryText,
  useQuestionHeading: (question) => question,
  AnswerInlineText: PlainQueryText,
  useVisibleConversations: (rows) => rows,
  useAgentSharedConversations: (rows) => rows,
  useChatRow: ({ ownerMenu }) => ({ rightSlot: ownerMenu, dialogs: null, interceptProjectChange: () => false }),
};
