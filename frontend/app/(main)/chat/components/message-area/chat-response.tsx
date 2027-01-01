'use client';

import React, {
  useState,
  useMemo,
  useRef,
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useContext,
} from 'react';
import { Box, Button, Callout, Flex, Text } from '@radix-ui/themes';
import { SelectedCollections } from '../selected-collections';
import { AppliedFilters } from '../applied-filters';
import { hasComposerApplied, withTurnComposerFilters } from '../../stores/composer-filters-store';
import { ResponseTabs, responseTabIds } from './response-tabs';
import { ConfidenceIndicator } from './confidence-indicator';
import { SearchDegradedNote } from './search-degraded-note';
import { AccessNotices, type AccessNotice } from '@/app/components/feedback/access-notice';
import { LimitedSourcesNote } from '@/app/components/license-notices/limited-sources-note';
import { AnswerContent } from './answer-content';
import { QuoteSelectionLayer } from './quote-selection-toolbar';
import { StatusMessageComponent } from './status-message';
import { SlowAnswerNote } from './slow-answer-note';
import { MessageActions } from './message-actions';
import { SourcesTab } from './response-tabs/citations/sources-tab';
import { CitationsTab } from './response-tabs/citations/citations-tab';
import { ArtifactsPanel } from './artifacts-panel';
import { useArtifactActions } from './use-artifact-actions';
import { ApprovalInteraction, InteractionReceipt, QueuedInteraction, type InteractionState } from './interaction-card';
import { connectWaitingLine } from './connect-card';
import { VerificationPanel } from './run-gate-cards';
import { FilesChanged } from './files-changed';
import { RunSummary } from './run-summary';
import { NotFoundNotice } from './not-found-notice';
import { SourceRemovedNotice, sourceRemovedOf } from './source-removed-notice';
import { CouldNotDoNotice } from './could-not-do-notice';
import { cardWords, type CardWords } from './grounding-card';
import { notFoundOf, withoutNotFoundLine } from '../../subject-not-found';
import { couldNotDoOf, withoutLeadLine } from '../../could-not-do';
import { CloneUnavailableCards, OutsideAccess } from './outside-access';
import { changedFilesFromArtifacts, changedFilesFromEngine, type ChangedFile } from '../../engine-steps';
import { MemoryChip } from './memory-chip';
import { useTurnMemories } from '../../hooks/use-turn-memories';
import { AttachmentChip } from './attachment-chip';
import { decideApproval, decideApprovals, decidedRuns } from '../../approvals';
import { streamMessageForSlot } from '../../streaming';
import { buildStreamChatRequestForSlot } from '../../runtime';
import {
  AskUserQuestionCard,
  answerSummary,
  askUserQuestionOwnsRow,
  showsStoppedMarker,
  stoppedOnCardAnswer,
  buildResumeMessage,
  isAskUserQuestionExpired,
  normalizeAskUserQuestionPayload,
} from './ask-user-question-card';
import {
  activeInteractionKey,
  approvalAnchor,
  groupApprovals,
  isOpenGroup,
  mergeApprovals,
  openCalls,
  orderInteractions,
  partAnchors,
  questionAnchor,
  savedApprovals,
  waitingSince,
  type ApprovalGroup,
  type PlacedInteraction,
} from '../../interactions';
import { ErrorNextStep } from './error-next-step';
import { ConnectToolsCard } from './connect-tools-card';
import { UnavailableToolsNotice } from './unavailable-tools-notice';
import { McpSignInCard } from './mcp-sign-in-card';
import { ToolApprovalCard, ToolApprovalReceipts, ToolApprovalStubNotice } from './tool-approval-card';
import { FloatedAskPointer } from '../job-ask/floated-ask-pointer';
import { floatsGroup, pointerKey, useFloatedAsks } from '../job-ask/job-asks';
import {
  answeredToolApproval,
  findApprovalStub,
  findToolApproval,
  hasApprovalCard,
  hasApprovedCall,
  settledToolApprovals,
  withoutWaitingLine,
} from '../../tool-approval';
import { mcpSignInServers } from '../../mcp-sign-in';
import { cannotRun, toolsBlockedDetails, type ChatStreamErrorInfo } from '../../stream-error';
import type { UnavailableTool } from '../../unavailable-tools';
import { TurnJobs } from './job-card/turn-jobs';
import { useIsJobPart } from './job-card/job-parts';
import { AgentActivityTimeline, AskedPerson, CollapsibleActivitySection, citedEarlierReplies, earlierReplies, getVisibleRootParts, hasMultiStepActivity, holdsLiveText, planFromParts, RunNotices, SteeringMessage } from './agent-activity';
import { TRAIL_FOLD_EVENT } from './keep-on-screen';
import { ExpandableUserQuery } from './expandable-user-query';
import { answerQuestionCard } from '../../question-answer';
import { questionSendKey, useCardSend } from '../../card-send';
import { admissionRefusalText, answerErrorText, isCutOffAnswer, oneClickStep } from '../../harness-errors';
import { CardSendNotice } from './card-send-notice';
import { SentPasteChip } from './sent-paste-chip';
import { AnswerFailed } from './answer-failed';
import { RunErrorCard } from './run-error-card';
import { chatExtension, chatSlots } from '@/config';
import type { ChatResponseLayout, ChatResponseParts } from '../../chat-extension';
import { allProjectSourcesOff, withoutFailedTurn, type MessagePair, type RetryTurn } from './message-pairs';
import { useCommandStore } from '@/lib/store/command-store';
import { useChatStore } from '../../store';
import { toast } from '@/lib/store/toast-store';
import { askedAgainHere, checkSources } from '../../utils/check-sources';
import { isPlainChat, nothingOpenIn, openChatNow, openTurnScope, picksAreClosed, sayNothingOpen } from '../../utils/open-scope';
import { lostPicks, resendApplied, resendScope } from '../../utils/restore-applied-filters';
import { answerSlotIdNow, useAnswerSlotId, useScopedSlotId } from './answer-slot-scope';
import { debugLog } from '../../debug-logger';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import {
  buildAssistantApiFilters,
  type ChatSlot,
  type ConversationMessage,
  type AskUserQuestionAnswer,
  type AskUserQuestionPayload,
  type AttachmentRef,
  type ConfidenceLevel,
  type ModelInfo,
  type StatusMessage,
  type ResponseTab,
  type ChatArtifact,
  type AppliedFilters as AppliedFiltersData,
  type AppliedFilterNode,
  type MessagePart,
} from '../../types';
import { AnswerPanelScope } from '../answer-panel/answer-panel-store';
import {
  SourcesButton,
  sourceConnectors,
} from '../answer-panel/sources-button';
import type { SentCommand } from '../../commands';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import type { CutShortReason } from '@/lib/contracts/harness/generated/core/enums';
import { budgetScopeOf, cutShortOf } from '../../cut-short';
import type { BudgetScope } from '../../types';
import { CutShortNotice } from './cut-short-notice';
import { OutcomeNotice } from './outcome-notice';
import { useLiveRunCost } from './use-live-run-cost';
import { hasLegacyOutcomeWords, runOutcomeOf } from '../../run-outcome';
import type { CitationMaps, CitationCallbacks } from './response-tabs/citations';
import { emptyCitationMaps } from './response-tabs/citations';
import { repairStreamingMarkdown } from '../../utils/repair-streaming-markdown';
import { citedAnswer, type CitedAnswer } from '../../utils/cited-answer';
import { extractAnswerMarkers } from '../../utils/parse-download-markers';
import { isAskUserQuestionTool, isRefusedQuestion } from '../../utils/tool-display';
import { hasAnyFilter } from '../../utils/tree-selection';
import { mentionedNodes } from '../../utils/node-mentions';
import { DownloadTasks } from './download-tasks';
import { useDecisionAuthority } from '../../hooks/use-decision-authority';
import { approvalAskRules } from '@/config';
import { ViewActivityButton } from '../activity-panel/activity-panel-host';
import { RunCommandActions } from './run-command-actions';
import { sentRunLine } from '../../sandbox-commands';
import { ContextCompactedRow } from './context-compacted-row';
import { DashboardCards } from './dashboard-card';
import { useMessageRun } from '../activity-panel/use-activity-run';
import { useRunAgentVersion } from '../../hooks/use-run-agent-version';
import { RunVersionLabel } from './run-version-label';
import { useAttachmentPreview } from '../../hooks/use-attachment-preview';
import { KnowledgeBaseApi, KnowledgeHubApi } from '@/knowledge-base/api';
import type { KnowledgeHubApiResponse, NodeType } from '@/knowledge-base/types';
import { FolderDetailsSidebar } from '@/knowledge-base/components/dialogs/folder-details-sidebar';
import { TextPreviewDialog } from '../text-preview-dialog';
import { isPastedTextAttachment } from '../../utils/paste-attachment';
import { useTranslation } from 'react-i18next';
import { CitationMessageRowKeyContext } from './response-tabs/citations/citation-popover-control';
import { useInlineCitationPopoverStore } from './response-tabs/citations/citation-popover-store';
import { useNarrationGlide } from './narration-glide';
import { useMinutesLeft } from './use-minutes-left';
import { useChatPageOptions } from '../../chat-page-options';
import { appLocale } from '@/lib/utils/app-locale';

/** The question's time: the clock today, the date and the clock before today. */
function formatQuestionTime(isoString: string): string {
  const date = new Date(isoString);
  if (isNaN(date.getTime())) return '';
  const time = { hour: 'numeric', minute: '2-digit' } as const;
  return date.toDateString() === new Date().toDateString()
    ? date.toLocaleTimeString(appLocale(), time)
    : date.toLocaleDateString(appLocale(), { month: 'short', day: 'numeric', ...time });
}

// Stable empty reference — avoids creating new objects in default params
const EMPTY_CITATION_MAPS: CitationMaps = emptyCitationMaps();

// The card every chat draws the run's work in. No bottom padding: the activity inside ends with its own bottom
// margin. A step of light above the page, as wide as the answer column; it sets the work apart, so no rule follows it.
const ACTIVITY_CARD_STYLE: React.CSSProperties = {
  border: '1px solid var(--olive-5)',
  background: 'var(--olive-2)',
  borderRadius: 'var(--radius-3)',
  padding: 'var(--space-3) var(--space-3) 0',
  marginBottom: 'var(--space-5)',
};

function buildQuestionCardReadAloudText(payload: AskUserQuestionPayload, words: CardWords): string {
  const parts: string[] = [];
  if (payload.userIntent) parts.push(words.intent(payload.userIntent));
  payload.questions.forEach((q, i) => {
    parts.push(`Question ${i + 1}: ${words.question(q.question)}`);
    q.options.forEach((opt) => parts.push(`Option: ${words.label(opt.label)}`));
  });
  return parts.join('. ');
}

interface FeedbackInfo {
  value?: 'like' | 'dislike';
}

export interface ChatResponseProps {
  question: string;
  answer: string;
  citationMaps?: CitationMaps;
  citationCallbacks?: CitationCallbacks;
  confidence?: ConfidenceLevel;
  /** A search behind this answer was served with less than the full search. */
  searchDegraded?: boolean;
  accessNotices?: AccessNotice[];
  isStreaming?: boolean;
  modelInfo?: ModelInfo;
  /** Collections attached to this message (e.g. KB filters the user selected) */
  collections?: Array<{ id: string; name: string }>;
  appliedFilters?: AppliedFiltersData;
  /** More of what the question was scoped to, drawn with the applied-filter chips (`chatExtension.pairs.filterExtras`). */
  filterExtras?: React.ReactNode;
  /** Where in the question the server wrote the word for a source the reader can't open. */
  withheldSources?: readonly number[];
  /** Backend _id of the bot_response message (used for regenerate) */
  messageId?: string;
  /** Whether this is the last bot message in the conversation */
  isLastMessage?: boolean;
  /** This reply's row in the thread (`messagePairs[].key`): an approval card's answer carries it on. */
  rowId?: string;
  /**
   * The row's identity on screen, which stays the same when the streamed reply is swapped for the saved one.
   * Not read while the answer shows the step timeline (it has no clock to key).
   */
  renderKey?: string;
  /** The page joined this run part-way (reloaded mid-answer). Not read while the answer shows the step timeline. */
  resumed?: boolean;
  /** Streaming content — only passed for the currently-streaming message */
  streamingContent?: string;
  /** Current status message — only passed for the currently-streaming message */
  currentStatusMessage?: StatusMessage | null;
  /** Streaming citation maps — only passed for the currently-streaming message */
  streamingCitationMaps?: CitationMaps | null;
  /** Artifacts generated during streaming (coding sandbox, etc.) */
  streamingArtifacts?: ChatArtifact[];
  /** recordId -> highest version seen anywhere in this conversation (see `MessageList`) — powers the "newer version available" hint on older cards. */
  latestArtifactVersions?: ReadonlyMap<string, number>;
  /** Live agent-activity transcript — only passed for the currently-streaming message. */
  streamingParts?: MessagePart[];
  /** Persisted agent-activity transcript from `ConversationMessage.parts` (absent for older messages). */
  persistedParts?: MessagePart[];
  /**
   * Thread row key (`messagePairs[].key`) for list-scoped inline-citation
   * popover store (see `citationMessageRowKey`). Omit in read-only views (e.g. archived) so badges stay uncontrolled.
   */
  citationMessageRowKey?: string;
  /** ISO timestamp of when the user sent this query */
  createdAt?: string;
  /** Attachments uploaded with this user query (PDF / JPEG / PNG). */
  attachments?: AttachmentRef[];
  /** The /command the question was sent as (SLASH1). */
  command?: SentCommand;
  /** Persisted ask_user_question payload from a historical tool_call — renders read-only question card */
  persistedAskUserQuestion?: AskUserQuestionPayload;
  persistedAskUserQuestionAnswers?: Record<string, AskUserQuestionAnswer>;
  /** The card was answered, with none of what was picked readable here: it reads as answered, never as skipped. */
  persistedAskUserQuestionAnswerWithheld?: boolean;
  /** Persisted feedback value from the backend — initialises the like/dislike button state */
  feedbackInfo?: { value?: 'like' | 'dislike' };
  /** Set when this response was cut short by a user-initiated Stop (see `IMessage.status`, Node). */
  status?: 'stopped';
  /** The limit that cut the run's work short (BUDGETEND): the answer is what it gathered, with a notice. */
  truncatedBy?: CutShortReason;
  /** With `truncatedBy` `budget`: which budget beyond the run's own ran out (C9.06, WP-51); `budgetStopLines` words it. */
  budgetScope?: BudgetScope;
  /** ANSWER-CONTRACT-FU-2: the saved message's not-found fact, read when its final part is a live one. */
  notFound?: unknown;
  /** The saved answer was removed because a record it used was deleted: `SourceRemovedNotice` stands in its place. */
  sourceRemoved?: boolean;
  /** R32REPO-FU-1: the saved message's "could not do" fact, read the same way. */
  limits?: unknown;
  /** The server's error code and details when this reply is a failed run. */
  streamError?: ChatStreamErrorInfo;
  /** Tools the person asking had not connected; the answer went on without them. */
  unavailableTools?: UnavailableTool[];
  /** The run failed: `answer` is the error text. */
  failed?: boolean;
  /** Resend the turn; offered on a failed last answer to someone who can send in this chat. */
  onRetry?: (turn: RetryTurn) => void;
  /** Ask again, where an extension's own list sends it as it sends any question of its own. */
  onAskAgain?: (turn: RetryTurn) => void;
  /** The viewer can send in this chat; regenerate, and quoting the answer, are offered only then. */
  canSend?: boolean;
  /**
   * No assistant row exists for this question (see `buildMessagePairs`). The
   * question is drawn on its own: an answer area, tabs and message actions
   * would all be empty controls over a reply that was never produced.
   */
  unanswered?: boolean;
  /** The durable run that wrote this answer, when the saved message names it (CTL-3: its activity and plan). */
  runId?: string;
  /** The answer is withheld: show why, and a way to ask again. */
  answerHidden?: ConversationMessage['answerHidden'];
  /**
   * A Compare column: the question is drawn once above both columns, and the
   * reply cannot be regenerated or re-answered while two answers compete.
   */
  columnMode?: boolean;
  /** The pair this row draws, for row extensions. */
  pair?: MessagePair;
  /** Row layout from the list body. */
  layout?: ChatResponseLayout;
}

const notARetry = (step: ReturnType<typeof oneClickStep>): boolean => step === 'new_conversation' || step === 'reload';

type HiddenReason = NonNullable<ChatResponseProps['answerHidden']>['reason'];

/** The hidden-answer notice for its reason: what hid it, and what the reader can do; "ask again" only beside the button. */
function hiddenNoticeKey(reason: HiddenReason, offersAskAgain: boolean): string {
  switch (reason) {
    case 'access_check_unavailable':
      return 'chat.answerHidden.unconfirmed';
    case 'personal':
    case 'agent':
    case 'stopped':
      return `chat.answerHidden.notTheirs.${reason}`;
    case 'sources_not_known':
      return 'chat.answerHidden.notTheirs.sourcesNotKnown';
    case 'deleted':
      return offersAskAgain ? 'chat.answerHidden.sourceDeleted' : 'chat.answerHidden.notTheirs.deleted';
    case 'no_longer_accessible':
      return offersAskAgain ? 'chat.answerHidden.lost' : 'chat.answerHidden.lostReader';
    default:
      return 'chat.answerHidden.lostReader';
  }
}

/** An answer the run gave before its last one, its chips scoped to it: the last answer holds the same numbers. */
const EarlierAnswer = React.memo(function EarlierAnswer({
  cited,
  hidden,
  citationCallbacks,
  rowKey,
}: {
  cited: CitedAnswer | undefined;
  /** Why the answer is hidden from its asker, when it is. */
  hidden?: HiddenReason;
  citationCallbacks?: CitationCallbacks;
  rowKey: string | null;
}) {
  const { t } = useTranslation();
  const callbacks = useMemo<CitationCallbacks | undefined>(() => {
    const onPreview = citationCallbacks?.onPreview;
    return onPreview ? { ...citationCallbacks, onPreview: (citation) => onPreview(citation, cited?.citationMaps) } : citationCallbacks;
  }, [citationCallbacks, cited?.citationMaps]);
  if (hidden) {
    return (
      <Text size="2" color="gray" data-testid="earlier-answer-hidden">
        {t(hiddenNoticeKey(hidden, false))}
      </Text>
    );
  }
  if (!cited) return null;
  return (
    <CitationMessageRowKeyContext.Provider value={rowKey}>
      <AnswerContent content={cited.text} citationMaps={cited.citationMaps} citationCallbacks={callbacks} />
    </CitationMessageRowKeyContext.Provider>
  );
});

export const ChatResponse = React.memo(function ChatResponse({
  question,
  answer,
  citationMaps = EMPTY_CITATION_MAPS,
  citationCallbacks,
  confidence,
  searchDegraded = false,
  accessNotices,
  isStreaming = false,
  modelInfo,
  collections,
  appliedFilters,
  filterExtras,
  withheldSources,
  attachments,
  command,
  messageId,
  isLastMessage = false,
  rowId,
  streamingContent = '',
  currentStatusMessage: currentStatusMessageProp = null,
  streamingCitationMaps = null,
  streamingArtifacts,
  latestArtifactVersions,
  streamingParts,
  persistedParts,
  citationMessageRowKey,
  createdAt,
  persistedAskUserQuestion,
  persistedAskUserQuestionAnswers,
  persistedAskUserQuestionAnswerWithheld,
  feedbackInfo,
  status,
  truncatedBy,
  budgetScope,
  notFound: savedNotFound,
  sourceRemoved,
  limits: savedLimits,
  streamError,
  unavailableTools,
  failed = false,
  onRetry,
  onAskAgain,
  canSend = true,
  unanswered = false,
  runId,
  answerHidden,
  columnMode = false,
  pair,
  layout,
}: ChatResponseProps) {
  debugLog.tick('[chat] [ChatResponse]');
  const { t } = useTranslation();
  const blockedTools = isStreaming ? null : toolsBlockedDetails(streamError);
  // A saved answer removed because a record it used was deleted; a live one never carries it.
  const answerRemoved = !isStreaming && sourceRemovedOf(sourceRemoved);
  // The reply failed (the provider was rate limiting, overloaded, ...): its text says why, shown as an error so it
  // doesn't read like an answer. A run stopped on tools it could not use shows their card instead.
  const answerFailed = !isStreaming && !blockedTools && (failed || !!streamError);
  // A failed answer whose typed step is New chat or Reload (the conversation is gone, the page is out of date): sending the same turn again
  // (Regenerate, Edit) would be refused again, so those actions are not offered, and the card's retry gives way to that step.
  const failedStep = answerFailed && streamError?.source ? oneClickStep(streamError.source, streamError.code) : null;
  const stepIsNotARetry = notARetry(failedStep);
  const isMobile = useIsMobile();
  const ext = chatSlots.useResponseExtension({ pair, layout, question, isStreaming, isLastMessage, unanswered });
  // From 1024px a chat's own list has the column beside it, which takes the answer's tabs whether it is open or shut.
  const panelScope = useContext(AnswerPanelScope);
  const { embedded } = useChatPageOptions();
  const panelTakesTabs = panelScope?.column === true;
  // From 1024px the tabs are not drawn under the question (the right column, or a room's own panel, holds them), so the
  // answer starts 16px under the question, with no line between them. Below that the inline tabs follow the question.
  const wideRow = !unanswered && (panelTakesTabs || ext.headline?.compact === false);
  // Text that streamed as the answer and moves into the trail glides there (`useNarrationGlide`).
  const shellRef = useRef<HTMLDivElement>(null);
  useNarrationGlide(shellRef, isStreaming);

  /** Shown only if the stream is active but no SSE status has arrived yet */
  const streamingFallbackStatus = useMemo(
    (): StatusMessage => ({
      id: 'status-waiting',
      status: 'processing',
      message: t('chatStream.thinkingFallback'),
      timestamp: '',
    }),
    [t],
  );

  // ── Render-reason tracking ─────────────────────────────────────────
  const prevCRRef = useRef<Record<string, unknown>>({});
  const currentCRVals: Record<string, unknown> = {
    question, answer, citationMaps, citationCallbacks, confidence,
    isStreaming, modelInfo, collections, appliedFilters, messageId,
    isLastMessage, streamingContent, currentStatusMessage: currentStatusMessageProp,
    streamingCitationMaps, streamingParts, persistedParts, createdAt, persistedAskUserQuestion, persistedAskUserQuestionAnswers, status,
  };
  const crReasons: string[] = [];
  for (const [k, v] of Object.entries(currentCRVals)) {
    // eslint-disable-next-line react-hooks/refs -- intentional: debug render-reason tracking
    if (!Object.is(v, prevCRRef.current[k])) crReasons.push(k);
  }
  if (crReasons.length > 0) {
    debugLog.reason('[chat] [ChatResponse]', crReasons);
  }
  // eslint-disable-next-line react-hooks/refs -- intentional: update previous-props snapshot for next render diff
  prevCRRef.current = currentCRVals;

  // ── Local tab state with mutual exclusivity ────────────────────────
  // Each ChatResponse manages its own tab locally. 'answer' is the default.
  // To enforce that only one message can show sources/citations at a time,
  // we track the active expanded message ID in the slot store.
  const [localTab, setLocalTab] = useState<ResponseTab>('answer');

  const scopedSlotId = useScopedSlotId();
  const answerSlotId = useAnswerSlotId();
  const regenFailure = useChatStore((s) => {
    const failure = answerSlotId && !isStreaming ? s.slots[answerSlotId]?.regenerateFailure : null;
    return failure && (failure.messageId === messageId || failure.messageId === rowId) ? failure : null;
  });
  // The slot this row renders in (an answer's scope, else the render slot, else the active slot): its approvals,
  // run and card state. Without a provider that is the active slot, as on the chat page.
  const rowSlotId = answerSlotId;
  // Read the slot-level activeExpandedMessageId so we can reset to 'answer'
  // when a different message becomes the expanded one.
  // Reads the chat again, so the access check that could not run is asked again. Only a read: nothing is sent.
  const retryAccess = useCallback(() => {
    const convId = answerSlotId ? useChatStore.getState().slots[answerSlotId]?.convId : null;
    if (convId) useChatStore.getState().invalidateConversation(convId);
  }, [answerSlotId]);
  const [checkingSources, setCheckingSources] = useState(false);
  // Nothing is sent while an answer is being written here, or one from another tab or before a reload, so the button
  // says so. A list that sends its questions itself decides about that other one.
  const isBusy = useCallback(
    (slot: ChatSlot | undefined) => Boolean(slot && (slot.isStreaming || (!onAskAgain && slot.remoteRunInProgress))),
    [onAskAgain],
  );
  const answerRunsHere = useChatStore((s) =>
    Boolean((answerHidden || answerRemoved) && answerSlotId && isBusy(s.slots[answerSlotId])),
  );
  const askAgainWaits = answerRunsHere || checkingSources;
  // Asks the same question again as a new turn of this answer's chat, answered with today's access.
  const askAgain = useCallback(async () => {
    if (checkingSources) return;
    let slot = answerSlotId ? useChatStore.getState().slots[answerSlotId] : null;
    // Two answers compete in a Compare column: one is chosen, not asked again.
    if (columnMode || !answerSlotId || !slot || isBusy(slot)) return;
    // The answer may be hidden because access changed: which of a plain chat's sources can be opened is asked first,
    // and the question goes without the others.
    let scope = appliedFilters;
    const plain = isPlainChat(useChatStore.getState(), answerSlotId);
    if (plain && scope && (hasAnyFilter(scope) || lostPicks(scope))) {
      const openChat = openChatNow();
      setCheckingSources(true);
      await checkSources(hasAnyFilter(scope) ? scope : useChatStore.getState().settings.filters);
      setCheckingSources(false);
      slot = useChatStore.getState().slots[answerSlotId];
      // Another chat was opened, or another answer started: it is not asked there.
      if (!slot || isBusy(slot) || openChatNow() !== openChat) {
        toast.info(t('chat.notSentChatChanged'));
        return;
      }
      const open = openTurnScope(scope);
      if (!open) return;
      scope = open;
    }
    // A group chat's question has to name who it asks, and goes the way its own questions go.
    if (onAskAgain) {
      onAskAgain({ question, attachments, collections, appliedFilters: scope, exactScope: true });
      return;
    }
    // Its own scope goes, so what the composer has picked does not decide whether it can be asked.
    const request = plain && (scope || hasAnyFilter(useChatStore.getState().settings.filters))
      ? buildStreamChatRequestForSlot(answerSlotId, question, undefined, undefined, { resend: scope ?? { apps: [], kb: [] } })
      : buildStreamChatRequestForSlot(answerSlotId, question);
    if (!request) return;
    // The turn's own scope and files, not what the composer holds now. The server's usual
    // checks apply: a file the person can no longer read is refused as always.
    if (scope) {
      request.appliedFilters = resendApplied(scope);
      // A list the question left out ran on the agent's own sources of that kind, as reopening the chat restores it.
      request.filters = buildAssistantApiFilters(resendScope(scope, Boolean(request.agentId)));
    } else {
      // An unscoped question stays unscoped, whatever the composer holds now. In an agent chat that
      // is the agent's own sources (a question sent through the API without a scope); empty lists
      // would search none of them.
      delete request.appliedFilters;
      request.filters = request.agentId
        ? { ...useChatStore.getState().agentKnowledgeDefaults }
        : { apps: [], kb: [] };
    }
    // Every project source off goes with the turn's own scope, not with what the picker holds now.
    // Said on the question too: the chat may have left the project since.
    if (allProjectSourcesOff(slot, appliedFilters)) {
      request.noSources = true;
      if (request.appliedFilters) request.appliedFilters.narrowed = true;
    } else delete request.noSources;
    if (attachments && attachments.length > 0) request.attachments = attachments;
    void streamMessageForSlot(answerSlotId, question, withTurnComposerFilters(request, scope));
  }, [answerSlotId, question, appliedFilters, attachments, collections, columnMode, onAskAgain, isBusy, checkingSources, t]);
  const activeExpandedMessageId = useChatStore((s) =>
    answerSlotId ? s.slots[answerSlotId]?.activeExpandedMessageId ?? null : null
  );
  const updateSlot = useChatStore((s) => s.updateSlot);
  const clearPreview = useChatStore((s) => s.clearPreview);

  /** Attachment currently shown in the lightweight text preview dialog (pasted-text attachments only). */
  const [textPreviewAttachment, setTextPreviewAttachment] = useState<AttachmentRef | null>(null);

  const handleAttachmentPreview = useAttachmentPreview();

  const artifactActions = useArtifactActions(latestArtifactVersions);

  /** Folder, collection or connector chip: its details panel (nothing to preview). */
  const [containerDetails, setContainerDetails] = useState<KnowledgeHubApiResponse | null>(null);
  // The container the user opened last: an earlier, slower response, or one after the sidebar closed, is dropped.
  const containerRequestRef = useRef<string | null>(null);

  /** A node mentioned in, or scoped to, the question: files preview with details, containers show details. */
  const handleNodePreview = useCallback(
    async (node: { id: string; name: string; nodeType?: string; mimeType?: string | null; extension?: string | null }) => {
      if (!node.nodeType || node.nodeType === 'record') {
        void handleAttachmentPreview(
          {
            recordId: node.id,
            recordName: node.name,
            mimeType: node.mimeType ?? '',
            extension: node.extension ?? '',
            virtualRecordId: '',
          },
          { withDetails: true },
        );
        return;
      }
      containerRequestRef.current = node.id;
      try {
        // Files count towards "Total items", as in the All records details panel.
        const details = await KnowledgeHubApi.getNodeChildren(node.nodeType as NodeType, node.id, {
          limit: 1,
          onlyContainers: false,
          include: 'counts,permissions,breadcrumbs',
        });
        if (containerRequestRef.current === node.id) setContainerDetails(details);
      } catch {
        // The API client already showed the error.
      }
    },
    [handleAttachmentPreview],
  );

  const pendingAskUserQuestion = useChatStore((s) =>
    answerSlotId ? s.slots[answerSlotId]?.pendingAskUserQuestion ?? null : null
  );
  // A card typed past in the chat: its box folds when the reply's run ends, so this row follows the chat's runs.
  const repliedInChat = Boolean(persistedAskUserQuestion?.repliedInChat);
  const chatRunning = useChatStore((s) => {
    const slot = repliedInChat && answerSlotId ? s.slots[answerSlotId] : undefined;
    // Its run may go on where this page streams nothing.
    return Boolean(slot && (slot.isStreaming || slot.remoteRunInProgress || chatExtension.slot.runGoing(slot)));
  });

  const pendingApprovals = useChatStore((s) =>
    rowSlotId ? s.slots[rowSlotId]?.pendingApprovals : undefined
  );
  const durableRun = useChatStore((s) =>
    rowSlotId ? s.slots[rowSlotId]?.durableRun ?? null : null
  );
  const approvalAuthority = useDecisionAuthority(
    durableRun,
    isStreaming && (pendingApprovals?.some((approval) => approval.status === 'pending') ?? false),
    pendingApprovals?.some((approval) => approval.status === 'pending' && approvalAskRules.holds(approval.reason)) ?? false,
  );

  const askQuestionMatchesRow = askUserQuestionOwnsRow(
    pendingAskUserQuestion,
    citationMessageRowKey,
    messageId,
  );
  // CARDFAIL: an answer that could not be sent yet: the card keeps the person's choice and says why.
  const questionSendKeyOfRow =
    askQuestionMatchesRow && pendingAskUserQuestion ? questionSendKey(pendingAskUserQuestion.assistantMessageId) : null;
  const questionSend = useCardSend(questionSendKeyOfRow);
  const questionRetrying = questionSend?.phase === 'retrying' && pendingAskUserQuestion?.status === 'submitted';
  // A question the person moved past by sending a new message is skipped, not waiting (UXINT-5 D6). In a room only its
  // asker's own next question does that (`askCardWaits`): the room's newest answer may be someone else's.
  const questionPending =
    askQuestionMatchesRow &&
    (pendingAskUserQuestion?.status === 'pending' || questionRetrying) &&
    (ext.askCardWaits ?? isLastMessage);
  const interactionWaiting = useChatStore((s) =>
    rowSlotId ? s.slots[rowSlotId]?.interactionWaiting ?? null : null
  );
  const paused = isStreaming && interactionWaiting?.paused === true;
  const dashboardChatId = useChatStore((s) => (rowSlotId ? s.slots[rowSlotId]?.convId ?? undefined : undefined));
  const stopping = useChatStore((s) => (rowSlotId ? s.slots[rowSlotId]?.stopping === true : false));
  const queuedSteers = useChatStore((s) => (rowSlotId ? s.slots[rowSlotId]?.queuedSteers : undefined));
  const isOwner = useChatStore((s) => (rowSlotId ? s.slots[rowSlotId]?.isOwner : undefined));
  // Its run acts for whoever asked its question: they connect what it needs (the server lets nobody else).
  const runIsViewers = ext.askedByViewer ?? isOwner !== false;

  // If another message was expanded (or expansion was cleared), reset to 'answer'.
  // We only react when our localTab is non-answer — avoids unnecessary effects.
  const prevExpandedRef = useRef(activeExpandedMessageId);
  useEffect(() => {
    if (
      localTab !== 'answer' &&
      activeExpandedMessageId !== messageId &&
      activeExpandedMessageId !== prevExpandedRef.current
    ) {
      setLocalTab('answer');
    }
    prevExpandedRef.current = activeExpandedMessageId;
  }, [activeExpandedMessageId, localTab, messageId]);

  const tabIdBase = useId();
  // Also ensure we reset if the slot switches to a different conversation
  // (activeExpandedMessageId becomes null on slot evict/init).
  const activeTab = panelTakesTabs
    ? 'answer'
    : (activeExpandedMessageId === messageId || !messageId)
      ? localTab
      : 'answer';

  const setActiveTab = useCallback((tab: ResponseTab) => {
    setLocalTab(tab);
    if (!answerSlotId) return;
    if (tab === 'answer') {
      // Clear expansion only if we own it
      updateSlot(answerSlotId, { activeExpandedMessageId: null });
    } else {
      updateSlot(answerSlotId, { activeExpandedMessageId: messageId ?? null });
    }
  }, [answerSlotId, messageId, updateSlot]);

  const setInlineCitationKey = useInlineCitationPopoverStore((s) => s.setActiveKey);
  const prevLocalTabForCite = useRef<ResponseTab>('answer');
  useEffect(() => {
    if (prevLocalTabForCite.current === 'answer' && localTab !== 'answer') {
      setInlineCitationKey(null);
    }
    prevLocalTabForCite.current = localTab;
  }, [localTab, setInlineCitationKey]);

  // Merge streaming citations when streaming, fall back to metadata citations
  const storedCitationMaps = isStreaming && streamingCitationMaps
    ? streamingCitationMaps
    : citationMaps;
  // Use streaming content when streaming, otherwise use the final answer.
  // Apply structural repair to in-progress content only — the final message
  // from the server is always complete and must not be patched.
  // The answer's one citation rule (`citedAnswer`, the job reply's too) turns its
  // links into `[N]` chips with a source behind each: a page it links that no stored
  // citation covers (an engine's, repeated here) becomes a source of its own, and the
  // tabs, popover and copy read the same maps as the chips.
  // Memoized: these are whole-string regex passes, and `ChatResponse` can
  // re-render for reasons unrelated to content (tab switch, citation
  // arrival) — recomputing on every such render defeats the point of
  // memoizing further down the tree in `AnswerContent`.
  // A row that carries on after its question card holds the text an earlier run saved on it, which is not this
  // run's answer: while it runs, only what this run streams is shown.
  const resumesCardRow = isStreaming && Boolean(persistedAskUserQuestion || askQuestionMatchesRow);
  // Words show the moment they arrive; a sentence said before a tool call moves into the run's box when the call comes.
  const lastCitedRef = useRef<CitedAnswer | undefined>(undefined);
  const cited = useMemo(() => {
    const streamingNow = Boolean(isStreaming && streamingContent);
    const next = citedAnswer(
      streamingNow ? repairStreamingMarkdown(streamingContent) : resumesCardRow ? '' : answer,
      storedCitationMaps,
      { streaming: streamingNow, previous: lastCitedRef.current },
    );
    lastCitedRef.current = next;
    return next;
  }, [isStreaming, streamingContent, resumesCardRow, answer, storedCitationMaps]);
  const processedContent = cited.text;
  const effectiveCitationMaps = cited.citationMaps;
  // Read via ref (not a `useMemo` dep) by `wrappedCallbacks` below, so that
  // object stays referentially stable across citation-only updates.
  const effectiveCitationMapsRef = useRef(effectiveCitationMaps);
  effectiveCitationMapsRef.current = effectiveCitationMaps;

  // Markers are always stripped from the markdown; they become cards only in
  // a saved answer (see `MarkerSource`). While streaming, live cards come
  // solely from the backend's typed artifact events (`streamingArtifacts`),
  // never from the model's own text.
  const {
    text: displayContent,
    artifacts: persistedArtifacts,
    downloadTasks,
  } = useMemo(
    () => extractAnswerMarkers(processedContent, isStreaming ? 'streamed' : 'persisted'),
    [processedContent, isStreaming],
  );
  const EMPTY_ANSWER_FALLBACK =
    "I wasn't able to generate a response. Please try rephrasing.";
  // A question the run's rule refused showed no card (`isRefusedQuestion`).
  const hasAskToolPart = (isStreaming ? streamingParts : persistedParts)?.some(
    (part) => part.type === 'tool_call' && isAskUserQuestionTool(part.toolName) && !isRefusedQuestion(part),
  );
  const hasQuestionCard = Boolean(
    persistedAskUserQuestion || askQuestionMatchesRow || hasAskToolPart,
  );
  const visibleAnswer =
    hasQuestionCard && displayContent.trim() === EMPTY_ANSWER_FALLBACK
      ? ''
      : displayContent;
  const effectiveArtifacts: ChatArtifact[] = isStreaming
    ? streamingArtifacts ?? []
    : persistedArtifacts;
  const currentStatusMessage = currentStatusMessageProp;

  // Live transcript while streaming, persisted transcript after reload —
  // same components render either (see AgentActivityTimeline's docstring).
  // Falls back to nothing for messages saved before this feature shipped.
  const effectiveParts = isStreaming ? streamingParts : persistedParts;
  const cutShort = cutShortOf(truncatedBy, persistedParts);
  const sharedBudget = budgetScopeOf(cutShort, budgetScope, persistedParts);
  // WP-89: the run's settled outcome, worded here; an answer saved before it carries its own English words.
  const settledOutcome = runOutcomeOf(undefined, persistedParts);

  // Text being written that may yet be narration or the answer, before the run's first step or after one: drawn nowhere
  // until it is known which (see `holdsLiveText`). Arriving text clears the status, so the run says it is thinking
  // meanwhile: in the trail, or (no step yet) on the status line under the answer's place.
  const textHeld = useMemo(() => holdsLiveText(effectiveParts, isStreaming), [effectiveParts, isStreaming]);

  // A run stopped on this row's question waits on the person, not the model: no status line says it is still at work.
  // The saved row has none either, so the card under the trail stays where it is when that row takes over.
  // Nor, for anyone but its asker, a run that waits on its asker's card: they see only that it waits (UXINT-5), never
  // that it is at work. That includes the chat's owner watching a run someone the chat is shared with asked.
  const waitsOnOwner = isStreaming && !runIsViewers && (interactionWaiting?.count ?? 0) > 0;
  const streamingStatusToShow = questionPending || waitsOnOwner
    ? null
    : currentStatusMessage ?? (isStreaming && (!displayContent || textHeld) ? streamingFallbackStatus : null);

  // A multi-step (ReAct) response has at least one tool call, reasoning
  // block, or sub-agent delegation. The answer is never drawn in its trail:
  // text being written, before the first step or after one, waits
  // (`textHeld`) until it reads as the answer or the run ends. Text that
  // turns out to be narration (a tool call/reasoning block follows) is
  // settled into the timeline and cleared from the answer buffer in the same
  // update, so it is only ever drawn in one place.
  const multiStep = useMemo(() => hasMultiStepActivity(effectiveParts), [effectiveParts]);
  // A turn that ended waiting for approval; shown once the reply is settled.
  const toolApproval = useMemo(
    () => (isStreaming || ext.approvalCardAnswered ? null : findToolApproval(effectiveParts)),
    [effectiveParts, isStreaming, ext.approvalCardAnswered],
  );
  const approvalReceipts = useMemo(() => settledToolApprovals(effectiveParts), [effectiveParts]);
  // Someone else's card once it no longer waits, as the server says it stands.
  const approvalStub = useMemo(
    () => (isStreaming || ext.approvalCardAnswered ? null : findApprovalStub(effectiveParts)),
    [effectiveParts, isStreaming, ext.approvalCardAnswered],
  );
  // "Waiting for your approval…" closes a reply that stopped on a card. The card says it while it
  // waits; once answered, the reply carries on in this row, and until its new text streams in the
  // row still holds those words. They are never the answer.
  const stoppedOnCard = useMemo(() => hasApprovalCard(effectiveParts), [effectiveParts]);
  // ANSWER-CONTRACT-FU-2: the subject was not found; the chat words that above the answer, which then starts after
  // the English line saved for surfaces with no UI.
  const notFound = isStreaming ? null : notFoundOf(persistedParts, savedNotFound);
  const answerOwn = stoppedOnCard ? withoutWaitingLine(visibleAnswer) : visibleAnswer;
  // R32REPO-FU-1: what the run could not do is worded the same way, after the not-found line.
  const couldNotDo = isStreaming ? null : couldNotDoOf(persistedParts, savedLimits);
  const afterNotFound = notFound !== null ? withoutNotFoundLine(answerOwn, notFound) : answerOwn;
  const answerShown = couldNotDo !== null ? withoutLeadLine(afterNotFound, couldNotDo.line) : afterNotFound;
  // Regenerating could run an approved call again, or answer a card twice: the server refuses both.
  const ranApprovedCall = useMemo(
    () => hasApprovedCall(effectiveParts) || answeredToolApproval(effectiveParts),
    [effectiveParts],
  );
  // While the composer's Regenerate bar is open for the latest reply to a tapped answer, its card can
  // be answered again: the bar re-runs the reply with the answers it has, or with the ones picked here.
  // A typed reply, an expired card and a reply that ran an approved call regenerate as usual (the
  // server refuses changed answers for them).
  const regenTargetMessageId = useChatStore((s) => s.regenTargetMessageId);
  const regenAnswers = useChatStore((s) => s.regenAnswers);
  // Right after an answer the card is the live one (read-only once sent); after a reload it is the saved one.
  const liveAnsweredCard =
    askQuestionMatchesRow && pendingAskUserQuestion && pendingAskUserQuestion.status !== 'pending'
      ? pendingAskUserQuestion
      : null;
  const changeablePayload = liveAnsweredCard?.payload ?? persistedAskUserQuestion;
  const changeableAnswers = liveAnsweredCard?.answers ?? persistedAskUserQuestionAnswers ?? {};
  const canChangeAnswers = Boolean(
    !columnMode &&
    isLastMessage &&
      !isStreaming &&
      messageId &&
      answerSlotId &&
      ext.allowRegenerate &&
      canSend &&
      changeablePayload &&
      !changeablePayload.repliedInChat &&
      !isAskUserQuestionExpired(changeablePayload) &&
      !ranApprovedCall &&
      Object.keys(changeableAnswers).length > 0 &&
      (liveAnsweredCard || (persistedAskUserQuestion && !askQuestionMatchesRow)),
  );
  const changingAnswers = canChangeAnswers && regenTargetMessageId === messageId;
  const pickAnswers = (answers: Record<string, AskUserQuestionAnswer>) => {
    if (!messageId || !changeablePayload) return;
    useChatStore.getState().setRegenAnswers({
      messageId,
      payload: changeablePayload,
      message: buildResumeMessage(changeablePayload, answers),
      answers,
    });
  };
  const changeAnswersEditor = changeablePayload ? (
    <AskUserQuestionCard
      // Its own mount, so it opens at the first question rather than where the read-only card was.
      key="change-answers"
      payload={changeablePayload}
      initialAnswers={changeableAnswers}
      status="pending"
      initialStep={0}
      onAnswersChange={pickAnswers}
      onSubmit={(_message, answers) => {
        pickAnswers(answers);
        useCommandStore.getState().dispatch('runRegenerate');
      }}
    />
  ) : null;
  // During the re-run the card shows the answers it is running with, until the saved reply replaces it.
  const rerunAnswers = isStreaming && regenAnswers?.messageId === messageId ? regenAnswers : null;
  useEffect(() => {
    if (isStreaming || !messageId || useChatStore.getState().regenAnswers?.messageId !== messageId) return;
    if (useChatStore.getState().regenTargetMessageId === messageId) return;
    useChatStore.getState().setRegenAnswers(null);
  }, [isStreaming, messageId]);
  const rerunCard = rerunAnswers ? (
    <AskUserQuestionCard
      key="rerun"
      payload={rerunAnswers.payload}
      initialAnswers={rerunAnswers.answers}
      status="persisted"
    />
  ) : null;
  // Servers that refused for missing permission: signed in to again from the latest, settled reply.
  const signInServers = useMemo(
    () => (isStreaming || !isLastMessage ? [] : mcpSignInServers(effectiveParts)),
    [effectiveParts, isStreaming, isLastMessage],
  );
  // Drives both the activity card and the collapsible-summary wrapper
  // around a completed activity timeline — computed with the exact same
  // filtering the timeline itself applies, so it never disagrees with what
  // actually renders (e.g. a transcript containing only the isFinal part
  // and nothing else shows no card).
  const visibleActivityParts = useMemo(
    () => (effectiveParts ? getVisibleRootParts(effectiveParts, isStreaming) : []),
    [effectiveParts, isStreaming],
  );
  const hasVisibleActivity = visibleActivityParts.length > 0;
  // Kept while its parts are the same ones: the parts change with every flush of the answer being written.
  const earlierRef = useRef<MessagePart[]>([]);
  const earlier = useMemo(() => {
    const next = earlierReplies(effectiveParts ?? []);
    const last = earlierRef.current;
    if (next.length !== last.length || next.some((part, index) => part !== last[index])) earlierRef.current = next;
    return earlierRef.current;
  }, [effectiveParts]);
  // While the next answer streams, the streamed citations are that answer's: the row's own are the saved ones.
  const earlierMaps = isStreaming ? citationMaps : effectiveCitationMaps;
  const earlierCited = useMemo(() => citedEarlierReplies(earlier, earlierMaps), [earlier, earlierMaps]);
  const earlierAnswers = useMemo(() => [...earlierCited.values()], [earlierCited]);
  // BGUI-2: the turn's jobs are drawn once, after its steps (`TurnJobs`); the steps leave them out.
  const isJob = useIsJobPart();
  const jobParts = useMemo(() => visibleActivityParts.filter(isJob), [visibleActivityParts, isJob]);
  const jobAnchors = useMemo(() => new Set(jobParts.flatMap(partAnchors)), [jobParts]);
  const hasTrail = visibleActivityParts.length > jobParts.length;
  // BGUI-6: a job's file the answer's own file cards show is drawn once, there.
  const shownFiles = useMemo(
    () => new Set(effectiveArtifacts.flatMap((a) => [a.fileName, ...(a.recordId ? [a.recordId] : [])])),
    [effectiveArtifacts],
  );

  // UXINT-1/2: what the reply asks of the person, saved and live through one list, each at the row that raised
  // it, in the order the run asked; the first open one is the call to action, the rest wait their turn.
  const liveApprovals = isStreaming ? pendingApprovals : undefined;
  const approvalGroups = useMemo(
    () => groupApprovals(mergeApprovals(savedApprovals(effectiveParts), liveApprovals ?? [])),
    [effectiveParts, liveApprovals],
  );
  const heldAsks = useMemo(() => approvalGroups.flatMap((group) => group.items), [approvalGroups]);
  const rowOfAnchor = useMemo(() => {
    const rows = new Map<string, number>();
    visibleActivityParts.forEach((part, index) => {
      for (const id of partAnchors(part)) if (!rows.has(id)) rows.set(id, index);
    });
    return rows;
  }, [visibleActivityParts]);
  // A re-run with changed answers streams only the reply to them: its card shows the answers it runs with.
  const questionPayload =
    (askQuestionMatchesRow ? pendingAskUserQuestion?.payload : persistedAskUserQuestion) ?? rerunAnswers?.payload;
  const questionAnswers = useMemo(
    () => (askQuestionMatchesRow ? pendingAskUserQuestion?.answers : persistedAskUserQuestionAnswers) ?? {},
    [askQuestionMatchesRow, pendingAskUserQuestion?.answers, persistedAskUserQuestionAnswers],
  );
  const questionState: 'pending' | 'answered' | 'skipped' | null = !questionPayload
    ? null
    : rerunAnswers
      ? 'answered'
      : questionPending
      ? 'pending'
      : Object.keys(questionAnswers).length > 0 && pendingAskUserQuestion?.status !== 'skipped'
        ? 'answered'
        : !askQuestionMatchesRow && persistedAskUserQuestionAnswerWithheld
          ? 'answered'
          : 'skipped';
  // ANSWER-CONTRACT-FU-5: a question is not an answer. A row whose turn ended on its card (still open, skipped by a
  // new message, or replied to in the chat) shows no confidence; an answered card's row shows its answer's.
  const endedOnQuestion =
    questionState === 'pending' || questionState === 'skipped' || (questionState !== null && Boolean(questionPayload?.repliedInChat));
  const interactions = useMemo(() => {
    type Placed = PlacedInteraction & ({ kind: 'approval'; group: ApprovalGroup } | { kind: 'question' });
    const placed: Placed[] = approvalGroups.map((group) => ({
      kind: 'approval' as const,
      group,
      key: group.key,
      anchor: approvalAnchor(group.items[0]),
      open: isOpenGroup(group),
      seq: group.items[0].seq ?? Number.MAX_SAFE_INTEGER,
    }));
    if (questionState) {
      placed.push({ kind: 'question', key: 'question', anchor: questionAnchor(effectiveParts, questionPayload), open: questionState === 'pending', seq: -1 });
    }
    return orderInteractions(placed, (anchor) => rowOfAnchor.get(anchor));
  }, [approvalGroups, questionState, questionPayload, effectiveParts, rowOfAnchor]);
  // BGUI-4: a job's ask the card over the message box holds is answered there; the transcript keeps a pointer to it,
  // so it is not this reply's call to action and the root run's own ask stays answerable at its row.
  const floated = useFloatedAsks();
  const isFloated = (item: (typeof interactions)[number]): boolean => item.kind === 'approval' && floatsGroup(item.group, floated);
  const activeKey = activeInteractionKey(interactions.filter((item) => !isFloated(item)));
  const waitingCount = interactions.reduce(
    (sum, item) => sum + (!item.open ? 0 : item.kind === 'approval' ? openCalls(item.group) : 1),
    0,
  );
  // WP-64: one step waiting on a connect reads as a plain line in the steps' header, naming the service.
  const openConnects = interactions.flatMap((item) =>
    item.open && item.kind === 'approval' ? item.group.items.filter((card) => card.connect && card.status === 'pending') : [],
  );
  // WP-97: how long the oldest open card has waited, so a run held for hours says so.
  const waitingFrom = waitingSince(
    interactions.flatMap((item) => (item.open && item.kind === 'approval' ? item.group.items : [])),
  );
  const waitingLine =
    waitingCount === 1 && openConnects.length === 1 && openConnects[0].connect
      ? connectWaitingLine(t, openConnects[0].connect, runIsViewers)
      : undefined;
  const waitingAnchors = useMemo(
    () => new Set(interactions.flatMap((item) => (item.open && item.anchor !== null ? [item.anchor] : []))),
    [interactions],
  );
  // One "Files changed" block for an engine's workspace diffs and a loop run's run_code outputs alike (CTL-4).
  const changedFiles = useMemo(() => {
    const fromEngine = changedFilesFromEngine((effectiveParts ?? []).flatMap((part) => (part.type === 'engine_task' ? (part.frames ?? []) : [])));
    const covered = new Set(fromEngine.map((file) => file.artifactId));
    return [...fromEngine, ...changedFilesFromArtifacts(effectiveArtifacts).filter((file) => !covered.has(file.artifactId))];
  }, [effectiveParts, effectiveArtifacts]);
  const openChangedFile = useCallback(
    (file: ChangedFile) => {
      const artifact = effectiveArtifacts.find((candidate) => candidate.recordId === file.artifactId);
      if (artifact) void artifactActions.onPreview(artifact);
    },
    [effectiveArtifacts, artifactActions],
  );
  // A run is its asker's alone: its activity can name records nobody else may open. Someone else's answer, the latest
  // one included (which would otherwise take the run this tab followed, its own), opens none of it.
  const anyRun = useMessageRun(runId, isLastMessage, { answer: true, asked: ext.askedByViewer === true });
  const messageRun = runIsViewers ? anyRun : null;
  // ADR-MEM-03 D2: the latest answer asks what its turn kept; older ones show their own `remember` steps.
  // A collaborator who started this turn in someone else's conversation reads what it kept too (the route checks the actor).
  const anyOwnTurnRun = useMessageRun(runId, isLastMessage, { ownTurn: true, answer: true, asked: ext.askedByViewer === true });
  const ownTurnRun = runIsViewers ? anyOwnTurnRun : null;
  const turnMemories = useTurnMemories(ownTurnRun, isLastMessage && !isStreaming && ownTurnRun !== null);
  // C10.05: the live cost beside the elapsed time in the steps' header, while the run works.
  const liveCost = useLiveRunCost(messageRun, isStreaming);
  const plan = useChatStore((s) => (rowSlotId ? (s.slots[rowSlotId]?.plan ?? null) : null));
  // The slot holds the plan of the run it streamed last; it belongs to this answer only if that run wrote it.
  const savedPlan = useMemo(() => planFromParts(effectiveParts), [effectiveParts]);
  const messagePlan = (plan && messageRun && plan.runId === messageRun.runId ? plan : null) ?? savedPlan;
  const agentDisplayName = useChatStore((s) => s.agentContextDisplayName);
  const agentVersion = useRunAgentVersion(messageRun, !isStreaming);
  const viewActivity = messageRun && !unanswered ? (
    <Flex as="span" display="inline-flex" align="center" gap="2" wrap="nowrap">
      <RunVersionLabel agentName={agentDisplayName} version={agentVersion} />
      <ViewActivityButton run={messageRun} isMobile={isMobile} onClosePreview={clearPreview} />
    </Flex>
  ) : null;
  // The steps the box shows; a stopped reply with none says less.
  const shownStepCount = visibleActivityParts.length;

  // Wrap citation callbacks so that onPreview always receives this message's
  // citationMaps — the panel needs all citations for the previewed record.
  // `effectiveCitationMaps` is read via `effectiveCitationMapsRef` instead of
  // being a dependency here, so `wrappedCallbacks` keeps its identity across
  // citation-only updates — it flows down as a prop to every citation badge
  // (`answer-content.tsx`), whose `React.memo` compares `callbacks` by
  // reference. Without this, a new citation batch arriving mid-stream would
  // invalidate every badge on the page, not just the ones it actually affects.
  const wrappedCallbacks = useMemo<CitationCallbacks | undefined>(() => {
    if (!citationCallbacks) return undefined;
    return {
      ...citationCallbacks,
      onPreview: citationCallbacks.onPreview
        ? (citation) => citationCallbacks.onPreview!(citation, effectiveCitationMapsRef.current)
        : undefined,
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [citationCallbacks]);

  // Derive counts from citation maps
  const sourcesCount = effectiveCitationMaps.sourcesOrder.length;
  const citationCount = Object.keys(effectiveCitationMaps.citationsOrder).length;
  const connectors = useMemo(() => sourceConnectors(effectiveCitationMaps), [effectiveCitationMaps]);
  // The answer's way into the column, first on its row: on its Sources tab when the answer drew on something; with no
  // sources, a finished stored answer still opens the column, for its Context and Outputs (as in a group chat). An
  // extension that sets its own actions (even none) keeps them.
  const leadingActions =
    ext.leadingActions !== undefined
      ? ext.leadingActions
      : panelTakesTabs && answerSlotId && rowId && (connectors.length > 0 || (!isStreaming && Boolean(messageId)))
        ? <SourcesButton slotId={answerSlotId} connectors={connectors} answerKey={rowId} />
        : undefined;

  const decide = useCallback(
    (
      item: Parameters<typeof decideApproval>[1],
      decision: Parameters<typeof decideApproval>[2],
      scope?: Parameters<typeof decideApproval>[3],
      reason?: string,
    ) => {
      const sid = rowSlotId;
      if (sid) void decideApproval(sid, item, decision, scope ?? 'once', reason);
    },
    [rowSlotId],
  );
  const decideEdited = useCallback(
    (item: Parameters<typeof decideApproval>[1], edits: Record<string, unknown>) => {
      const sid = rowSlotId;
      if (sid) void decideApproval(sid, item, 'approved', 'once', undefined, edits);
    },
    [rowSlotId],
  );
  const decideAll = useCallback(
    (
      items: Parameters<typeof decideApprovals>[1],
      decision: Parameters<typeof decideApprovals>[2],
      scope?: Parameters<typeof decideApprovals>[3],
      reason?: string,
    ) => {
      const sid = rowSlotId;
      if (sid) void decideApprovals(sid, items, decision, scope ?? 'once', reason);
    },
    [rowSlotId],
  );

  const renderQuestion = (state: InteractionState) => {
    if (!questionPayload) return null;
    if (rerunCard) return rerunCard;
    if (changingAnswers) return changeAnswersEditor;
    if (questionState !== 'pending' && questionPayload.repliedInChat) {
      return <InteractionReceipt tone="muted" status="replied" text={ext.repliedByOther ?? t('askUserQuestion.repliedInChat')} />;
    }
    if (questionState === 'skipped') {
      return <InteractionReceipt tone="muted" status="skipped" text={t('interaction.receipt.skipped')} />;
    }
    if (questionState === 'answered' && !rerunAnswers && persistedAskUserQuestionAnswerWithheld && Object.keys(questionAnswers).length === 0) {
      // Answered by someone whose picks this reader may not read: who answered, never what.
      return <InteractionReceipt tone="ok" status="answered" text={ext.answeredByOther ?? t('interaction.receipt.answeredWithheld')} />;
    }
    if (questionState === 'answered') {
      const answer = answerSummary(
        questionPayload, questionAnswers, t('askUserQuestion.somethingElse'), t('askUserQuestion.noPreference'),
        cardWords(questionPayload, t).label,
      );
      return <InteractionReceipt tone="ok" status="answered" text={t('interaction.receipt.answered', { answer })} />;
    }
    if (state === 'queued') {
      const first = questionPayload.questions[0]?.question;
      return <QueuedInteraction title={first !== undefined ? cardWords(questionPayload, t).question(first) : t('askUserQuestion.quickQuestionSingular')} />;
    }
    return (
      <Flex direction="column" gap="2">
      <AskUserQuestionCard
        // An answer sent meanwhile on another page: it opens on that one, as after a reload.
        key={JSON.stringify(pendingAskUserQuestion?.sentAnswers)}
        payload={questionPayload}
        initialAnswers={questionAnswers}
        status="pending"
        sending={questionRetrying}
        active={state === 'active' && !questionRetrying}
        sentAnswers={pendingAskUserQuestion?.sentAnswers}
        readOnlyFor={ext.askCardReadOnlyFor}
        submitHeld={ext.askCardSubmitHeld}
        onAnswersChange={(nextAnswers) => {
          const sid = rowSlotId;
          const p = sid ? useChatStore.getState().slots[sid]?.pendingAskUserQuestion : null;
          if (!sid || !p) return;
          useChatStore.getState().updateSlot(sid, {
            pendingAskUserQuestion: { ...p, answers: nextAnswers },
          });
        }}
        onSubmit={(message, nextAnswers) => {
          if (rowSlotId) void answerQuestionCard(rowSlotId, message, nextAnswers, ext.decorateResumeRequest);
        }}
      />
      <CardSendNotice sendKey={questionSendKeyOfRow} refusalText={(code, message) => admissionRefusalText(code ?? 'FAILED', null, message)} />
      </Flex>
    );
  };

  // Sending again cannot lift a refusal only an admin can: the card's text says who to ask.
  const canRetry = isLastMessage && onRetry !== undefined && ext.allowRegenerate && !ranApprovedCall && !cannotRun(streamError);
  // A failed regenerate's own New chat or Reload takes the place of its Try again, as for a failed answer.
  const regenError = regenFailure?.streamError;
  const regenStep = regenError?.source ? notARetry(oneClickStep(regenError.source, regenError.code)) : false;
  const regenRetry =
    isLastMessage && !columnMode && ext.allowRegenerate && !regenStep && !cannotRun(regenError) ? regenFailure?.retry : undefined;
  // While its question card is open again, Submit is what sends the answer: no Try again beside it.
  const questionWaits =
    questionPending && !(pendingAskUserQuestion && isAskUserQuestionExpired(pendingAskUserQuestion.payload));
  // Only the newest answer can be redone in its place: an older failed one of the viewer's is asked again as a new message.
  const canAskAgain = !isLastMessage && !columnMode && ext.allowRegenerate && !cannotRun(streamError);
  const retry = async () => {
    if (checkingSources) return;
    const slotId = answerSlotIdNow(scopedSlotId);
    let slot = slotId ? useChatStore.getState().slots[slotId] : undefined;
    // The newest answer the server stored as stopped or failed is asked again in its place, as Regenerate does: the
    // question shows once, for everyone, and the new answer takes the old one's place. A failure only this tab holds
    // (not stored, or not read back yet) is asked anew.
    const stored =
      status === 'stopped'
        ? messageId
        : rowId && slot?.rawMessages?.some((m) => m._id === rowId && m.messageType === 'error')
          ? rowId
          : undefined;
    if (canRetry && stored) {
      useCommandStore.getState().dispatch('showRegenBar', {
        messageId: stored,
        text: question,
        appliedFilters,
        ...(scopedSlotId ? { slotId: scopedSlotId } : {}),
      });
      return;
    }
    // Nothing the question can be asked in: said before its failed copy goes.
    let state = useChatStore.getState();
    if (slotId && isPlainChat(state, slotId)) {
      const asked = appliedFilters && hasAnyFilter(appliedFilters) ? appliedFilters : state.settings.filters;
      if (state.settings.queryMode !== 'web-search' && nothingOpenIn(asked, state.collectionMetaCache)) {
        setCheckingSources(true);
        const here = await askedAgainHere(asked, slotId);
        setCheckingSources(false);
        if (!here) return;
        state = useChatStore.getState();
        slot = state.slots[slotId];
      }
      if (appliedFilters && hasAnyFilter(appliedFilters)) {
        if (!openTurnScope(appliedFilters)) return;
      } else if (picksAreClosed(state)) {
        sayNothingOpen('picked');
        return;
      }
    }
    // A turn with every project source off is sent again with its own empty scope, whatever the picker holds now.
    onRetry?.({
      question,
      attachments,
      collections,
      appliedFilters,
      ...(allProjectSourcesOff(slot, appliedFilters) ? { exactScope: true } : {}),
      // The failed copy gives way to the question once it goes (`runtime`): a send that is refused leaves it.
      ...(slot && rowId && withoutFailedTurn(slot.messages, rowId) ? { failedReply: rowId } : {}),
    });
  };

  const anchoredInteractions = new Map<string, React.ReactNode[]>();
  const looseInteractions: React.ReactNode[] = [];
  const leadingInteractions: React.ReactNode[] = [];
  for (const item of interactions) {
    const state: InteractionState = !item.open ? 'done' : item.key === activeKey ? 'active' : 'queued';
    const node = (
      <Box key={item.key} data-testid="interaction" data-interaction-key={item.key} data-state={state}>
        {item.kind === 'question' ? (
          renderQuestion(state)
        ) : isFloated(item) ? (
          <FloatedAskPointer askKey={pointerKey(item.group) ?? item.key} />
        ) : (
          <ApprovalInteraction
            group={item.group}
            state={state}
            onDecide={decide}
            onDecideAll={decideAll}
            onApproveEdited={decideEdited}
            authority={approvalAuthority}
            conversationChoice
            subAgent={item.group.items[0].childRunId !== undefined}
            paused={paused}
            isOwner={runIsViewers}
          />
        )}
      </Box>
    );
    if (item.anchor !== null && rowOfAnchor.has(item.anchor)) {
      anchoredInteractions.set(item.anchor, [...(anchoredInteractions.get(item.anchor) ?? []), node]);
    } else if (item.kind === 'question' && rerunAnswers) {
      // A re-run with changed answers streams only the work after them, so its card leads that work.
      leadingInteractions.push(node);
    } else looseInteractions.push(node);
  }
  // UXINT-5: someone the conversation is shared with sees that the run waits on its owner, never what for. Not the
  // asker of the run: the cards it waits on are their own.
  if (isStreaming && !runIsViewers && isOwner === false && waitingCount === 0 && (interactionWaiting?.count ?? 0) > 0) {
    looseInteractions.push(
      <Box key="waiting-owner" data-testid="interaction-waiting-owner">
        <InteractionReceipt tone="muted" status="waiting" text={t('interaction.waitingForOwner', { count: interactionWaiting?.count ?? 0 })} />
      </Box>,
    );
  }
  // UXINT-5: a message sent to the running task shows at once, queued, until the run reads it (`user_input`).
  const read = new Set((effectiveParts ?? []).filter((part) => part.type === 'user_input').map((part) => part.messageSeq));
  for (const steer of (isStreaming ? queuedSteers : undefined) ?? []) {
    if (read.has(steer.messageSeq)) continue;
    looseInteractions.push(
      <SteeringMessage
        key={`steer-${steer.messageSeq}`}
        part={{ type: 'user_input', content: steer.text }}
        queuedNote={t(waitingCount > 0 ? 'interaction.steerQueuedWaiting' : 'interaction.steerQueued')}
      />,
    );
  }
  // A job's asks are drawn on its card, after the steps: only the others keep the steps open for themselves.
  const trailInteractions = interactions.filter((item) => item.anchor === null || !jobAnchors.has(item.anchor));
  // While the run waits on this row's question, a box with no step is not drawn: the saved row draws none either.
  const showTimeline =
    effectiveParts !== undefined &&
    (hasTrail ||
      (isStreaming && multiStep && !questionPending) ||
      (messagePlan?.steps.length ?? 0) >= 2 ||
      trailInteractions.length > 0);
  // How sure the model is of its answer, whenever it gave a level, whether or not it read sources. The badge tops the
  // answer text, under the steps and the cards, so a run with no answer text yet shows none, and a turn that ended on
  // its question shows none. The level comes with the saved answer: while the answer streams the badge's place is kept,
  // so its appearing moves nothing. Should the answer end without one (a stop, a model that gave none), the place
  // closes as the steps fold, with the same motion, and the answer under it is held where the reader has it.
  const [keptLevelPlace, setKeptLevelPlace] = useState(false);
  if (isStreaming && answerShown && !textHeld && !keptLevelPlace) setKeptLevelPlace(true);
  const levelShown = !isStreaming && Boolean(confidence) && !endedOnQuestion;
  const levelPlaceCloses = keptLevelPlace && !isStreaming && !levelShown && !ext.hideConfidence && !ext.confidenceNote;
  const levelBadge = ext.hideConfidence
    ? null
    : levelShown && confidence
      ? <ConfidenceIndicator confidence={confidence} marginBottom="0" />
      : isStreaming || keptLevelPlace
        ? <ConfidenceIndicator confidence="High" marginBottom="0" placeholder />
        : null;
  // An extension's note on the answer goes beside the level, after a dot, or alone in its place: once the answer is
  // done, the place kept for a level that never came goes, and while it streams the dot keeps its place unseen.
  const noteBadge = isStreaming || levelShown ? levelBadge : null;
  const levelLine = ext.confidenceNote ? (
    <Flex align="center" gap="2" wrap="wrap">
      {noteBadge}
      {noteBadge && (
        <Text
          size="1"
          aria-hidden="true"
          style={{ color: 'var(--text-secondary)', visibility: levelShown ? undefined : 'hidden' }}
        >
          ·
        </Text>
      )}
      {ext.confidenceNote}
    </Flex>
  ) : (
    levelBadge
  );
  // One element from the first streamed word to the end, so the badge taking its place is the same node.
  const confidenceBadge = levelLine && (
    <div className="level-slot" data-open={!levelPlaceCloses}>
      <div>
        <div style={{ paddingBottom: 'var(--space-2)' }}>{levelLine}</div>
      </div>
    </div>
  );
  // Before paint, as the steps' fold does: the scroll box around the answer holds it still while the place closes.
  useLayoutEffect(() => {
    if (levelPlaceCloses) shellRef.current?.dispatchEvent(new Event(TRAIL_FOLD_EVENT, { bubbles: true }));
  }, [levelPlaceCloses]);

  const renderTabContent = (opts?: { padding?: string; flush?: boolean; leadTight?: boolean }) => {
    // 24px under the question or the tabs, as a margin so it merges with the question's own and with the first
    // block's (a status line, a heading): the first line lands in one place, with steps or without, live or done.
    // On a wide row, 16 straight under the question. `flush` (a room's row with no tabs over it) adds none: the
    // question's or the agent line's own gap is the whole of it. No bottom spacing: the last block's own margin and the actions'
    // 24px collapse into one gap. A host that draws the answer elsewhere (the answer panel) passes its own padding.
    const spacing: React.CSSProperties = opts?.padding
      ? { padding: opts.padding }
      : { marginTop: opts?.flush ? 0 : wideRow ? 'var(--space-4)' : 'var(--space-5)' };
    const answerContent = (
      <AnswerContent
        content={answerShown}
        citationMaps={effectiveCitationMaps}
        citationCallbacks={wrappedCallbacks}
        isStreaming={isStreaming}
      />
    );
    // Above the last answer, or above the notice that it failed: these are finished.
    const earlierAnswers = earlier.length > 0 && (
      <Flex direction="column" gap="3" mb="4" data-testid="earlier-replies">
        {earlier.map((part, index) =>
          part.type === 'user_input' ? (
            <SteeringMessage key={`input-${part.messageSeq ?? index}`} part={part} />
          ) : (
            <EarlierAnswer
              key={`reply-${index}`}
              cited={earlierCited.get(index)}
              hidden={part.answerHidden?.reason}
              citationCallbacks={citationCallbacks}
              rowKey={citationMessageRowKey ? `${citationMessageRowKey}::reply-${index}` : null}
            />
          ),
        )}
      </Flex>
    );
    switch (activeTab) {
      case 'answer':
        if (answerFailed) {
          // A typed error whose next step is not a retry (the conversation was deleted: New chat; reload) offers that step in
          // the card's place: sending the same question again would be refused again. A retry is the card's own Try again.
          // The model stopped mid-answer: what it had shown stays, with the code's notice under it.
          const cutOffNotice = isCutOffAnswer(streamError?.code) && answer.trim() ? answerErrorText(streamError?.code) : null;
          return (
            <Box style={spacing}>
              {earlierAnswers}
              {cutOffNotice !== null && <Box mb="3" data-testid="answer-cut-off">{answerContent}</Box>}
              <AnswerFailed
                message={regenFailure?.text ?? cutOffNotice ?? answer}
                onRetry={regenFailure ? regenRetry : stepIsNotARetry ? undefined : canRetry ? retry : canAskAgain ? askAgain : undefined}
                askAgain={!stepIsNotARetry && !canRetry && canAskAgain}
                retryDisabled={checkingSources}
              />
              {(regenFailure ? regenStep : stepIsNotARetry) && isLastMessage && !blockedTools && (
                <ErrorNextStep error={regenFailure ? regenError : streamError} question={question} />
              )}
            </Box>
          );
        }
        return (
          <Box style={spacing} className={opts?.flush ? 'answer-lead-flush' : opts?.leadTight ? 'answer-lead-tight' : undefined}>
            {/* Agent activity timeline — thinking / tool calls / sub-agents,
                streamed live or rendered from the persisted transcript.
                While streaming, the live status ("Thinking...", "Using
                Jira Search...") renders as the LAST timeline entry instead
                of a disconnected element below the answer — see
                AgentActivityTimeline's `currentStatus` prop. Once narration
                or the answer starts (or the response is complete), wrap in
                CollapsibleActivitySection so the user can collapse the
                trace if they want — never auto-collapsed while live.
                Gated on visible parts (not raw part count) — a
                completed simple response's `effectiveParts` is just the one
                `isFinal` text part, which the timeline itself filters out.
                `isStreaming && multiStep` is OR'd in so the timeline stays
                reachable while a multi-step run is active but hasn't
                produced a visible part yet. Shown on ask_user_question
                rows too — the card is the question UI, not a reason to
                hide the tools that ran before it. */}
            <ContextCompactedRow parts={effectiveParts} run={messageRun} />
            <RunNotices parts={effectiveParts} />
            {leadingInteractions.length > 0 ? <Box mb="3">{leadingInteractions}</Box> : null}
            {showTimeline && effectiveParts && (
              <AskedPerson.Provider value={ext.askedName ?? null}>
                <CollapsibleActivitySection
                  parts={effectiveParts}
                  isStreaming={isStreaming}
                  plan={messagePlan}
                  trailing={viewActivity}
                  startedAt={createdAt}
                  files={changedFiles}
                  waiting={waitingCount}
                  waitingLine={waitingLine}
                  waitingSince={waitingFrom}
                  replied={repliedInChat}
                  chatRunning={chatRunning}
                  paused={paused}
                  defaultOpen={approvalGroups.some((group) => decidedRuns.has(group.items[0].runId ?? ''))}
                  cost={liveCost}
                >
                  <AgentActivityTimeline
                    parts={effectiveParts}
                    liftJobs
                    isStreaming={isStreaming}
                    // non-multiStep: null prevents duplicate status with StatusMessageComponent below
                    currentStatus={multiStep && !paused ? streamingStatusToShow : null}
                    citationMaps={effectiveCitationMaps}
                    citationCallbacks={wrappedCallbacks}
                    plan={messagePlan}
                    anchored={anchoredInteractions}
                    waiting={waitingAnchors}
                    heldAsks={heldAsks}
                    unanchored={looseInteractions.length > 0 ? looseInteractions : null}
                    repliedByOther={ext.repliedByOther}
                  />
                  <FilesChanged files={changedFiles} onOpen={openChangedFile} />
                  {!isStreaming ? <RunSummary run={messageRun} /> : null}
                  {!isStreaming ? <OutsideAccess run={messageRun} /> : null}
                </CollapsibleActivitySection>
              </AskedPerson.Provider>
            )}
            <TurnJobs
              jobs={jobParts}
              anchored={anchoredInteractions}
              waiting={waitingAnchors}
              citationMaps={effectiveCitationMaps}
              citationCallbacks={wrappedCallbacks}
              shownFiles={shownFiles}
            />
            {/* An answer with no steps to fold still offers its run's detail (an engine run's commands). */}
            {!isStreaming && !showTimeline && viewActivity}
            {!isStreaming && messageRun ? <RunCommandActions question={question} answer={answer} run={messageRun} /> : null}
            {!isStreaming && isLastMessage && messageRun ? <CloneUnavailableCards run={messageRun} /> : null}

            {/* Separator marking the handoff from "here's the work" to
                "here's the answer" — only when there's activity actually
                visible above (not just a lone isFinal part that the
                timeline itself filtered out) and content to show below
                (answer text or the ask_user_question card). */}
            {hasVisibleActivity && (answerShown || earlier.length > 0 || toolApproval || approvalReceipts.length > 0) && (
              <Box
                className="agent-activity-enter"
                style={{
                  borderTop: '1px solid var(--slate-4)',
                  marginTop: 'var(--space-1)',
                  marginBottom: 'var(--space-3)',
                }}
              />
            )}

            {/* No timeline to anchor on (a message saved before parts were kept, or a shared viewer's run, whose steps
                are the asker's): the interactions in order, and the line that the run waits on its owner. */}
            {!showTimeline && (interactions.length > 0 || waitsOnOwner) ? (
              <Box mb="3">
                {[...anchoredInteractions.entries()].flatMap(([anchor, nodes]) => (jobAnchors.has(anchor) ? [] : nodes)).concat(looseInteractions)}
              </Box>
            ) : null}

            {earlierAnswers}

            {ext.answerExtras}

            {/* A reply stopped on tools that aren't connected shows how to connect them instead. */}
            {blockedTools && (ext.toolsConnectReadOnlyFor ? (
              <UnavailableToolsNotice
                items={blockedTools.items}
                question={question}
                readOnlyFor={ext.toolsConnectReadOnlyFor}
              />
            ) : (
              <ConnectToolsCard
                items={blockedTools.items}
                agentId={blockedTools.agentId}
                serviceAccount={blockedTools.serviceAccount}
                question={question}
                blocked
                testId={blockedTools.items.every((item) => item.kind === 'mcp') ? 'mcp-connect-required' : undefined}
              />
            ))}

            {/* Continuation / final answer — after the box, so the turn reads
                its work and questions, then the answer. Hidden while a card
                is still waiting for answers. */}
            {approvalReceipts.length > 0 && (
              <Box mb="3">
                <ToolApprovalReceipts items={approvalReceipts} />
              </Box>
            )}

            {notFound !== null && !questionPending && !blockedTools && (
              <Box mt={persistedAskUserQuestion || askQuestionMatchesRow ? '4' : undefined}>
                <NotFoundNotice fact={notFound} />
              </Box>
            )}

            {couldNotDo !== null && !questionPending && !blockedTools && (
              <Box mt={notFound === null && (persistedAskUserQuestion || askQuestionMatchesRow) ? '4' : undefined}>
                <CouldNotDoNotice fact={couldNotDo} />
              </Box>
            )}

            {answerShown && !textHeld && !questionPending && !blockedTools && (
              <Box
                data-testid="chat-answer"
                style={{
                  // 24px above the badge, as a margin that merges with the one above it; 16px under a question card.
                  marginTop: confidenceBadge && !levelPlaceCloses
                    ? 'var(--answer-lead-gap, var(--space-5))'
                    : persistedAskUserQuestion || askQuestionMatchesRow
                      ? 'var(--space-4)'
                      : 0,
                  // The badge's place closing eases this to the answer's own spacing, with the fold.
                  transition: keptLevelPlace ? 'margin-top calc(var(--motion-page) * 0.9375) var(--motion-ease)' : undefined,
                }}
              >
                {confidenceBadge}
                {ext.ownSelectionBar ? (
                  answerContent
                ) : (
                  <QuoteSelectionLayer enabled={!isStreaming} canQuote={isChatOwner && canSend}>
                    {answerContent}
                  </QuoteSelectionLayer>
                )}
              </Box>
            )}

            {/* G-05: whether the answer's checks passed, under it; it opens to every check. */}
            {!isStreaming && answerShown ? <VerificationPanel parts={effectiveParts} /> : null}

            {!isStreaming && searchDegraded && <SearchDegradedNote />}
            {!isStreaming && <LimitedSourcesNote />}
            {!isStreaming && <AccessNotices notices={accessNotices} />}

            {/* UX-06: a typed error's one-click next step, under its words; only the newest reply offers it. */}
            {!isStreaming && isLastMessage && !blockedTools && (
              <ErrorNextStep error={streamError} question={question} />
            )}

            {/* The answer needed tools the asker hasn't connected (its run called their stubs): offer to connect them once it is done. */}
            {!isStreaming && !answerFailed && !blockedTools && answerShown && unavailableTools && unavailableTools.length > 0 && (
              <UnavailableToolsNotice
                items={unavailableTools}
                question={question}
                readOnlyFor={ext.toolsConnectReadOnlyFor}
              />
            )}

            {/* After an answered question the reply carries on in this row and can stop on an
                approval: its card shows under the question. Only an unanswered question comes first. */}
            {toolApproval && !questionPending && (
              <Box mt="3">
                <ToolApprovalCard
                  key={toolApproval.approvalId}
                  approval={toolApproval}
                  isLatest={ext.approvalCardWaits ?? isLastMessage}
                  closedAt={ext.approvalCardClosedAt}
                  rowId={rowId}
                  readOnlyFor={ext.approvalCardReadOnlyFor}
                  held={ext.approvalCardHeld}
                />
              </Box>
            )}
            {!toolApproval && approvalStub && !questionPending && (
              <Box mt="3">
                <ToolApprovalStubNotice
                  status={approvalStub.status}
                  name={ext.approvalCardReadOnlyFor?.name ?? null}
                  approval={approvalStub.details}
                  closedAt={ext.approvalCardClosedAt}
                />
              </Box>
            )}

            {signInServers.length > 0 && (
              <Box mt="3">
                <McpSignInCard servers={signInServers} />
              </Box>
            )}

            {/* WP-89: the run's outcome in the reader's language, with the action that fits; it may be the whole
                answer (a file the run did not write). */}
            {!isStreaming && settledOutcome !== null && !questionPending && (
              <OutcomeNotice outcome={settledOutcome} budgetScope={sharedBudget} actionable={isLastMessage} />
            )}
            {/* BUDGETEND: a limit cut the run's work short; the answer is what it gathered. An answer saved with the
                outcome's English words already says so. */}
            {!isStreaming && settledOutcome === null && cutShort !== null && answerShown && !questionPending &&
              !hasLegacyOutcomeWords(answerShown) && <CutShortNotice reason={cutShort} budgetScope={sharedBudget} />}

            {/* A response cut short by Stop says so in the answer's place: what is
                kept, and Try again where a retry is allowed. Only once settled.
                While its card is open again, Submit is what sends the answer again. */}
            {showsStoppedMarker({
              status,
              isStreaming,
              hasQuestionCard,
              hasAnswerText: visibleAnswer.trim() !== '',
              repliedInChat: Boolean(persistedAskUserQuestion?.repliedInChat),
              answerStopped: stoppedOnCardAnswer({
                rowId,
                messageId,
                pending: askQuestionMatchesRow ? pendingAskUserQuestion : null,
                parts: effectiveParts,
                payload: persistedAskUserQuestion,
                answers: persistedAskUserQuestionAnswers,
              }),
            }) && (
              <Box style={{ marginTop: answerShown.trim() ? 'var(--space-2)' : 0 }}>
                <RunErrorCard
                  tone="neutral"
                  icon="stop_circle"
                  testId="chat-stopped-card"
                  title={ext.stoppedByOther?.title ?? t('chat.runError.stoppedTitle')}
                  body={
                    shownStepCount > 0
                      ? t('chat.runError.stoppedBody')
                      : answerShown.trim()
                        ? (ext.stoppedByOther?.partialBody ?? t('chat.runError.stoppedBodyPartial'))
                        : undefined
                  }
                  retryLabel={t('chat.answerFailedRetry')}
                  onRetry={canRetry && !questionWaits && !regenFailure ? retry : undefined}
                />
              </Box>
            )}

            {regenFailure && (
              <Box mt="3">
                <AnswerFailed message={regenFailure.text} onRetry={regenRetry} />
                {regenStep && <ErrorNextStep error={regenError} question={question} />}
              </Box>
            )}

            {/* "Currently doing X…" status for SIMPLE (non-multi-step)
                responses only — multi-step responses show the same status
                as the last timeline entry instead (see above), rendered
                LAST there for the same "tracks the bottom of the growing
                message" reason this one is placed last here. */}
            {isStreaming && streamingStatusToShow && !multiStep && (
              <StatusMessageComponent status={streamingStatusToShow} />
            )}
            {/* Only for who can stop it, and not while the run waits on a person. */}
            {isStreaming && streamingStatusToShow && !paused && !stopping && waitingCount === 0 && runIsViewers && (
              <SlowAnswerNote content={streamingContent} parts={streamingParts} status={streamingStatusToShow} />
            )}

            {/* Legacy download buttons */}
            {downloadTasks.length > 0 && !questionPending && (
              <DownloadTasks tasks={downloadTasks} />
            )}

            <DashboardCards parts={effectiveParts} own={runIsViewers} latest={isLastMessage} writing={isStreaming === true} conversationId={dashboardChatId} messageId={messageId} />

            <MemoryChip parts={effectiveParts} turn={turnMemories} />

            {/* Artifacts generated by sandbox tools */}
            {effectiveArtifacts.length > 0 && !questionPending && (
              <ArtifactsPanel
                artifacts={effectiveArtifacts}
                latestArtifactVersions={latestArtifactVersions}
                onPreview={artifactActions.onPreview}
                onViewSource={artifactActions.onViewSource}
              />
            )}
          </Box>
        );
      case 'sources':
        return (
          <SourcesTab
            citationMaps={effectiveCitationMaps}
            callbacks={wrappedCallbacks}
          />
        );
      case 'citation':
        return (
          <CitationsTab
            citationMaps={effectiveCitationMaps}
            callbacks={wrappedCallbacks}
          />
        );
      default:
        return null;
    }
  };

  // Mirrors the backend's regenerate rules: only the newest question, and not
  // one that ran an approved action or is itself an approval answer. A turn that went
  // through a question card can be edited once its card is answered (the whole turn is
  // asked again), never while the card is still waiting.
  const rowHasCard = askQuestionMatchesRow || Boolean(persistedAskUserQuestion);
  const cardAnswered = Object.keys(persistedAskUserQuestionAnswers ?? {}).length > 0;
  // Someone a chat was shared with reads it; the server only lets its owner edit or quote, unless the extension decides.
  const isChatOwner = useChatStore((st) =>
    answerSlotId ? st.slots[answerSlotId]?.isOwner !== false : true,
  );
  // Ask again re-asks the owner's own question with what they can open now: only where it can run, and only for
  // an answer hidden from its asker; someone else's answer, or a check that could not run, has nothing to re-ask.
  // `deleted` comes on another person's answer too, so there it must be known to be the viewer's own.
  const chatIsViewers = useChatStore((st) => (answerSlotId ? st.slots[answerSlotId]?.isOwner === true : false));
  const offersAskAgain =
    isChatOwner &&
    !columnMode &&
    (answerHidden?.reason === 'no_longer_accessible' || (answerHidden?.reason === 'deleted' && (ext.askedByViewer ?? chatIsViewers)));
  const canEditQuestion =
    (ext.allowEditQuery ?? isChatOwner) &&
    isLastMessage &&
    !questionPending &&
    (!rowHasCard || cardAnswered) &&
    !ranApprovedCall &&
    !stepIsNotARetry &&
    !question.trimStart().startsWith('Tool approval:');

  const handleEditQuery = useCallback(() => {
    if (!messageId || isStreaming) return;
    useCommandStore.getState().dispatch('showEditQuery', {
      messageId,
      text: question,
      appliedFilters,
      attachments,
      ...(scopedSlotId ? { slotId: scopedSlotId } : {}),
    });
  }, [messageId, question, isStreaming, appliedFilters, attachments, scopedSlotId]);

  // While this row's question card waits for an answer, read aloud and copy the
  // question and its options. Once answered, the reply written after it is the content.
  const speakContent = questionPending && pendingAskUserQuestion
    ? buildQuestionCardReadAloudText(pendingAskUserQuestion?.payload, cardWords(pendingAskUserQuestion?.payload, t))
    : visibleAnswer;

  const appliedNodes = mentionedNodes(appliedFilters);

  // With the right column beside the chat, its Context tab lists the question's sources, so none sit under it.
  const hasAppliedChips = hasAnyFilter(appliedFilters) || hasComposerApplied(appliedFilters);
  const filterChips = !panelTakesTabs && (hasAppliedChips || Boolean(filterExtras));
  const showFilterChips = ext.showAppliedFilters !== false && filterChips;
  const chipsUnderQuestion = showFilterChips || Boolean(attachments?.length);
  // A room row's note drawn between its question and its answer: a shared answer's line about its steps and sources.
  const noteUnderQuestion = Boolean(ext.headline && ext.beforeTabs && !unanswered);
  const filtersAndAttachments = (
    <>
      {/* Applied filter chips — shown when connector/KB filters were scoped on this query */}
      {showFilterChips && !filterExtras && appliedFilters && (
        <Box style={{ marginBottom: 'var(--space-3)' }}>
          <AppliedFilters appliedFilters={appliedFilters} onOpenNode={handleNodePreview} />
        </Box>
      )}
      {showFilterChips && filterExtras && (
        <Flex direction="column" gap="2" style={{ marginBottom: 'var(--space-3)' }}>
          {appliedFilters && hasAppliedChips && (
            <AppliedFilters appliedFilters={appliedFilters} onOpenNode={handleNodePreview} />
          )}
          <Flex align="center" gap="2" wrap="wrap">{filterExtras}</Flex>
        </Flex>
      )}

      {/* Attachment chips — uploaded files sent with this message */}
      {attachments && attachments.length > 0 && (
        <Flex
          align="end"
          gap="2"
          style={{
            marginBottom: 'var(--space-3)',
            overflowX: 'auto',
            overflowY: 'hidden',
          }}
          className="no-scrollbar"
        >
          {attachments.map((att) => {
            const isPastedText = isPastedTextAttachment(att);
            if (isPastedText) {
              return (
                <SentPasteChip
                  key={att.virtualRecordId || att.recordId}
                  kind="text"
                  onOpen={() => setTextPreviewAttachment(att)}
                />
              );
            }
            return (
              <AttachmentChip
                key={att.virtualRecordId || att.recordId}
                attachment={att}
                onOpen={(a) => void handleAttachmentPreview(a)}
              />
            );
          })}
        </Flex>
      )}
    </>
  );

  const previewDialog = textPreviewAttachment ? (
    <TextPreviewDialog
      key={textPreviewAttachment.virtualRecordId || textPreviewAttachment.recordId}
      open
      onOpenChange={(open) => {
        if (!open) setTextPreviewAttachment(null);
      }}
      title={t('chat.attachments.pastedText', { defaultValue: 'Pasted text' })}
      loadText={async () => {
        const blob = await KnowledgeBaseApi.streamRecord(textPreviewAttachment.recordId);
        return blob.text();
      }}
    />
  ) : null;

  const renderActions = (opts?: { compact?: boolean }) => (
    <MessageActions
      compact={opts?.compact}
      allowRegenerate={ext.allowRegenerate && canSend}
      allowFeedback={ext.allowFeedback}
      allowFork={ext.allowFork}
      leadingActions={leadingActions}
      room={ext.roomToolbar}
      content={speakContent}
      earlierAnswers={earlierAnswers}
      citationMaps={effectiveCitationMaps}
      // A /run answer is the command's exit status: no model ran, so none is named.
      modelInfo={sentRunLine(question) === null ? modelInfo : undefined}
      isStreaming={isStreaming}
      messageId={messageId}
      question={question}
      isLastMessage={isLastMessage && !questionPending}
      appliedFilters={appliedFilters}
      feedbackInfo={feedbackInfo}
      canRegenerate={!ranApprovedCall && !stepIsNotARetry}
      runLinked={runId !== undefined}
      parts={effectiveParts}
    />
  );

  const withRowKey = (node: React.ReactNode) =>
    citationMessageRowKey ? (
      <CitationMessageRowKeyContext.Provider value={citationMessageRowKey}>{node}</CitationMessageRowKeyContext.Provider>
    ) : (
      node
    );

  const parts: ChatResponseParts = {
    activeTab,
    setActiveTab,
    sourcesCount,
    citationCount,
    askCardOwnsRow: askQuestionMatchesRow || Boolean(persistedAskUserQuestion),
    renderTabContent,
    renderActions,
    filtersAndAttachments,
    previewDialog,
    withRowKey,
    onEditQuery: handleEditQuery,
    questionMentions: appliedNodes,
    questionWithheld: withheldSources,
  };
  const customRow = ext.renderRow?.(parts);
  if (customRow) return <>{customRow}</>;

  const shell = (
    <Box ref={shellRef} style={{ width: '100%' }}>
      {!columnMode && (<>
      <Box
        data-chat-question
        style={{
          // On a wide row what follows sets its own 16 px down, so with nothing between them this adds none.
          // A headline is 24 px above what follows: the tabs, or the answer under its own 16 px.
          // A room's note under the question (`beforeTabs`) sets none of its own: it stands where the answer would,
          // 24 px down and 16 on a wide row, as a copy's row has it (`copyRow`); its own 24 px is the gap under it.
          // A room's question is its asker's bubble: what answers it (the agent's line, the level, the text, the tabs)
          // sits 12 under it, as close as a reply.
          marginBottom: ext.headline && !chipsUnderQuestion
            ? 'var(--space-3)'
            : wideRow && !chipsUnderQuestion
            ? noteUnderQuestion
              ? 'var(--space-4)'
              : 0
            : ext.headline
            ? ext.hideTabs && !noteUnderQuestion
              ? 'var(--space-2)'
              : 'var(--space-5)'
            : (collections && collections.length > 0) || filterChips
              ? 'var(--space-3)'
              // The answer's own tabs follow, below 1024px in a chat: 24px down to them, as the design's narrow layout.
              : panelScope?.column === false && !ext.hideTabs && !unanswered
                ? 'var(--space-5)'
                : 'var(--space-4)',
        }}
      >
        <ExpandableUserQuery
          question={question}
          isMobile={isMobile}
          messageId={messageId}
          isStreaming={isStreaming}
          onEdit={canEditQuestion ? handleEditQuery : undefined}
          command={command}
          headline={ext.headline}
          mentions={appliedNodes}
          withheldSources={withheldSources}
          onOpenNode={handleNodePreview}
          extraActions={ext.questionActions}
        />
        {/* Under the question, when it was sent; an extension may draw its own line instead (a room's byline has it). */}
        {ext.questionMeta !== undefined ? (
          ext.questionMeta
        ) : createdAt ? (
          <Text asChild size="1" style={{ color: 'var(--text-tertiary)', marginTop: 'var(--space-1)', display: 'block' }}>
            <time data-testid="question-time" dateTime={createdAt}>
              {formatQuestionTime(createdAt)}
            </time>
          </Text>
        ) : null}
      </Box>

      {filtersAndAttachments}
      </>)}

      {!unanswered && ext.beforeTabs}

      {/* Tabs */}
      {/* Tabs — hide Sources/Citations counts when the ask_user_question card
          (streaming or persisted) owns this row; those tabs reflect answer
          chunks that are suppressed. */}
      {!unanswered && !answerHidden && !answerRemoved && !ext.hideTabs && !panelTakesTabs && (
        <ResponseTabs
          // Embedded, the tabs hug their labels: spread across a frame they sit too far apart.
          spread={panelScope?.column === false && !embedded}
          activeTab={activeTab}
          onTabChange={setActiveTab}
          idBase={tabIdBase}
          sourcesCount={(askQuestionMatchesRow || persistedAskUserQuestion) ? 0 : sourcesCount}
          citationCount={(askQuestionMatchesRow || persistedAskUserQuestion) ? 0 : citationCount}
        />
      )}

      {/* Tab Content */}
      {!unanswered && !answerHidden && !answerRemoved && (
        !ext.hideTabs && !panelTakesTabs ? (
          <div role="tabpanel" id={responseTabIds(tabIdBase, activeTab).panel} aria-labelledby={responseTabIds(tabIdBase, activeTab).tab}>
            {renderTabContent()}
          </div>
        ) : (
          // With no tabs over it, on a wide row the answer starts 16px under the question (`.answer-lead-tight`).
          renderTabContent(ext.headline ? { flush: true } : wideRow && !ext.beforeTabs ? { leadTight: true } : undefined)
        )
      )}

      {/* The answer is withheld (see `answerHidden`): say why. Lost access offers to ask again with today's access; a
          check that could not run offers to try the check again, since asking again would meet the same failure. */}
      {/* A removed answer has nothing left to withhold: its notice stands in its place, with Ask again for the owner. */}
      {!unanswered && answerRemoved && (
        <Flex mt="3">
          <SourceRemovedNotice onAskAgain={isChatOwner && !columnMode ? askAgain : undefined} askAgainDisabled={askAgainWaits} />
        </Flex>
      )}
      {!unanswered && answerHidden && !answerRemoved && (
        <Flex
          data-testid="answer-hidden"
          // No tabs sit above the notice, so it needs its own gap from the question and its time.
          mt="3"
          align="center"
          justify="between"
          gap="3"
          wrap="wrap"
          style={{
            padding: 'var(--space-3)',
            border: '1px solid var(--slate-5)',
            borderRadius: 'var(--radius-2)',
            backgroundColor: 'var(--slate-a2)',
          }}
        >
          <Text size="2" color="gray">
            {t(hiddenNoticeKey(answerHidden.reason, offersAskAgain))}
          </Text>
          {answerHidden.reason === 'access_check_unavailable'
            ? !columnMode && (
                <Button size="1" variant="soft" color="gray" onClick={retryAccess}>
                  {t('action.tryAgain')}
                </Button>
              )
            : offersAskAgain && (
                <Button size="1" variant="soft" disabled={askAgainWaits} onClick={askAgain}>
                  {t('chat.answerHidden.askAgain')}
                </Button>
              )}
        </Flex>
      )}

      {!unanswered && ext.afterContent?.(activeTab)}

      {/* Message Actions (feedback, copy, regenerate, model info) */}
      {/* A stopped reply with no text has nothing to rate, copy or read aloud. */}
      {/* A removed answer has nothing to rate, copy or regenerate: the notice's Ask again is its action. */}
      {!unanswered && !answerHidden && !answerRemoved && !columnMode && !ext.approvalCardAnswered && !ext.hideActions && activeTab === 'answer' && !(status === 'stopped' && !isStreaming && !visibleAnswer.trim()) && renderActions()}

      {previewDialog}
      <FolderDetailsSidebar
        open={!!containerDetails}
        onOpenChange={(open) => {
          if (!open) {
            containerRequestRef.current = null;
            setContainerDetails(null);
          }
        }}
        tableData={containerDetails}
      />
    </Box>
  );

  return <>{withRowKey(shell)}</>;
});
