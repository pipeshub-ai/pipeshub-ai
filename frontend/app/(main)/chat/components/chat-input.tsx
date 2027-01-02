'use client';

import React, { useState, useRef, useCallback, useEffect, useLayoutEffect, useMemo } from 'react';
import { useRouter } from 'next/navigation';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { pressable } from '@/app/components/ui/pressable';
import { useComposerResizeAnimation } from '../hooks/use-composer-resize-animation';
import { useRotatingHint } from '../hooks/use-rotating-hint';
import { ComposerAttachmentTile } from './attachment-tile';
import { useAttachmentPreview } from '../hooks/use-attachment-preview';
import { Flex, Box, Text, Button, IconButton, Tooltip, Popover, VisuallyHidden } from '@radix-ui/themes';
import { ICON_SIZES } from '@/lib/constants/icon-sizes';
import { ChatInputExpansionPanel } from '@/chat/components/chat-panel/expansion-panels/chat-input-expansion-panel';
import { ChatInputOverlayPanel } from '@/chat/components/chat-panel/expansion-panels/chat-input-overlay-panel';
import { ConnectorsCollectionsPanel } from '@/chat/components/chat-panel/expansion-panels/connectors-collections/connectors-collections-panel';
import { AgentScopedResourcesPanel } from '@/chat/components/chat-panel/expansion-panels/agent-scoped-resources-panel';
import { bareToolFullName } from '@/chat/tool-groups';
import { UniversalAgentResourcesPanel } from '@/chat/components/chat-panel/expansion-panels/universal-agent-resources-panel';
import { MessageActionIndicator, QuotedExcerptChip } from '@/chat/components/chat-panel/expansion-panels/message-actions';
import { formatQuotedSelection, parseQuotedSelection } from '@/chat/utils/quoted-selection';
import { lostPicks, resendScope } from '@/chat/utils/restore-applied-filters';
import {
  ModelSelectorPanel,
  getAppliedReasoningEffortLabel,
  getReasoningEffortLabel,
} from '@/chat/components/chat-panel/expansion-panels/model-selector/model-selector-panel';
import { useCoarsePointer } from '@/chat/components/selected-collections';
import { removeSelectedToolGroup, useSelectedToolGroups } from '@/chat/components/selected-tool-chips';
import { useCompareAvailable } from '@/chat/compare/components/compare-picker-toggle';
import { useCompareStore } from '@/chat/compare/compare-store';
import { MAX_COMPARE_MODELS } from '@/chat/compare/types';
import { resolveConnectorType } from '@/app/components/ui/ConnectorIcon';
import {
  AgentStrategyModeSwitcher,
  AgentStrategyModePanel,
  COMPOSER_POPOVER_FITS_VIEWPORT,
  PlusMenuButton,
  PlusMenuSheet,
  PlusMenuTriggerIcon,
  hasNonDefaultSearchCapabilities,
} from '@/chat/components/chat-panel';
import { MobileQueryOptionsSheet } from '@/chat/components/chat-panel/expansion-panels/mobile-query-options-sheet';
import { ComposerFiltersButton } from '@/chat/components/composer-filters/composer-filters-button';
import { ComposerFiltersPanel, ComposerFiltersPopover } from '@/chat/components/composer-filters/composer-filters-popover';
import { ComposerFiltersRow } from '@/chat/components/composer-filters/composer-filters-row';
import { COMPOSER_PANEL_WIDTH } from '@/chat/components/composer-filters/constants';
import { useComposerFilterCount, useComposerFilters, useNewChatStartsEmpty } from '@/chat/components/composer-filters/use-composer-filters';
import {
  composerFiltersOffered,
  turnComposerScope,
  useComposerFiltersStore,
} from '@/chat/stores/composer-filters-store';
import {
  beginUpload,
  endUpload,
  filesIn,
  openBoxKey,
  setFilesIn,
  stopUpload,
  useComposerFiles,
} from '@/chat/stores/composer-files-store';
import {
  WebSearchSetupDialog,
} from '@/chat/components/chat-panel/web-search-setup-dialog';
import { useWebSearchConfigured, useWebSearchOrgOff, useWebSearchSwitchedOff } from '@/chat/hooks/use-web-search-configured';
import {
  getQueryModeConfig,
  PROVIDER_FRIENDLY_NAMES,
  humanizeProviderKey,
} from '@/chat/constants';
import {
  useChatStore,
  ctxKeyFromAgent,
  getEffectiveModel,
  isModelReasoningCapable,
  isModelLocal,
  getModelDefaultReasoningEffort,
  chatSwitches,
  chatSwitchesKey,
} from '@/chat/store';
import { chatModelOptions, SelectedFiltersRow, useAuthStore, useHasExtraFilterChips } from '@/config';
import { pillStripVisible } from '@/chat/hooks/use-extra-filter-chips';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { useLingeringValue } from '@/lib/hooks/use-lingering-value';
import { useScrollEdges } from '@/lib/hooks/use-scroll-edges';
import { PromptLibraryDialog } from '@/chat/components/prompt-library/prompt-library-dialog';
import { touchTarget, TOUCH_TARGET_PX } from '@/app/components/ui/responsive';
import { FILL_COMPOSER_COMMAND, useCommandStore } from '@/lib/store/command-store';
import { isToastActive, toast } from '@/lib/store/toast-store';
import { getUserFacingErrorMessage } from '@/lib/api/api-error';
import { captureSession } from '@/lib/api/session-cache';
import { checkUploadReady, uploadKnownReady } from '@/lib/api/upload-readiness';
import { canSteerSlot, steerRunningTask, untilSlotIdle } from '@/chat/steering';
import { requestExtrasOf } from '@/chat/utils/request-extras-of';
import { slotWaitingCount } from '@/chat/interactions';
import { composerCommandState, useCommandCatalog, type MenuEntry } from '@/chat/commands';
import {
  BuiltinCommandBar,
  CommandArgsBar,
  SLASH_MENU_ID,
  SlashCommandMenu,
  builtinReasonText,
  slashOptionId,
} from '@/chat/components/chat-panel/slash-command-menu';
import {
  BUILTIN_BUS,
  builtinReason,
  findBuiltin,
  repoBuiltinReason,
  isPromptBuiltin,
  takesArgsFirst,
  type BuiltinCommand,
  type BuiltinContext,
} from '@/chat/builtin-commands';
import { runBuiltin } from '@/chat/builtin-actions';
import { runCodeOf, useSandboxViews } from '@/chat/sandbox-commands';
import { NEW_CHAT_KEY, useBuiltinResults, useBuiltinRows, useWorkspaceHeads, type BuiltinRow } from '@/chat/builtin-results';
import { BuiltinResultRows } from '@/chat/components/message-area/builtin-result-rows';
import { selectIsAdmin, useUserStore } from '@/lib/store/user-store';
import { attachmentErrorMessage } from '@/chat/utils/attachment-error';
import { showRemoteRunInProgressToast } from '@/chat/utils/remote-run-toast';
import { giveBackText, giveBackWithFiles, queueForReturn, queuedItem, shouldQueueSend } from '@/chat/utils/queued-send';
import { sendFirstQueuedNow } from '@/chat/utils/send-now';
import { streamRegenerateForSlot, cancelStreamForSlot } from '@/chat/streaming';
import { isRemoteRunStoppable } from '@/chat/utils/remote-run';
import { useTranslation } from 'react-i18next';
import { useShallow } from 'zustand/react/shallow';
import { chatHarnessField, conversationHarness, harnessSwitchLock, harnessSwitchOn } from '@/chat/assistant-harness';
import { agentGateLocks, turnGatesField, useRunGatesStore } from '@/chat/run-gates';
import { RunGateChips, useRunGateChipsShown } from './chat-panel/run-gate-chips';
import {
  selectAgentHarnessEnabled,
  selectAgentHarnessOn,
  selectAgentHarnessResumeEnabled,
  selectActionsEnabled,
  selectMcpEnabled,
  selectPromptLibraryEnabled,
  selectSkillsEnabled,
  useFeatureFlagsStore,
} from '@/lib/store/feature-flags-store';
import { getUserIdFromToken } from '@/lib/utils/jwt';
import { useComposerDraft } from '@/chat/hooks/use-composer-draft';
import { buildDraftKey, onLines } from '@/chat/utils/composer-draft';
import { useChatSpeechRecognition } from '@/lib/hooks/use-chat-speech-recognition';
import { PastedTextChip } from '@/chat/components/pasted-text-chip';
import { PendingEngineChip } from '@/chat/components/chat-panel/pending-engine-chip';
import { RepositoryChip, useRepositoryChipShown } from '@/chat/components/chat-panel/repository-chip';
import { RepositoryPickerDialog } from '@/chat/components/chat-panel/repository-picker-dialog';
import { useRepositoryMenu } from '@/chat/hooks/use-repository-menu';
import { useRepositoryStore } from '@/chat/repository-store';
import { TextPreviewDialog } from '@/chat/components/text-preview-dialog';
import { PastedSecretDialog, PERSONAL_CREDENTIALS_PATH } from '@/chat/components/pasted-secret-dialog';
import { findPastedSecrets, redactPastedSecrets } from '@/chat/pasted-secrets';
import { chatSlots } from '@/config';
import { useOrg } from '@/app/(main)/workspace/general/use-org';
import type { ComposerSendExtra } from '../chat-extension';
import type { ComposerInputHandle } from './composer/composer-input.types';
import {
  isLargePaste,
  createPastedTextFile,
  generatePastePreview,
  DEFAULT_PASTE_ATTACHMENT_CONFIG,
} from '@/chat/utils/paste-attachment';
import type {
  UploadedFile,
  UploadedFileSource,
  ActiveMessageAction,
  ModelOverride,
  AppliedFilters,
  AttachmentRef,
} from '@/chat/types';
import {
  CHAT_ATTACHMENT_MAX_FILES,
  DEFAULT_REASONING_EFFORT,
  buildAssistantApiFilters,
} from '@/chat/types';
import type { AgentCapabilities, ChatKnowledgeFilters, ChatSlot, CollectionMeta } from '@/chat/types';
import { type MentionParent } from '@/chat/components/mention-composer-field';
import type { ComposerMentionContext } from '@/chat/components/composer/composer-input.types';
import { MENTION_SOURCES_MAX, sourcesOverCap } from '@/chat/utils/mention-groups';
import { useGiveBack, useQueuedSendComposer } from '@/chat/hooks/use-queued-send-composer';
import { askedAgainHere } from '@/chat/utils/check-sources';
import { isPlainChat, looksInNoSource, nothingOpenIn, nothingOpenLineShown, nothingOpenText, picksAreClosed, refusesToAskAgain } from '@/chat/utils/open-scope';
import { useNodePlaces, useSelectionPlaces } from '@/chat/components/chat-panel/expansion-panels/connectors-collections/knowledge-tree';
import { projectMentionPlace, projectMentionRoots, projectScopeIds } from '@/chat/utils/project-mention-scope';
import { sourceDisplayName } from '@/chat/utils/source-display-name';
import {
  mentionMeta,
  retainedMentions,
  stripMentionPads,
  unembedMention,
  withSourceChips,
  type MentionNode,
} from '@/chat/utils/node-mentions';
import {
  BELOW_APP_KEYS,
  bucketFor,
  hasAnyFilter,
  openSources,
  removeSelected,
  sameSelection,
  selectedIds,
  selectedNodeKind,
} from '@/chat/utils/tree-selection';
import {
  SUPPORTED_FILE_TYPES,
  ACCEPTED_MIME_TYPES,
  ACCEPTED_EXTENSIONS,
  attachmentMaxBytes,
  isFileTypeSupported,
  pasteFallbackExtension,
} from '../utils/attachment-file-types';

type ChatInputVariant = 'full' | 'widget';

/** What the box holds, its files aside. */
interface BoxText {
  text: string;
  mentions: MentionNode[];
  quote: string | null;
  quoteTruncated: boolean;
}

const NO_ROWS: BuiltinRow[] = [];
/** A chip for a file the server has already: of a question being edited, or of one that did not go. */
function chipForStoredFile(ref: AttachmentRef): UploadedFile {
  return {
    id: `stored-${ref.recordId}`,
    file: new File([], ref.recordName, { type: ref.mimeType }),
    name: ref.recordName,
    size: 0,
    type: ref.mimeType,
    status: 'uploaded',
    ref,
    existing: true,
  };
}

/** Says that none of the picked sources can be opened. While it is on screen, a refused send needs no toast. */
function NothingOpenLine() {
  useEffect(() => nothingOpenLineShown(), []);
  return (
    <Text as="div" size="1" role="status" data-testid="nothing-open" style={{ color: 'var(--amber-11)', padding: 'var(--space-1)' }}>
      {nothingOpenText('picked')}
    </Text>
  );
}

/** The files a message can be sent with: those uploaded. */
const uploadedRefs = (files: UploadedFile[]): AttachmentRef[] =>
  files.flatMap((file) => (file.status === 'uploaded' && file.ref ? [file.ref as AttachmentRef] : []));

const sameFiles = (a: AttachmentRef[], b: AttachmentRef[]): boolean =>
  a.length === b.length && a.every((file) => b.some((other) => other.recordId === file.recordId));

/**
 * A past answer's scope in the form the stream request takes, with the question's Author. In an agent chat a list
 * the question left out is the agent's own sources of that kind (`resendScope`).
 */
const appliedFiltersToApi = (af: AppliedFilters | undefined, forAgent: boolean) =>
  af
    ? {
        // One of a plain chat that could not list its picks is asked in what the composer has picked.
        ...buildAssistantApiFilters(
          lostPicks(af) && !hasAnyFilter(af) && isPlainChat(useChatStore.getState())
            ? useChatStore.getState().settings.filters
            : resendScope(af, forAgent)
        ),
        ...turnComposerScope(af)?.filters,
      }
    : undefined;

/** Whether the reply holds a question card, whose answers Regenerate lets a person change before the re-run. */
function replyHoldsQuestionCard(slot: Pick<ChatSlot, 'messages' | 'pendingAskUserQuestion'>, messageId: string): boolean {
  if (slot.pendingAskUserQuestion?.assistantMessageId === messageId) return true;
  return slot.messages.some((m) => {
    if (m.role !== 'assistant') return false;
    const custom = m.metadata?.custom as { messageId?: string; persistedAskUserQuestion?: unknown } | undefined;
    return (m.id === messageId || custom?.messageId === messageId) && Boolean(custom?.persistedAskUserQuestion);
  });
}

interface ChatInputProps {
  /**
   * Called when the user submits. `attachments` only contains the
   * server-assigned refs of files whose upload finished successfully.
   * Chips still uploading or in error are blocked from submit by `canSubmit`.
   */
  /** Return `false` (or a promise of it) when the message was not sent: the draft is then kept. */
  onSend?: (
    message: string,
    attachments?: AttachmentRef[],
    mentions?: MentionNode[],
    extra?: ComposerSendExtra,
  ) => void | boolean | Promise<void | boolean>;
  /** `@` searches node names under this parent. Omitted, search is global. */
  mentionParent?: MentionParent | null;
  /**
   * Per-file upload. Fired the moment a file is added to the composer
   * (not at send time). Receives an abort signal so the composer can cancel
   * the in-flight request when the user removes the chip mid-upload.
   * Throws on failure — the chip is marked `'error'` and surfaces a retry.
   */
  onUploadFile?: (file: File, signal: AbortSignal) => Promise<AttachmentRef>;
  /**
   * Called fire-and-forget when the user removes a chip whose upload already
   * completed. The chip is removed from state synchronously; this callback
   * should trigger a best-effort server-side delete in the background.
   * Errors MUST be swallowed by the caller — never block the UI on a failed
   * delete.
   */
  onDeleteFile?: (recordId: string) => void;
  placeholder?: string;
  /** Placeholder shown in the collapsed widget pill (parent controls the text) */
  widgetPlaceholder?: string;
  variant?: ChatInputVariant;
  expandable?: boolean;
  /** `?agentId=` agent conversation — query-mode + web search controls are hidden */
  isAgentChat?: boolean;
  /** Agent ID for filtering models to only those configured for the agent */
  agentId?: string | null;
  /**
   * Seeds the composer's text once per unique `key` (e.g. a quick-start
   * suggestion chip rendered outside this component). Bump `key` to re-seed
   * with the same `text` twice in a row; typing in the composer afterwards
   * is never overwritten since the effect only fires on `key` changes.
   */
  prefill?: { text: string; key: number } | null;
  /** Keep unsent text per conversation across reloads and navigation (main chat only). */
  persistDraft?: boolean;
  /**
   * The box is outside the chat page and its send starts a new chat there (a collection's widget, a project's
   * workspace). It is not the box of the chat left open on the chat page: it never takes that chat's kept or
   * given-back text, and never keeps its own text on that chat.
   */
  startsNewChat?: boolean;
  /** Send stays (no Stop in its place) and submits go through while the chat's answer streams. */
  sendDuringRun?: boolean;
  /** While the chat's answer streams, a send joins the chat's queue: Send shows once the box holds something, Stop otherwise. */
  queueDuringRun?: boolean;
  /**
   * With no `placeholder` given, a chat without an agent reads "Ask or search anything in <workspace>...", and
   * "Ask about the pasted content..." while a paste waits in an empty box. Only the main chat sets it.
   */
  useWorkspacePlaceholder?: boolean;
}

type PasteIntent = { kind: 'files'; files: File[] } | { kind: 'text'; text: string };

interface SpeechInputButtonProps {
  tooltip: string;
  ariaLabel: string;
  isListening: boolean;
  isSupported: boolean;
  isDisabled: boolean;
  isRegenerateMode: boolean;
  activeIconColor: string;
  onToggle: () => void;
  style?: React.CSSProperties;
}

/**
 * Stop takes Send's place at once, so the second click of a double click on Send lands on Stop. Not kept in the
 * composer: the first message of a chat swaps the composer for another one.
 */
const DOUBLE_CLICK_MS = 500;
/** How long Ctrl+S after Ctrl+X still sends the first queued question now. */
const SEND_NOW_CHORD_MS = 2000;
/** Pressing one of these between the two keys of the chord (holding Ctrl) does not break it. */
const MODIFIER_KEYS = new Set(['Control', 'Shift', 'Alt', 'Meta']);
let sendClickedAt = 0;
/** `detail` is 0 for a press from the keyboard, which is never the end of a double click. */
const endsDoubleClickOnSend = (event: React.MouseEvent) => event.detail > 0 && Date.now() - sendClickedAt < DOUBLE_CLICK_MS;

/** The stop square: an 8px outlined frame, drawn in the button's text colour. */
function StopMark() {
  return (
    <svg width={8} height={8} viewBox="0 0 8 8" aria-hidden="true" style={{ display: 'block' }}>
      <path d="M6.66667 1.33333V6.66667H1.33333V1.33333H6.66667ZM8 0H0V8H8V0Z" fill="currentColor" />
    </svg>
  );
}

const composerIconButtonStyle: React.CSSProperties = {
  margin: 0,
  width: 32,
  height: 32,
  minWidth: 32,
  padding: 0,
  borderRadius: 'var(--radius-2)',
  flexShrink: 0,
};

function SpeechInputButton({
  tooltip,
  ariaLabel,
  isListening,
  isSupported,
  isDisabled,
  isRegenerateMode,
  activeIconColor,
  onToggle,
  style,
}: SpeechInputButtonProps) {
  return (
    <Tooltip content={tooltip} side="top">
      <IconButton
        className="touch-size"
        variant={isListening ? 'soft' : 'ghost'}
        color={isListening ? 'red' : 'gray'}
        size="2"
        disabled={isDisabled}
        onClick={onToggle}
        aria-label={ariaLabel}
        style={{
          ...composerIconButtonStyle,
          cursor: !isSupported ? 'not-allowed' : isRegenerateMode ? 'default' : 'pointer',
          ...(isListening && { animation: 'pulse 1.5s ease-in-out infinite' }),
          ...style,
        }}
      >
        <MaterialIcon
          name="mic"
          size={16}
          color={
            // Disabled, the glyph takes Radix's disabled colour from the button.
            isDisabled ? undefined : isListening ? 'var(--red-11)' : activeIconColor
          }
        />
      </IconButton>
    </Tooltip>
  );
}

export function ChatInput({
  onSend,
  onUploadFile,
  onDeleteFile,
  placeholder,
  widgetPlaceholder,
  variant = 'full',
  expandable = false,
  isAgentChat = false,
  agentId,
  prefill,
  persistDraft = false,
  startsNewChat = false,
  mentionParent,
  sendDuringRun = false,
  queueDuringRun = false,
  useWorkspacePlaceholder = false,
}: ChatInputProps) {
  const router = useRouter();
  const agentDeprecatedToolNames = useChatStore((s) => s.agentDeprecatedToolNames);
  const [message, setMessage] = useState('');
  // SEC-CR-07: a message holding a secret waits for the person's choice; `secretCleared` lets that one send through.
  const [secretFound, setSecretFound] = useState(false);
  const [sendWithoutSecret, setSendWithoutSecret] = useState(false);
  const secretCleared = useRef(false);
  const messageRef = useRef(message);
  messageRef.current = message;
  const [mentions, setMentions] = useState<MentionNode[]>([]);
  const [showUploadArea, setShowUploadArea] = useState(false);
  const [isDragging, setIsDragging] = useState(false);
  const [isPanelDragging, setIsPanelDragging] = useState(false);
  const [isExpanded, setIsExpanded] = useState(variant === 'full');
  const [widgetFilters, setWidgetFilters] = useState<ChatKnowledgeFilters>({ apps: [], kb: [] });
  const [isAgentStrategyPanelOpen, setIsAgentStrategyPanelOpen] = useState(false);
  const [isCollectionsPanelOpen, setIsCollectionsPanelOpen] = useState(false);
  /** Agent chat: Connectors / Collections / Actions (Figma agent input). */
  const [isAgentResourcesPanelOpen, setIsAgentResourcesPanelOpen] = useState(false);
  const [isModelPanelOpen, setIsModelPanelOpen] = useState(false);
  const [isMobileOptionsOpen, setIsMobileOptionsOpen] = useState(false);
  // Where the phone's options sheet and the compact overflow open: their root list or the filters.
  const [mobileOptionsPanel, setMobileOptionsPanel] = useState<'root' | 'filters'>('root');
  const [compactMenuView, setCompactMenuView] = useState<'root' | 'filters'>('root');
  const [isComposerFiltersOpen, setIsComposerFiltersOpen] = useState(false);
  /** "+" menu — Attach files & Internal Search / Web Search capability toggles. */
  const [isPlusMenuOpen, setIsPlusMenuOpen] = useState(false);
  const [isMobilePlusMenuOpen, setIsMobilePlusMenuOpen] = useState(false);
  const [isPromptLibraryOpen, setIsPromptLibraryOpen] = useState(false);
  // Stays mounted a moment after it closes, so the library closes with its animation.
  const promptLibraryShown = useLingeringValue(isPromptLibraryOpen || null);
  const isPromptLibraryEnabled = useFeatureFlagsStore(selectPromptLibraryEnabled);
  const [isWebSearchSetupOpen, setIsWebSearchSetupOpen] = useState(false);
  // Only an unconfigured org (known, not merely loading) blocks the switch. A chat with its own agent
  // searches with the provider that agent was built with, whatever the org default is.
  const webSearchNotSetUp = useWebSearchConfigured() === false && !isAgentChat;
  // The org switch also takes web search from an agent chat: its own provider is not used while it is off.
  const agentChatWebSearchOff = useWebSearchOrgOff() && isAgentChat;
  const webSearchSwitchedOff = (useWebSearchSwitchedOff() && !isAgentChat) || agentChatWebSearchOff;
  const [isCompactToolbar, setIsCompactToolbar] = useState(false);
  const [isCompactMenuOpen, setIsCompactMenuOpen] = useState(false);
  const [isInputFocused, setIsInputFocused] = useState(false);
  const isMobile = useIsMobile();
  // 44 px targets are for fingers: a narrow window driven by a mouse keeps the 32 px controls and the 94 px shell.
  const coarse = useCoarsePointer();
  const touch = isMobile && coarse;
  // ── Message action state (local — NOT in Zustand store) ──
  const [activeMessageAction, setActiveMessageAction] = useState<ActiveMessageAction>(null);
  const [quotedExcerpt, setQuotedExcerpt] = useState<string | null>(null);
  const [quotedExcerptTruncated, setQuotedExcerptTruncated] = useState(false);
  const [regenModelOverride, setRegenModelOverride] = useState<ModelOverride | null>(null);
  const isRegenerateMode = activeMessageAction?.type === 'regenerate';
  const isEditMode = activeMessageAction?.type === 'editQuery';
  const isActionMode = isRegenerateMode || isEditMode;

  // Picked files wait in the chat they were picked in, as its unsent text does. A box that keeps no text has files of
  // its own, and so has a question being edited: what the reader had attached waits meanwhile.
  const ownFilesKey = React.useId();
  const editFilesKey = `${ownFilesKey}:edit`;
  const chatFilesKey = useChatStore((s) => (persistDraft ? openBoxKey(s, agentId) : ownFilesKey));
  const [uploadedFiles, setUploadedFiles] = useComposerFiles(isEditMode ? editFilesKey : chatFilesKey);

  // Unsent text survives leaving the page, per conversation. Opt-in: the
  // collection widget and agent builder reuse this composer and have no thread to key on.
  // A reload restores only the tokens, not `user`, so the id comes from the token first.
  const draftAccessToken = useAuthStore((s) => s.accessToken);
  const draftStoreUserId = useAuthStore((s) => s.user?.id);
  const draftUserId = useMemo(
    () => getUserIdFromToken() ?? draftStoreUserId,
    // eslint-disable-next-line react-hooks/exhaustive-deps -- getUserIdFromToken reads the token this re-runs on
    [draftAccessToken, draftStoreUserId],
  );
  const draftSlotId = useChatStore((s) => s.activeSlotId);
  const draftConvId = useChatStore((s) =>
    s.activeSlotId ? (s.slots[s.activeSlotId]?.convId ?? null) : null,
  );
  const draft = useComposerDraft({
    draftKey: persistDraft
      ? buildDraftKey({ userId: draftUserId, convId: draftConvId, agentId })
      : null,
    userId: draftUserId,
    slotId: draftSlotId,
    message,
    setMessage,
    quotedExcerpt,
    setQuotedExcerpt,
    quotedExcerptTruncated,
    setQuotedExcerptTruncated,
    paused: isActionMode,
  });
  const fileInputRef = useRef<HTMLInputElement>(null);
  const containerRef = useRef<HTMLDivElement>(null);
  const composerRef = useRef<ComposerInputHandle>(null);
  /** When Ctrl+X was last pressed, the first half of Ctrl+X, Ctrl+S (send the first queued question now); 0 when none waits. */
  const sendNowChordAt = useRef(0);
  /** The box around the field and its /command menu: a click there keeps the menu open. */
  const composerBoxRef = useRef<HTMLDivElement>(null);
  const chipsScrollRef = useRef<HTMLDivElement>(null);

  // `prefill` seeds the composer from an external suggestion chip. Keyed by
  // `prefill.key` (not `prefill.text`) so clicking the same suggestion twice
  // re-seeds even if the user hadn't changed the text.
  const lastPrefillKeyRef = useRef<number | null>(null);
  useEffect(() => {
    if (!prefill || prefill.key === lastPrefillKeyRef.current) return;
    lastPrefillKeyRef.current = prefill.key;
    setMessage(prefill.text);
    setTimeout(() => composerRef.current?.focus(), 0);
  }, [prefill]);

  // Updated only when the kept list differs: a call on every keystroke queues a render per key even when it keeps the
  // list, and fast input (a paste, dictation) then trips React's nested-update limit. It runs on text changes alone,
  // since two chips of one label can swap owners on each pass, and the updater keeps a chip added in the same batch.
  const mentionsRef = useRef(mentions);
  mentionsRef.current = mentions;
  useEffect(() => {
    const kept = (list: MentionNode[]) => {
      const next = retainedMentions(message, list);
      return next.length === list.length && next.every((node, index) => node.id === list[index]?.id) ? list : next;
    };
    if (kept(mentionsRef.current) === mentionsRef.current) return;
    setMentions(kept);
  }, [message]);
  const hasFileChips = uploadedFiles.length > 0;
  const { start: canScrollLeft, end: canScrollRight } = useScrollEdges(chipsScrollRef, hasFileChips);
  /**
   * Tracks whether Shift is currently held, so `handlePaste` can honor the
   * Cmd/Ctrl+Shift+V "paste as plain text" convention (bypasses the
   * large-paste → attachment conversion). `ClipboardEvent` does not expose
   * modifier-key state directly, hence the separate keydown/keyup listeners.
   */
  const shiftKeyHeldRef = useRef(false);
  /** id of the `UploadedFile` currently shown in the text preview dialog (composer, pre-send). */
  const [textPreviewFileId, setTextPreviewFileId] = useState<string | null>(null);
  const { t, i18n } = useTranslation();
  // Enter while a file uploads says why nothing was sent: one hint at a time, however often it is pressed, and again
  // once that one has gone (closed, timed out or replaced). Once the uploads are done, a hint still up or waiting its
  // turn behind another toast goes: it would only say something no longer true.
  const uploading = uploadedFiles.some((f) => f.status === 'uploading');
  const uploadHint = useRef<string | null>(null);
  const waitForUploads = (): boolean => {
    if (!uploading) return false;
    if (uploadHint.current === null || !isToastActive(uploadHint.current)) {
      uploadHint.current = toast.info(t('chat.waitingForUpload'));
    }
    return true;
  };
  useEffect(() => {
    if (uploading || uploadHint.current === null) return;
    toast.dismiss(uploadHint.current);
    uploadHint.current = null;
  }, [uploading]);
  // UXINT-5: while a card waits, the box says so; what is typed steers the run and the card stays.
  // A question ended its run: typing starts a new one and skips it (D6). An approval holds a running task: typing steers it.
  const waitingForYou = useChatStore((s) => {
    const slot = variant !== 'widget' && s.activeSlotId ? s.slots[s.activeSlotId] : undefined;
    if (!slot || slotWaitingCount(slot) === 0) return null;
    return slot.isStreaming ? 'interaction.composerWaiting' : 'interaction.composerQuestion';
  });
  // A temporary chat's box wears a dashed orange edge, so the mode shows where the person types.
  const temporaryChat = useChatStore((s) =>
    variant !== 'widget' && s.activeSlotId ? Boolean(s.slots[s.activeSlotId]?.isTemporaryChat) : false,
  );
  // The workspace's name, from the org request the app already made as it opened.
  const wantsWorkspaceName = useWorkspacePlaceholder && placeholder === undefined && !isAgentChat;
  const { data: org } = useOrg(wantsWorkspaceName);
  const workspaceName = org?.shortName?.trim() || org?.registeredName?.trim() || null;
  const resolvedPlaceholder =
    placeholder ??
    (waitingForYou
      ? t(waitingForYou)
      : wantsWorkspaceName && workspaceName
        ? t('chat.askOrSearchWorkspace', { workspace: workspaceName })
        : t('chat.askAnything'));

  const {
    isListening,
    isSupported: isSpeechSupported,
    transcript: speechTranscript,
    interimTranscript,
    toggle: toggleSpeech,
    stop: stopSpeech,
    resetTranscript,
    unavailableReason: speechUnavailableReason,
  } = useChatSpeechRecognition({
    lang: i18n.language,
    onError: (error, refusal, cause) => {
      if (refusal) {
        toast.error(refusal);
      } else if (error === 'not-allowed' || error === 'audio-capture') {
        toast.error(t('chat.voiceError'));
      } else if (error === 'not-supported') {
        toast.error(t('chat.voiceInputNotSupported'));
      } else if (error === 'audio-too-large') {
        toast.error(t('chat.voiceTooLong'));
      } else if (error === 'transcription-failed') {
        // The server's reason when it wrote one for a reader; otherwise our own line.
        toast.error(getUserFacingErrorMessage(cause, t('chat.voiceTranscriptionFailed')));
      } else {
        toast.error(t('chat.voiceFailed'));
      }
    },
  });

  // Sync finalized speech transcript into the message textarea
  useEffect(() => {
    if (speechTranscript) {
      setMessage((prev) => {
        const separator = prev.length > 0 ? ' ' : '';
        return prev + separator + speechTranscript;
      });
      resetTranscript();
    }
  }, [speechTranscript, resetTranscript]);

  // Read all chat settings directly from the shared store
  const settings = useChatStore((s) => s.settings);
  const setMode = useChatStore((s) => s.setMode);
  const setAgentStrategy = useChatStore((s) => s.setAgentStrategy);
  const setFilters = useChatStore((s) => s.setFilters);
  const setSelectedModelForCtx = useChatStore((s) => s.setSelectedModelForCtx);
  const collectionNamesCache = useChatStore((s) => s.collectionNamesCache);
  const collectionMetaCache = useChatStore((s) => s.collectionMetaCache);
  const agentKnowledgeScope = useChatStore((s) => s.agentKnowledgeScope);
  const agentKnowledgeDefaults = useChatStore((s) => s.agentKnowledgeDefaults);
  const setAgentKnowledgeScope = useChatStore((s) => s.setAgentKnowledgeScope);
  const agentStreamToolsSel = useChatStore((s) => s.agentStreamTools);
  const agentToolCatalogLen = useChatStore((s) => s.agentToolCatalogFullNames.length);
  const agentChatToolGroups = useChatStore((s) => s.agentChatToolGroups);
  const universalAgentStreamTools = useChatStore((s) => s.universalAgentStreamTools);
  const universalAgentToolsLoading = useChatStore((s) => s.universalAgentToolsLoading);
  // "+" menu capability toggles: an agent's chat and a project's save their own, any other the general ones.
  const setAgentCapabilities = useChatStore((s) => s.setAgentCapabilities);
  const harnessOffered = useFeatureFlagsStore(selectAgentHarnessEnabled);
  const harnessOn = useFeatureFlagsStore(selectAgentHarnessOn);
  const newHarness = useChatStore((s) => s.settings.newHarness);
  const setNewHarness = useChatStore((s) => s.setNewHarness);
  const agentNeedsHarness = useChatStore((s) => s.agentNeedsHarness);
  const activeConversationHarness = useChatStore((s) =>
    conversationHarness(s.activeSlotId ? s.slots[s.activeSlotId] : undefined),
  );
  const agentHasWebSearch = useChatStore((s) => s.agentHasWebSearch);
  const setScopedAgentCapabilities = useChatStore((s) => s.setScopedAgentCapabilities);
  const restoreScopedAgentCapabilities = useChatStore((s) => s.restoreScopedAgentCapabilities);
  // Whole sources and the nodes a source is limited to both count as knowledge.
  const agentHasInternalSearch = hasAnyFilter(agentKnowledgeDefaults);
  const universalAgentToolGroups = useChatStore((s) => s.universalAgentToolGroups);
  const actionsFlagOn = useFeatureFlagsStore(selectActionsEnabled);
  const mcpFlagOn = useFeatureFlagsStore(selectMcpEnabled);
  // The web-search group the agent's provider adds is not an action; the Web search switch governs it.
  const agentHasActions = useChatStore((s) => s.agentChatToolGroups.some((g) => g.toolsetSlug !== 'web_search'));
  const agentHasMcpServers = useChatStore((s) => s.agentChatMcpGroups.length > 0);
  // Project-scoped chat (`/chat?projectId=` or the /projects workspace). Hydrated by
  // `useProjectScopeHydration`; null everywhere else.
  const projectScope = useChatStore((s) => s.projectScope);
  const projectKnowledgeScope = useChatStore((s) => s.projectKnowledgeScope);
  const setProjectKnowledgeScope = useChatStore((s) => s.setProjectKnowledgeScope);
  const projectStreamToolsSel = useChatStore((s) => s.projectStreamTools);
  const isProjectChat = !isAgentChat && projectScope !== null;
  // The switches the next question is sent with, from the same `chatSwitches` that fills the request.
  const switchesSlotId = useChatStore((s) => (variant === 'widget' ? null : s.activeSlotId));
  const switchesAgentId = isAgentChat ? agentId : null;
  const scopedCapsKey = useChatStore((s) =>
    chatSwitchesKey(s, switchesSlotId ? s.slots[switchesSlotId] : undefined, switchesAgentId)
  );
  const switches = useChatStore(
    useShallow((s) => chatSwitches(s, switchesSlotId ? s.slots[switchesSlotId] : undefined, switchesAgentId))
  );
  // A reload starts with no scoped choices in the store: read the saved ones before the menu or a send uses them.
  useEffect(() => {
    if (scopedCapsKey) restoreScopedAgentCapabilities(scopedCapsKey);
  }, [scopedCapsKey, restoreScopedAgentCapabilities]);
  // An agent's sources can't be searched in one request, so @ offers nothing there; a project's menu searches under
  // each of its sources. Editing or regenerating re-asks with the filters the question was first sent with.
  const mentionsOff = isAgentChat || isActionMode;
  /**
   * The composer shows the scoped Connectors·Collections·Actions·MCP panel (agent or project
   * allow-list) instead of the org-wide pickers. Web search has no knowledge scope.
   */
  const usesScopedPanel = isAgentChat || (isProjectChat && settings.queryMode !== 'web-search');

  // Capability wiring for the "+" menu (PlusMenuButton), the same menu at every
  // width. `isAgentChat` and `agentId` come from the same
  // `effectiveAgentId` at the only real call site today, but `ChatInput`
  // still declares them as independent props, so a scoped chat without a
  // resolved `agentId` disables the toggles instead of silently no-op'ing.
  const plusMenuCapabilities = useMemo(() => {
    const canPersistScoped = isAgentChat && Boolean(agentId);
    const harnessChoice = {
      queryMode: settings.queryMode,
      scopedAgent: isAgentChat,
      offered: harnessOffered,
      conversation: activeConversationHarness,
      chosen: newHarness,
      needsHarness: isAgentChat && agentNeedsHarness,
    };
    // An agent's chat and a project's each keep their own choice (on by default) instead of the global one.
    const setSwitches = (caps: Partial<AgentCapabilities>) => {
      if (isAgentChat && !canPersistScoped) return;
      if (scopedCapsKey) setScopedAgentCapabilities(scopedCapsKey, caps);
      else setAgentCapabilities(caps);
    };
    // Actions (the agent's toolsets and MCP servers): only where the turn can use them (an agent, or agent mode)
    // and the org has either kind on. The server drops both when it is off (`agentCapabilities.actions`).
    const hasAttached = isAgentChat
      ? canPersistScoped && ((actionsFlagOn && agentHasActions) || (mcpFlagOn && agentHasMcpServers))
      : isProjectChat
        ? (actionsFlagOn && (projectScope?.toolGroups ?? []).length > 0) ||
          (mcpFlagOn && (projectScope?.mcpGroups ?? []).length > 0)
        : true; // The assistant's catalog loads when its panel opens; its switch is there either way.
    const actions =
      (isAgentChat || settings.queryMode === 'agent') && (actionsFlagOn || mcpFlagOn)
        ? { on: switches.actions ?? true, available: hasAttached, onToggle: (on: boolean) => setSwitches({ actions: on }) }
        : undefined;
    return {
      actions,
      internalSearch: switches.internalSearch,
      webSearch: switches.webSearch && !(isAgentChat ? agentChatWebSearchOff : webSearchNotSetUp),
      onToggleInternalSearch: (enabled: boolean) => setSwitches({ internalSearch: enabled }),
      onToggleWebSearch: (enabled: boolean) => {
        if (enabled && (webSearchNotSetUp || agentChatWebSearchOff)) {
          setIsPlusMenuOpen(false);
          setIsMobilePlusMenuOpen(false);
          setIsWebSearchSetupOpen(true);
          return;
        }
        setSwitches({ webSearch: enabled });
      },
      agentHasInternalSearch: isAgentChat
        ? (agentHasInternalSearch && canPersistScoped ? undefined : false)
        : undefined,
      agentHasWebSearch: isAgentChat
        ? (agentHasWebSearch && canPersistScoped ? undefined : false)
        : undefined,
      webSearchNotSetUp: webSearchNotSetUp || agentChatWebSearchOff,
      // A project chat always runs on the classic loop (its knowledge is the loop's), so it shows no switch. With
      // the org's harness on but new runs refused, the switch stays and says why, instead of vanishing.
      ...(!isProjectChat && (harnessOffered || harnessOn)
        ? {
            harness: harnessOffered
              ? {
                  checked: harnessSwitchOn(harnessChoice),
                  locked: harnessSwitchLock(harnessChoice),
                  onCheckedChange: setNewHarness,
                }
              : { checked: false, locked: 'paused' as const, onCheckedChange: setNewHarness },
          }
        : {}),
    };
  }, [
    harnessOffered,
    harnessOn,
    isProjectChat,
    settings.queryMode,
    activeConversationHarness,
    newHarness,
    agentNeedsHarness,
    setNewHarness,
    isAgentChat,
    agentId,
    scopedCapsKey,
    switches,
    setScopedAgentCapabilities,
    setAgentCapabilities,
    agentHasInternalSearch,
    agentHasWebSearch,
    webSearchNotSetUp,
    agentChatWebSearchOff,
    projectScope,
    actionsFlagOn,
    mcpFlagOn,
    agentHasActions,
    agentHasMcpServers,
  ]);

  const plusMenuActions = plusMenuCapabilities.actions;
  const showPlusMenuFilterBadge = hasNonDefaultSearchCapabilities(
    plusMenuCapabilities.internalSearch,
    plusMenuCapabilities.webSearch || webSearchNotSetUp || agentChatWebSearchOff,
    plusMenuActions ? plusMenuActions.on || !plusMenuActions.available : undefined,
  );

  // Context key for the active (agent-scoped or assistant) chat. All
  // model-related reads/writes below are keyed by this so assistant selections
  // don't leak into agents and vice-versa.
  const modelCtxKey = ctxKeyFromAgent(agentId);
  const openedProjectId = useChatStore((s) => s.projectScope?.projectId ?? null);
  const displayModel = useMemo(
    () => getEffectiveModel(modelCtxKey),
    // eslint-disable-next-line react-hooks/exhaustive-deps -- getEffectiveModel reads these from the store
    [modelCtxKey, openedProjectId, settings.newChatDefaultModel, settings.selectedModels, settings.defaultModels],
  );
  const compareAvailable = useCompareAvailable(modelCtxKey);
  const compareEnabled = useCompareStore((s) => s.enabled) && compareAvailable;
  const comparePicked = useCompareStore((s) => s.models);
  const displayModelLabel = compareEnabled
    ? t('chat.compare.pillLabel', { picked: comparePicked.length, max: MAX_COMPARE_MODELS })
    : chatModelOptions.selectionLabel(t, displayModel) ??
    (displayModel
      ? (displayModel.modelFriendlyName || displayModel.modelName)
      : t('chat.aiModelsTooltip'));
  const handleModelSelect = useCallback(
    (model: ModelOverride | null) => {
      setSelectedModelForCtx(modelCtxKey, model);
    },
    [setSelectedModelForCtx, modelCtxKey],
  );

  // Reasoning effort indicator — mirrors ModelSelectorPanel's selector so the
  // toolbar shows what's actually applied without opening the panel, the same
  // way Claude's model picker shows "Sonnet 5 · High" inline.
  const activeModelSupportsReasoning = isModelReasoningCapable(modelCtxKey, displayModel);
  // A self-hosted model with no effort chosen does not think: the chip names no level.
  const activeModelIsLocal = isModelLocal(modelCtxKey, displayModel);
  const reasoningEffortOverride = settings.reasoningEffort[modelCtxKey] ?? null;
  const agentDefault = useChatStore((s) => s.settings.agentDefaultReasoningEffort[modelCtxKey] ?? null);
  const reasoningEffortLabel = activeModelSupportsReasoning
    ? getAppliedReasoningEffortLabel(t, {
        picked: reasoningEffortOverride,
        agentDefault,
        modelDefault: getModelDefaultReasoningEffort(modelCtxKey, displayModel),
        local: activeModelIsLocal,
      })
    : null;
  // The chip names the level the chat actually runs with ("High"), never "Default (High)".
  const appliedReasoningEffort = activeModelSupportsReasoning
    ? (reasoningEffortOverride ??
      agentDefault ??
      getModelDefaultReasoningEffort(modelCtxKey, displayModel) ??
      (activeModelIsLocal ? null : DEFAULT_REASONING_EFFORT))
    : null;
  const reasoningEffortLevelLabel = appliedReasoningEffort ? getReasoningEffortLabel(t, appliedReasoningEffort) : null;
  const modelProviderLabel = useMemo(() => {
    const raw = displayModel?.modelProvider?.trim();
    if (!raw) return null;
    const key = Object.keys(PROVIDER_FRIENDLY_NAMES).find((k) => k.toLowerCase() === raw.toLowerCase());
    return key ? PROVIDER_FRIENDLY_NAMES[key] : humanizeProviderKey(raw);
  }, [displayModel?.modelProvider]);
  const modelChipAriaLabel = !displayModel
    ? t('chat.aiModelsTooltip')
    : reasoningEffortLevelLabel
      ? t('chat.modelChip.ariaLabel', { name: displayModelLabel, effort: reasoningEffortLevelLabel })
      : t('chat.modelChip.ariaLabelNoEffort', { name: displayModelLabel });
  const modelChipTooltip = !displayModel || !modelProviderLabel
    ? displayModelLabel
    : reasoningEffortLevelLabel
      ? t('chat.modelChip.tooltip', { name: displayModelLabel, provider: modelProviderLabel, effort: reasoningEffortLevelLabel })
      : t('chat.modelChip.tooltipNoEffort', { name: displayModelLabel, provider: modelProviderLabel });
  const modelChipRef = useRef<HTMLButtonElement>(null);
  const modelPanelId = `chat-model-panel-${React.useId().replace(/:/g, '')}`;

  // Expansion panel view mode (inline vs overlay) from store
  const expansionViewMode = useChatStore((s) => s.expansionViewMode);
  const setExpansionViewMode = useChatStore((s) => s.setExpansionViewMode);

  // Active slot ID for regenerate/edit flows
  const activeSlotId = useChatStore((s) => s.activeSlotId);
  // The chat whose text this box holds. The chat page's last open chat stays active after the page unmounts, until
  // a box outside it has mounted, and that chat's unsent text is kept on it then: bound to it, such a box would
  // show that text as its own.
  const boxSlotId = startsNewChat ? null : activeSlotId;
  const composerInput = chatSlots.useComposerInput({
    composerRef,
    message,
    setMessage,
    slotId: boxSlotId,
    attachmentCount: uploadedFiles.filter((f) => f.status !== 'error').length,
    files: { list: uploadedFiles, set: setUploadedFiles },
  });
  // A chat a build always runs on the classic chat shows no "New agent harness" switch, as a project chat doesn't.
  const menuCapabilities = useMemo(
    () => (composerInput.classicOnly ? { ...plusMenuCapabilities, harness: undefined } : plusMenuCapabilities),
    [composerInput.classicOnly, plusMenuCapabilities],
  );
  // What the reader was writing when an edit or a regeneration took the box.
  const draftBeforeActionRef = useRef<BoxText | null>(null);
  const takeFilesBack = useCallback(
    (refs: AttachmentRef[]) => setFilesIn(chatFilesKey, (held) => [...refs.map(chipForStoredFile), ...held]),
    [chatFilesKey],
  );
  const giveBack = useGiveBack(message, setMessage, isInputFocused);
  const takeTextBack = useCallback((text: string, toEdit?: boolean) => {
    giveBack(text, toEdit);
    if (toEdit) setTimeout(() => composerRef.current?.focus(), 0);
  }, [giveBack]);
  useQueuedSendComposer(boxSlotId, message, takeTextBack, takeFilesBack, isActionMode);

  // Is the active slot currently streaming? The widget composer starts a new
  // chat, so a run left going on the chat page is not its run.
  const isStreaming = useChatStore((s) =>
    variant !== 'widget' && s.activeSlotId ? (s.slots[s.activeSlotId]?.isStreaming ?? false) : false
  );
  // Streaming a durable run that can still take a message (steering, T2).
  const canSteer = useChatStore((s) =>
    s.activeSlotId ? canSteerSlot(s.slots[s.activeSlotId]) : false
  );
  // True from the moment Stop is clicked until the run actually ends —
  // disables the stop button so a second click can't fire another cancel
  // POST / restart the grace timer (see `cancelStreamForSlot`).
  const isStopping = useChatStore((s) => {
    const slot = variant !== 'widget' && s.activeSlotId ? s.slots[s.activeSlotId] : undefined;
    return Boolean(slot?.stopping || slot?.remoteStopRequested);
  });
  // A run that outlived a reload is still this person's to stop: its Stop needs the id the loaded question carries.
  const remoteRunStoppable = useChatStore((s) => {
    const slot = variant !== 'widget' && s.activeSlotId ? s.slots[s.activeSlotId] : undefined;
    return isRemoteRunStoppable(slot);
  });
  // The run holds the composer: Stop replaces Send and submits wait.
  const runBusy = (isStreaming && !sendDuringRun) || remoteRunStoppable;

  /** Whether keyboard focus sat on Stop, so it can land in the editor rather than the page if Stop goes away. */
  const stopHadFocusRef = useRef(false);

  const handleStopStream = useCallback(() => {
    const sid = useChatStore.getState().activeSlotId;
    const slot = sid ? useChatStore.getState().slots[sid] : undefined;
    if (!sid || slot?.stopping || slot?.remoteStopRequested) return;
    cancelStreamForSlot(sid);
    toast.info(t('chat.toasts.stopStreamTitle'), {
      description: t('chat.toasts.stopStreamDescription'),
    });
  }, [t]);

  const handleToggleView = useCallback(() => {
    setExpansionViewMode(expansionViewMode === 'inline' ? 'overlay' : 'inline');
  }, [expansionViewMode, setExpansionViewMode]);

  // Once open, the Collections and All records dock is the chat composer: same surface, same toolbar, apps included.
  // Only its one-line resting state, its placeholder and the scope its question carries are its own.
  const showFullUI = variant === 'full' || isExpanded;
  // "Answer only from" applies wherever the turn reads knowledge: not the widget, not web search, not the search
  // view (its results page has its own filter row).
  const showComposerFilters =
    variant !== 'widget' &&
    composerFiltersOffered({
      isAgent: isAgentChat,
      agentKnowledgeDefaults,
      queryMode: settings.queryMode,
      searchMode: settings.mode === 'search',
    });
  // A new chat's filters belong to its place, so the assistant's never reach an agent's or a project's.
  const composerContextAgentId = isAgentChat ? (agentId ?? null) : null;
  const composerContextProjectId = isProjectChat ? (projectScope?.projectId ?? null) : null;
  useLayoutEffect(() => {
    useComposerFiltersStore
      .getState()
      .setNewChatContext({ agentId: composerContextAgentId, projectId: composerContextProjectId });
  }, [composerContextAgentId, composerContextProjectId]);
  const { key: composerFiltersKey } = useComposerFilters();
  useNewChatStartsEmpty(composerFiltersKey);
  const composerFiltersSet = useComposerFilterCount();
  const resolvedWidgetPlaceholder = widgetPlaceholder || resolvedPlaceholder;

  const isSearchMode = settings.mode === 'search' && !isAgentChat;
  const nothingOpen = useChatStore((s) => variant !== 'widget' && isPlainChat(s, s.activeSlotId, agentId) && picksAreClosed(s));
  const showsNothingOpen = nothingOpen && !isActionMode;
  const canAcceptDrop = !isRegenerateMode && !isSearchMode && settings.queryMode !== 'web-search';
  const composerFilters = variant === 'widget' ? widgetFilters : settings.filters;
  const selectedKbCount = selectedIds(composerFilters).length;
  // Agent and project chats narrow their own sources; there the menu only inserts mentions.
  const mentionSelection = isAgentChat || isProjectChat ? undefined : composerFilters;
  const onMentionSelectionChange = isAgentChat || isProjectChat ? undefined : variant === 'widget' ? setWidgetFilters : setFilters;
  // An agent's own sources come first in the @ menu, where their names are known here; a search still reaches every
  // source. A project's menu lists only the project's sources and files (`mentionOnlyUnder`).
  const mentionScopeDefaults = isAgentChat ? agentKnowledgeDefaults : null;
  const mentionOnlyUnder = useMemo(() => (isProjectChat && projectScope ? projectMentionRoots(projectScope) : null), [isProjectChat, projectScope]);
  const mentionProjectFiles = isProjectChat ? (projectScope?.linkedKnowledgeBaseId ?? null) : null;
  // What an agent or a project chat sends its question scoped to; plain chats carry theirs as `mentionSelection`.
  const composerSourceScope = isAgentChat
    ? (agentKnowledgeScope ?? agentKnowledgeDefaults)
    : isProjectChat
      ? (projectKnowledgeScope ?? projectScope.knowledgeDefaults)
      : null;
  const mentionSourceScope = useMemo(() => composerSourceScope && openSources(composerSourceScope), [composerSourceScope]);
  const mentionContext = useMemo<ComposerMentionContext>(() => {
    const preferredSources = mentionScopeDefaults
      ? selectedIds(mentionScopeDefaults).flatMap((id) => {
          const meta = collectionMetaCache[id];
          const name = collectionNamesCache[id] || meta?.name;
          if (!name) return [];
          return [{ id, name, nodeType: meta?.nodeType || 'app', connector: meta?.connector ?? '', extension: meta?.extension, mimeType: meta?.mimeType }];
        })
      : null;
    return {
      surface: variant === 'widget' ? 'widget' : 'chat',
      preferredSources,
      sourcesFirst: variant === 'widget',
      sourceScope: mentionSourceScope,
      onlyUnder: mentionOnlyUnder,
      projectFiles: mentionProjectFiles,
    };
  }, [mentionScopeDefaults, mentionSourceScope, mentionOnlyUnder, mentionProjectFiles, collectionMetaCache, collectionNamesCache, variant]);
  // A chip for a source outside the project (pasted, or written before the chat joined it) is named in the box and
  // left out of the send: the server would drop it without a word.
  const projectMentionScope = useMemo(() => (isProjectChat && projectScope ? projectScopeIds(projectScope) : null), [isProjectChat, projectScope]);
  const chipsInBox = useMemo(() => (projectMentionScope ? retainedMentions(message, mentions) : []), [projectMentionScope, message, mentions]);
  useNodePlaces(
    projectMentionScope ? chipsInBox.filter((node) => !projectMentionScope.has(node.id)).map(({ id, nodeType }) => ({ id, nodeType })) : []
  );
  const outsideProjectMentions = projectMentionScope
    ? chipsInBox.filter((node) => projectMentionPlace(node.id, projectMentionScope, collectionMetaCache) === 'outside')
    : [];
  // With Internal search off nothing searches a source the question names or the chat has selected: the box says so,
  // and turning it on stays the person's choice. An agent's sources, and a project's own that nobody narrowed, are not picks.
  const internalSearchOff =
    settings.queryMode === 'agent' &&
    !isSearchMode &&
    !plusMenuCapabilities.internalSearch &&
    plusMenuCapabilities.agentHasInternalSearch !== false;
  const sourcesPicked = isProjectChat
    ? projectKnowledgeScope !== null && hasAnyFilter(projectKnowledgeScope)
    : !isAgentChat && selectedKbCount > 0;
  const sourcesNotSearched =
    internalSearchOff &&
    (sourcesPicked || retainedMentions(message, mentions).length > 0);
  const agentResourcesCustomized =
    isAgentChat &&
    (agentKnowledgeScope !== null ||
      (agentStreamToolsSel !== null &&
        agentToolCatalogLen > 0 &&
        (agentStreamToolsSel.length === 0 || agentStreamToolsSel.length < agentToolCatalogLen)));

  const projectToolCatalogLen = projectScope?.toolCatalogFullNames.length ?? 0;
  const projectResourcesCustomized =
    isProjectChat &&
    (projectKnowledgeScope !== null ||
      (projectStreamToolsSel !== null &&
        projectToolCatalogLen > 0 &&
        (projectStreamToolsSel.length === 0 || projectStreamToolsSel.length < projectToolCatalogLen)));
  /** Scoped panel narrowed below its defaults (agent or project). */
  const scopedResourcesCustomized = isAgentChat ? agentResourcesCustomized : projectResourcesCustomized;

  /** Universal agent mode: tools explicitly customized OR connectors/collections selected. */
  const universalAgentResourcesCustomized =
    !usesScopedPanel && settings.queryMode === 'agent' && (universalAgentStreamTools !== null || selectedKbCount > 0);

  const showResourcesFilterBadge = usesScopedPanel
    ? scopedResourcesCustomized
    : settings.queryMode === 'agent'
      ? universalAgentResourcesCustomized
      : selectedKbCount > 0;

  /** True when universal agent tool data is loading (disable send while loading). */
  const isUniversalAgentLoading =
    !isAgentChat && settings.queryMode === 'agent' && universalAgentToolsLoading;
  const activeQueryConfig = getQueryModeConfig(settings.queryMode) ?? getQueryModeConfig('chat')!;
  /** Internal-search / chat modes: `settings.filters` drives the connectors & collections picker. */
  const hubFilterQueryMode =
    !usesScopedPanel && settings.queryMode !== 'agent' && settings.queryMode !== 'web-search';
  /** Assistant collections overlay is active (web search never uses this chrome). */
  const assistantCollectionsOverlayActive =
    !usesScopedPanel && isCollectionsPanelOpen && settings.queryMode !== 'web-search';
  /** This composer's own larger apps panel is showing. The view mode is shared chat state: on its own it does not say
   *  whether this composer opened it, and it outlives the composer that set it. */
  const ownOverlayOpen =
    expansionViewMode === 'overlay' && (assistantCollectionsOverlayActive || (usesScopedPanel && isAgentResourcesPanelOpen));
  const modeColors = activeQueryConfig.colors;
  const agentQueryToolbarConfig = getQueryModeConfig('agent')!;
  const agentStrategyToolbarColors = agentQueryToolbarConfig.colors;
  /** Agent-strategy or agent resources panel — chrome + outside click (agent chat only; no mode picker anymore). */
  const modeChromeOpen = isAgentChat
    ? isAgentStrategyPanelOpen || isAgentResourcesPanelOpen
    : usesScopedPanel
      ? isAgentResourcesPanelOpen
      : false;

  const dismissExpansionPanels = useCallback(() => {
    setIsPlusMenuOpen(false);
    setIsAgentStrategyPanelOpen(false);
    setIsCollectionsPanelOpen(false);
    setIsAgentResourcesPanelOpen(false);
    setIsModelPanelOpen(false);
    setShowUploadArea(false);
  }, []);

  const dismissExpansionPanelsRef = useRef(dismissExpansionPanels);
  useEffect(() => {
    dismissExpansionPanelsRef.current = dismissExpansionPanels;
  }, [dismissExpansionPanels]);

  // SLASH1/SLASH2: `/` at the start of the composer names a built-in or one of the user's commands.
  const commandCatalog = useCommandCatalog((s) => s.commands);
  const commandBodies = useCommandCatalog((s) => s.bodies);
  const [menuIndex, setMenuIndex] = useState(0);
  const [dismissedMenuText, setDismissedMenuText] = useState<string | null>(null);
  const [showAllBuiltins, setShowAllBuiltins] = useState(false);
  const [menuAnnouncement, setMenuAnnouncement] = useState<string | null>(null);
  const isAdmin = useUserStore(selectIsAdmin) === true;
  const mcpEnabled = useFeatureFlagsStore(selectMcpEnabled);
  const memoryEnabled = useFeatureFlagsStore(selectAgentHarnessResumeEnabled);
  const skillsEnabled = useFeatureFlagsStore(selectSkillsEnabled);
  // A finished last answer registers `/copy`'s handler; "Continue privately" registers `/fork`'s.
  const hasAnswer = useCommandStore((s) => Boolean(s.handlers[BUILTIN_BUS.copyLastAnswer]));
  const forkable = useCommandStore((s) => Boolean(s.handlers[BUILTIN_BUS.continuePrivately]));
  const workspaceHead = useWorkspaceHeads((s) => (draftConvId ? (s.heads[draftConvId]?.head ?? 0) : 0));
  const agentEditor = useChatStore((s) => Boolean(s.agentContextAccess?.canEdit));
  const answers = useBuiltinResults((s) => s.pairs[activeSlotId ?? NEW_CHAT_KEY] ?? 0);
  // Unknown (null) until the conversation loads: the server's 404 is the backstop.
  const notOwner = useChatStore((s) => (s.activeSlotId ? s.slots[s.activeSlotId]?.isOwner === false : false));
  const sandboxView = useSandboxViews((s) => (draftConvId ? s.views[draftConvId]?.view : undefined));
  // `/run` runs where the agent's next turn could run code: an agent chat, or the assistant's Agent mode (SD2).
  const runCode = runCodeOf(isAgentChat || settings.queryMode === 'agent', sandboxView);
  const agentEngineCount = useChatStore((s) => s.agentEngines.length);
  // `/engine` (SD5): an agent's chat chooses among the engines its profile lists; the assistant in Agent mode only.
  const engineChoice = isAgentChat
    ? agentEngineCount >= 2
      ? 'choose'
      : 'fixed'
    : settings.queryMode === 'agent'
      ? 'choose'
      : 'quickChat';
  // A chat with no message yet is on the harness when its first message will be (CMDUI2: `/engine` before it).
  const newChatNoMessage = useChatStore((s) => {
    const slot = s.activeSlotId ? s.slots[s.activeSlotId] : undefined;
    return !slot || (!slot.convId && slot.messages.length === 0 && !slot.isStreaming);
  });
  // A new agent chat's first turn runs on the harness when the agent needs it, or when the org's harness is on and
  // the person's switch is: the client then sends no `harness` field and the server routes the turn there. Never in
  // a project, which the server keeps on the classic loop (`project_scope`).
  const firstTurnOnHarness =
    newChatNoMessage &&
    (isAgentChat
      ? agentNeedsHarness || (harnessOffered && newHarness && projectScope === null)
      : chatHarnessField({
          queryMode: settings.queryMode,
          scopedAgent: false,
          offered: harnessOffered,
          conversation: 'new',
          chosen: newHarness,
          needsHarness: false,
        }).harness === 'durable');
  // "Work on a repository" (WP-26): the chat's own, on the agent harness, like `/engine`.
  const repoThreadAgent = useChatStore((s) => (s.activeSlotId ? s.slots[s.activeSlotId]?.threadAgentId : undefined));
  const repoSessionAgent = repoThreadAgent ?? agentId ?? undefined;
  const repoSession = useMemo(
    () => (draftConvId ? { ...(repoSessionAgent ? { agentId: repoSessionAgent } : {}), sessionId: draftConvId } : null),
    [draftConvId, repoSessionAgent],
  );
  // Never in a chat a build always runs on the classic chat: the harness would not serve it.
  const repoMenuEnabled =
    variant !== 'widget' &&
    (activeConversationHarness === 'durable' || firstTurnOnHarness) &&
    !notOwner &&
    !composerInput.classicOnly;
  const repoMenu = useRepositoryMenu({
    enabled: repoMenuEnabled,
    session: repoSession,
    agentId: agentId ?? null,
    agentChat: isAgentChat,
    engineChoice,
    running: isStreaming,
  });
  const repoReasonValues = useMemo(() => ({ repository: repoMenu.repository ?? '' }), [repoMenu.repository]);
  const repositoryMenuEntry = useMemo(() => {
    if (!repoMenuEnabled) return undefined;
    const command = findBuiltin('repo');
    const reason = repoBuiltinReason(repoMenu.reason);
    return {
      reason: command && reason ? builtinReasonText(t, command, reason, repoReasonValues) : null,
      onSelect: () => useRepositoryStore.getState().openPicker(),
    };
  }, [repoMenuEnabled, repoMenu.reason, repoReasonValues, t]);
  const repoChipShown = useRepositoryChipShown(repoSession, agentId ?? null) && repoMenuEnabled;
  // Run gates (WP-31 A): this message's dry run, plan approval and checks, where the repository menu is offered.
  const gatesEnabled = repoMenuEnabled;
  const gateTurn = useRunGatesStore((s) => s.turn);
  const setGate = useRunGatesStore((s) => s.set);
  const agentGates = useChatStore((s) => (isAgentChat ? s.agentGates : null));
  const gatesMenuEntry = useMemo(
    () => (gatesEnabled ? { turn: gateTurn, locks: agentGateLocks(agentGates), onToggle: setGate } : undefined),
    [gatesEnabled, gateTurn, agentGates, setGate],
  );
  const gateChipsShown = useRunGateChipsShown(gatesEnabled, isAgentChat);
  useEffect(() => {
    // Only the agent harness serves a gate: a chat it does not serve sends none.
    if (!gatesEnabled) useRunGatesStore.getState().clear();
  }, [gatesEnabled]);
  const pendingEngineShown = useChatStore(
    (s) => newChatNoMessage && s.pendingCodingEngine !== null && s.pendingCodingEngine.agentId === (agentId ?? null),
  );
  const refreshRepoMenu = repoMenu.refresh;
  const typingSlash = harnessOn && message.startsWith('/');
  useEffect(() => {
    if (isPlusMenuOpen || isMobilePlusMenuOpen || typingSlash) refreshRepoMenu();
  }, [isPlusMenuOpen, isMobilePlusMenuOpen, typingSlash, refreshRepoMenu]);
  const builtinContext = useMemo<BuiltinContext>(
    () => ({
      running: isStreaming,
      conversation: draftConvId !== null,
      answer: hasAnswer,
      harness: activeConversationHarness === 'durable' || firstTurnOnHarness,
      forkable,
      reasoningModel: activeModelSupportsReasoning,
      planStrategy: isAgentChat && !agentNeedsHarness,
      mcp: mcpEnabled,
      knowledge: variant !== 'widget' && (isAgentChat ? agentHasInternalSearch : settings.queryMode !== 'web-search'),
      memory: memoryEnabled,
      skills: skillsEnabled,
      workspace: workspaceHead > 0,
      agentChat: isAgentChat,
      agentEditor,
      answers,
      notOwner,
      runCode,
      engineChoice,
      repo: repoMenu.reason,
    }),
    [
      isStreaming,
      draftConvId,
      hasAnswer,
      activeConversationHarness,
      firstTurnOnHarness,
      forkable,
      activeModelSupportsReasoning,
      isAgentChat,
      agentNeedsHarness,
      mcpEnabled,
      variant,
      agentHasInternalSearch,
      settings.queryMode,
      memoryEnabled,
      skillsEnabled,
      workspaceHead,
      agentEditor,
      answers,
      notOwner,
      runCode,
      engineChoice,
      repoMenu.reason,
    ],
  );
  // `/` commands came with the agent harness: off for the org, a message starting with `/` is sent as typed (ADR-OPS-08).
  const commandState = useMemo<ReturnType<typeof composerCommandState>>(
    () =>
      harnessOn
        ? composerCommandState(message, commandCatalog, commandBodies, {
            reason: (command) => builtinReason(command, builtinContext),
            showAll: showAllBuiltins,
          })
        : { phase: 'none' },
    [harnessOn, message, commandCatalog, commandBodies, builtinContext, showAllBuiltins],
  );
  const slashMenuOpen = commandState.phase === 'menu' && dismissedMenuText !== message;
  const slashEntries = commandState.phase === 'menu' ? commandState.entries : [];
  const activeCommandName = commandState.phase === 'args' ? commandState.command.name : null;
  const commandBlocked =
    commandState.phase === 'args' && commandState.preview !== null && !commandState.preview.ok;
  // Cleared only when set, as the mentions above: a call on every keystroke queues a render per key even when it keeps
  // the value, and fast typing then trips React's nested-update limit.
  const commandMenuRef = useRef({ menuAnnouncement, showAllBuiltins });
  commandMenuRef.current = { menuAnnouncement, showAllBuiltins };
  useEffect(() => {
    if (harnessOn && message.startsWith('/')) void useCommandCatalog.getState().load();
    if (commandMenuRef.current.menuAnnouncement !== null) setMenuAnnouncement(null);
    if (message === '' && commandMenuRef.current.showAllBuiltins) setShowAllBuiltins(false);
  }, [harnessOn, message]);
  useEffect(() => {
    if (activeCommandName) void useCommandCatalog.getState().loadBody(activeCommandName);
  }, [activeCommandName]);
  // Whether `/diff`, `/undo` and `/review` apply: asked only once `/` is typed, never on chat open (O8).
  const typingCommand = message.startsWith('/');
  const threadAgentId = useChatStore((s) => (s.activeSlotId ? s.slots[s.activeSlotId]?.threadAgentId : undefined));
  useEffect(() => {
    if (!typingCommand || !draftConvId || activeConversationHarness !== 'durable') return;
    const owner = threadAgentId ?? agentId;
    void useWorkspaceHeads.getState().load({ ...(owner ? { agentId: owner } : {}), sessionId: draftConvId });
    void useSandboxViews.getState().load({ ...(owner ? { agentId: owner } : {}), sessionId: draftConvId });
  }, [typingCommand, draftConvId, activeConversationHarness, threadAgentId, agentId]);
  const slashQuery = commandState.phase === 'menu' ? commandState.query : null;
  useEffect(() => setMenuIndex(0), [slashQuery]);

  /** Runs a built-in with the same actions its buttons use (SLASH2); never sent, never steered. */
  const runBuiltinCommand = (command: BuiltinCommand, args: string, as: string = command.name) => {
    composerRef.current?.clear();
    const state = useChatStore.getState();
    const slot = state.activeSlotId ? state.slots[state.activeSlotId] : undefined;
    const rowKey = state.activeSlotId ?? NEW_CHAT_KEY;
    void runBuiltin(command, args, {
      t,
      rowKey,
      afterPairs: useBuiltinResults.getState().pairs[rowKey] ?? 0,
      slot,
      agentId: slot?.threadAgentId ?? agentId ?? null,
      running: isStreaming,
      harness: activeConversationHarness === 'durable',
      isAdmin,
      models: state.settings.availableModels[modelCtxKey]?.models ?? [],
      currentModel: displayModel,
      selectModel: handleModelSelect,
      setEffort: (effort) => state.setReasoningEffortForCtx(modelCtxKey, effort),
      setStrategy: setAgentStrategy,
      modeLabel: t(activeQueryConfig.toolbarLabel),
      openModelPanel: () => {
        dismissExpansionPanels();
        setIsModelPanelOpen(true);
      },
      openKnowledgePanel: () => {
        dismissExpansionPanels();
        if (usesScopedPanel) setIsAgentResourcesPanelOpen(true);
        else setIsCollectionsPanelOpen(true);
      },
      knowledgeSelection: selectedCollections.map((c) => c.name),
      stop: handleStopStream,
      navigate: (href) => router.push(href),
      isMobile,
    }, as);
  };

  // An empty chat has no message list: its built-in rows show above the composer (SLASH2 §3).
  const emptyChat = useChatStore((s) => {
    const slot = s.activeSlotId ? s.slots[s.activeSlotId] : undefined;
    return !slot || (slot.messages.length === 0 && !slot.isStreaming);
  });
  const ownRows = useBuiltinRows(activeSlotId ?? NEW_CHAT_KEY);
  const emptyChatRows = variant === 'full' && emptyChat ? ownRows : NO_ROWS;

  const selectCommand = (entry: MenuEntry) => {
    if (entry.kind === 'more') {
      setShowAllBuiltins(true);
      return;
    }
    if (entry.kind === 'builtin') {
      if (entry.reason) {
        setMenuAnnouncement(builtinReasonText(t, entry.command, entry.reason, repoReasonValues));
        return;
      }
      if (!takesArgsFirst(entry.command)) {
        runBuiltinCommand(entry.command, '', entry.alias);
        return;
      }
    }
    setMessage(`/${entry.command.name} `);
    setTimeout(() => composerRef.current?.focus(), 0);
  };

  // Build selected collections from store (roots → apps API; record groups → kb API).
  // Includes connector metadata so pills show the right icon per source type.
  // In agent mode, read from the effective agent knowledge scope instead of settings.filters.
  // In regenerate mode, read from the original message's appliedFilters (locked, non-removable).
  const regenAppliedFilters = isRegenerateMode && activeMessageAction?.type === 'regenerate'
    ? activeMessageAction.appliedFilters
    : undefined;

  const pillSource: ChatKnowledgeFilters | null | undefined = isAgentChat
    ? (agentKnowledgeScope ?? agentKnowledgeDefaults)
    : isProjectChat
      ? (projectKnowledgeScope ?? projectScope.knowledgeDefaults)
      : composerFilters;
  // The pills name folders and records; nothing else may have looked them up yet.
  useSelectionPlaces(pillSource ?? { apps: [], kb: [] });

  const selectedCollections = useMemo(() => {
    // Regenerate mode: derive pills directly from the original message's appliedFilters nodes
    // (they carry name + connector already, so no cache lookup needed).
    if (regenAppliedFilters) {
      return [
        ...regenAppliedFilters.apps.map((node) => ({
          id: node.id,
          name: node.name,
          kind: (node.nodeType === 'app' ? 'connector' : 'collection') as 'connector' | 'collection',
          connectorType: node.connector ? resolveConnectorType(node.connector) : undefined,
        })),
        ...regenAppliedFilters.kb.map((node) => ({
          id: node.id,
          name: node.name,
          kind: 'collection' as const,
          connectorType: node.connector ? resolveConnectorType(node.connector) : undefined,
        })),
        ...BELOW_APP_KEYS.flatMap((bucket) =>
          (regenAppliedFilters[bucket] ?? []).map((node) => ({
            id: node.id,
            name: bucket === 'recordsExact' ? t('chat.selectedAlone', { name: node.name }) : node.name,
            kind: selectedNodeKind(bucket, node.nodeType),
            nodeType: node.nodeType,
            connector: node.connector,
            extension: node.extension,
            mimeType: node.mimeType,
          }))
        ),
      ];
    }

    if (!isAgentChat && settings.queryMode === 'web-search') {
      return [];
    }

    const source: ChatKnowledgeFilters | null | undefined = isAgentChat
      ? (agentKnowledgeScope ?? agentKnowledgeDefaults)
      : isProjectChat
        ? (projectKnowledgeScope ?? projectScope.knowledgeDefaults)
        : composerFilters;
    const hubApps = source?.apps ?? [];
    const groups = source?.kb ?? [];
    // Nodes named with @ scope the message they are sent with; they show here too until then.
    const scoped = new Set(selectedIds(source ?? { apps: [], kb: [] }));
    const embedded = mentions
      .filter((node) => !scoped.has(node.id))
      .map((node) => {
        const bucket = bucketFor(node.nodeType);
        return {
          id: node.id,
          name: node.name,
          kind: selectedNodeKind(bucket, node.nodeType),
          nodeType: node.nodeType,
          connector: node.connector || undefined,
          connectorType: bucket === 'apps' && node.connector ? resolveConnectorType(node.connector) : undefined,
          extension: node.extension ?? undefined,
          mimeType: node.mimeType ?? undefined,
        };
      });
    const belowAppLevel = BELOW_APP_KEYS.flatMap((bucket) =>
      (source?.[bucket] ?? []).map((id) => {
        const meta = collectionMetaCache[id];
        const name = sourceDisplayName(t, collectionNamesCache[id] || meta?.name, meta);
        return {
          id,
          name: bucket === 'recordsExact' ? t('chat.selectedAlone', { name }) : name,
          kind: selectedNodeKind(bucket, meta?.nodeType),
          nodeType: meta?.nodeType,
          connector: meta?.connector,
          extension: meta?.extension ?? undefined,
          mimeType: meta?.mimeType ?? undefined,
        };
      })
    );
    // A source with no name yet (a project's, saved without one) says it is loading, never its id; one that can't be
    // opened says so, whatever name was known before.
    const chipName = (id: string, meta: CollectionMeta | undefined) => sourceDisplayName(t, collectionNamesCache[id] || meta?.name, meta, 'Collection');
    return [
      ...hubApps.map((id) => {
        const meta = collectionMetaCache[id];
        const isConnector = meta?.nodeType === 'app';
        return {
          id,
          name: chipName(id, meta),
          kind: (isConnector ? 'connector' : 'collection') as 'connector' | 'collection',
          nodeType: meta?.nodeType || (isConnector ? 'app' : 'kb'),
          connector: meta?.connector,
          connectorType: meta?.connector ? resolveConnectorType(meta.connector) : undefined,
        };
      }),
      ...groups.map((id) => {
        const meta = collectionMetaCache[id];
        return {
          id,
          name: chipName(id, meta),
          kind: 'collection' as const,
          nodeType: meta?.nodeType || 'kb',
          connector: meta?.connector,
          connectorType: meta?.connector ? resolveConnectorType(meta.connector) : undefined,
        };
      }),
      ...belowAppLevel,
      ...embedded,
    ];
  }, [
    mentions,
    regenAppliedFilters,
    isAgentChat,
    isProjectChat,
    projectKnowledgeScope,
    projectScope,
    agentKnowledgeScope,
    agentKnowledgeDefaults,
    composerFilters,
    settings.queryMode,
    collectionNamesCache,
    collectionMetaCache,
    t,
  ]);

  // Shown while a filter panel is open too, so what is chosen stays in view as it changes.
  // The universal agent's hand-picked actions and MCP tools, shown beside the sources.
  const selectedToolGroups = useSelectedToolGroups(
    !isAgentChat && !isProjectChat && !isRegenerateMode && variant !== 'widget' && settings.queryMode === 'agent'
  );
  const hasExtraFilterChips = useHasExtraFilterChips();
  const showSelectedCollectionsRow = selectedCollections.length > 0 || selectedToolGroups.length > 0;

  /**
   * The apps button's dot says the sources or tools are narrowed. Sources shown as chips already say it, so the dot
   * stays only for what has no chip: narrowed actions and MCP tools (or a narrowing that left no source).
   */
  const sourcesShownAsChips = selectedCollections.length > 0;
  const scopedToolsCustomized = isAgentChat
    ? agentStreamToolsSel !== null &&
      agentToolCatalogLen > 0 &&
      (agentStreamToolsSel.length === 0 || agentStreamToolsSel.length < agentToolCatalogLen)
    : isProjectChat &&
      projectStreamToolsSel !== null &&
      projectToolCatalogLen > 0 &&
      (projectStreamToolsSel.length === 0 || projectStreamToolsSel.length < projectToolCatalogLen);
  const scopedKnowledgeCustomized = isAgentChat ? agentKnowledgeScope !== null : isProjectChat && projectKnowledgeScope !== null;
  const showAppsButtonDot = usesScopedPanel
    ? scopedToolsCustomized || (scopedKnowledgeCustomized && !sourcesShownAsChips)
    : settings.queryMode === 'agent'
      ? universalAgentStreamTools !== null || (selectedKbCount > 0 && !sourcesShownAsChips)
      : selectedKbCount > 0 && !sourcesShownAsChips;

  const handleRemoveCollection = useCallback(
    (id: string) => {
      // Removing an embedded node's chip leaves its name in the text as plain words.
      if (mentions.some((node) => node.id === id)) {
        setMentions((prev) => prev.filter((node) => node.id !== id));
        setMessage((prev) => unembedMention(prev, mentions, id));
        const scope = isAgentChat
          ? (agentKnowledgeScope ?? agentKnowledgeDefaults)
          : isProjectChat
            ? (projectKnowledgeScope ?? projectScope.knowledgeDefaults)
            : composerFilters;
        // Only embedded, not yet in the scope: there is nothing there to take it out of.
        if (!selectedIds(scope ?? { apps: [], kb: [] }).includes(id)) return;
      }
      if (isAgentChat) {
        const next = removeSelected(agentKnowledgeScope ?? agentKnowledgeDefaults, id);
        // Back at the agent's own sources: nothing is narrowed any more.
        setAgentKnowledgeScope(sameSelection(next, agentKnowledgeDefaults) ? null : next);
      } else if (isProjectChat) {
        setProjectKnowledgeScope(removeSelected(projectKnowledgeScope ?? projectScope.knowledgeDefaults, id));
      } else if (variant === 'widget') {
        setWidgetFilters(removeSelected(widgetFilters, id));
      } else {
        setFilters(removeSelected(settings.filters, id));
      }
    },
    [
      isAgentChat,
      isProjectChat,
      agentKnowledgeScope,
      agentKnowledgeDefaults,
      setAgentKnowledgeScope,
      projectKnowledgeScope,
      projectScope,
      setProjectKnowledgeScope,
      variant,
      widgetFilters,
      settings.filters,
      setFilters,
      mentions,
      composerFilters,
    ]
  );

  // The compact overflow menu's glyphs follow the active query mode. The toolbar itself is the brand emerald at
  // every width (toolbarIconColor), so a phone's +, More and mic match the desktop's.
  const activeIconColor = isSearchMode
    ? 'var(--mode-search-icon)'
    : modeColors.icon;
  const toolbarIconColor = isSearchMode ? 'var(--mode-search-icon)' : 'var(--emerald-a11)';

  const activeToggleColor = isSearchMode
    ? 'var(--mode-search-toggle)'
    : modeColors.toggle;

  // ── Files of the question being edited ───────────────────────────
  const leaveEditFiles = useCallback((keepNew: boolean) => {
    // Files picked while editing that the edit did not send are of no use: drop them.
    for (const file of keepNew ? [] : filesIn(editFilesKey)) {
      if (file.existing) continue;
      stopUpload(file.id);
      if (file.status === 'uploaded' && file.ref?.recordId) onDeleteFile?.(file.ref.recordId);
    }
    setFilesIn(editFilesKey, []);
  }, [editFilesKey, onDeleteFile]);

  const enterEditFiles = useCallback((stored: AttachmentRef[]) => {
    leaveEditFiles(false);
    setFilesIn(editFilesKey, stored.map(chipForStoredFile));
    setShowUploadArea(false);
  }, [editFilesKey, leaveEditFiles]);
  const leaveEditFilesRef = useRef(leaveEditFiles);
  useEffect(() => {
    leaveEditFilesRef.current = leaveEditFiles;
  });

  // ── Message action command handlers ──────────────────────────────
  // Both handlers are registered on the global command bus (useCommandStore) so
  // ChatResponse / MessageActions can trigger them without prop drilling.

  // Regenerate: closes all panels, sets activeMessageAction, and pre-fills the
  // textarea with the original question text (dispatched from message-actions.tsx
  // as { messageId, text: question }).
  const stashDraftBeforeAction = useCallback(() => {
    if (activeMessageAction) return;
    draftBeforeActionRef.current = { text: message, mentions, quote: quotedExcerpt, quoteTruncated: quotedExcerptTruncated };
  }, [activeMessageAction, mentions, message, quotedExcerpt, quotedExcerptTruncated]);

  /** The action is over, sent or not: what the reader was writing before it is back in the box, after what `stays`. */
  const putBackDraft = useCallback((stays?: BoxText) => {
    const saved = draftBeforeActionRef.current;
    draftBeforeActionRef.current = null;
    const quoted = stays?.quote ? stays : saved;
    setMessage(onLines(stays?.text ?? '', saved?.text ?? ''));
    setMentions([...(stays?.mentions ?? []), ...(saved?.mentions ?? [])]);
    setQuotedExcerpt(quoted?.quote ?? null);
    setQuotedExcerptTruncated(quoted?.quoteTruncated ?? false);
  }, []);

  const applyQuotedPayload = useCallback((text: string | undefined | null, quotedFromPayload?: string) => {
    const parsed = parseQuotedSelection(text ?? '');
    const excerpt = quotedFromPayload ?? parsed.excerpt;
    setQuotedExcerpt(excerpt);
    setQuotedExcerptTruncated(false);
    return excerpt ? parsed.question : (text ?? '');
  }, []);

  const handleShowRegenBar = useCallback((payload?: unknown) => {
    if (typeof payload !== 'object' || payload === null) return;
    const { messageId, text, appliedFilters, slotId } = payload as {
      messageId: string;
      text?: string;
      appliedFilters?: AppliedFilters;
      slotId?: string;
    };
    if (!messageId) return;
    // Regenerate re-runs the question at once. Only a reply that holds a question card opens the bar: its answers
    // can be changed there before the run.
    const targetSlotId = slotId ?? useChatStore.getState().activeSlotId;
    const targetSlot = targetSlotId ? useChatStore.getState().slots[targetSlotId] : undefined;
    if (targetSlotId && targetSlot && !replyHoldsQuestionCard(targetSlot, messageId)) {
      if (targetSlot.isStreaming || targetSlot.stopping) return;
      dismissExpansionPanels();
      useChatStore.getState().setRegenAnswers(null);
      streamRegenerateForSlot(targetSlotId, messageId, undefined, appliedFiltersToApi(appliedFilters, isAgentChat));
      return;
    }
    dismissExpansionPanels();
    setRegenModelOverride(null);
    leaveEditFiles(false);
    useChatStore.getState().setRegenAnswers(null);
    stashDraftBeforeAction();
    setActiveMessageAction({ type: 'regenerate', messageId, appliedFilters, ...(slotId ? { slotId } : {}) });
    // Pre-fill the field so the user can see what will be regenerated (shown dimmed/disabled)
    setMessage(applyQuotedPayload(text));
  }, [applyQuotedPayload, dismissExpansionPanels, isAgentChat, leaveEditFiles, stashDraftBeforeAction]);

  // Edit query: same as regenerate but the textarea is editable so the user can
  // amend the question before resending. Also focuses the textarea immediately.
  const handleShowEditQuery = useCallback((payload?: unknown) => {
    if (
      typeof payload !== 'object' ||
      payload === null ||
      typeof (payload as Record<string, unknown>).messageId !== 'string'
    ) return;
    const { messageId, text, appliedFilters, attachments, slotId } = payload as {
      messageId: string;
      text: string;
      appliedFilters?: AppliedFilters;
      attachments?: AttachmentRef[];
      slotId?: string;
    };
    dismissExpansionPanels();
    setRegenModelOverride(null);
    useChatStore.getState().setRegenAnswers(null);
    enterEditFiles(attachments ?? []);
    stashDraftBeforeAction();
    setActiveMessageAction({ type: 'editQuery', messageId, text, appliedFilters, attachments, ...(slotId ? { slotId } : {}) });
    // Populate the field with the original question so the user can edit it, each source it named as its chip.
    const restored = withSourceChips(applyQuotedPayload(text), appliedFilters);
    setMentions(restored.mentions);
    setMessage(restored.text);
    setTimeout(() => composerRef.current?.focus(), 0);
  }, [applyQuotedPayload, dismissExpansionPanels, enterEditFiles, stashDraftBeforeAction]);

  const handleShowQuoteBar = useCallback((payload?: unknown) => {
    if (typeof payload !== 'object' || payload === null) return;
    const { text, truncated } = payload as { text?: string; truncated?: boolean };
    const excerpt = typeof text === 'string' ? text.trim() : '';
    if (!excerpt) return;
    dismissExpansionPanels();
    if (expandable) setIsExpanded(true);
    const leavingAction = Boolean(activeMessageAction);
    leaveEditFiles(false);
    setActiveMessageAction(null);
    setRegenModelOverride(null);
    useChatStore.getState().setRegenAnswers(null);
    if (leavingAction) putBackDraft();
    setQuotedExcerpt(excerpt);
    setQuotedExcerptTruncated(Boolean(truncated));
    setTimeout(() => composerRef.current?.focus(), 0);
  }, [activeMessageAction, dismissExpansionPanels, expandable, leaveEditFiles, putBackDraft]);

  const handleDismissQuote = useCallback(() => {
    setQuotedExcerpt(null);
    setQuotedExcerptTruncated(false);
  }, []);

  // Dismissing either action clears the pill bar and puts the reader's own text back.
  const handleDismissAction = useCallback(() => {
    leaveEditFiles(false);
    setActiveMessageAction(null);
    setRegenModelOverride(null);
    useChatStore.getState().setRegenAnswers(null);
    putBackDraft();
  }, [leaveEditFiles, putBackDraft]);

  // A suggested next step lands here to be edited or sent by the person; it is never sent for them (UX5 FU-6).
  const handleFillComposer = useCallback((payload?: unknown) => {
    const text = typeof payload === 'object' && payload !== null ? (payload as { text?: unknown }).text : undefined;
    if (typeof text !== 'string') return;
    setActiveMessageAction(null);
    setRegenModelOverride(null);
    setMessage(text);
    setTimeout(() => composerRef.current?.focus(), 0);
  }, []);
  // While the bar is open, the reply's question card can be answered again (ChatResponse reads this).
  const regenTargetMessageId = activeMessageAction?.type === 'regenerate' ? activeMessageAction.messageId : null;
  useEffect(() => {
    useChatStore.getState().setRegenTargetMessageId(regenTargetMessageId);
    return () => useChatStore.getState().setRegenTargetMessageId(null);
  }, [regenTargetMessageId]);

  // Register showRegenBar / showEditQuery / showQuoteBar commands
  useEffect(() => {
    const { register, unregister } = useCommandStore.getState();
    register('showRegenBar', handleShowRegenBar);
    register('showEditQuery', handleShowEditQuery);
    register('showQuoteBar', handleShowQuoteBar);
    register(FILL_COMPOSER_COMMAND, handleFillComposer);
    return () => {
      unregister('showRegenBar');
      unregister('showEditQuery');
      unregister('showQuoteBar');
      unregister(FILL_COMPOSER_COMMAND);
    };
  }, [handleShowRegenBar, handleShowEditQuery, handleShowQuoteBar, handleFillComposer]);

  // An edit whose sources are asked about again. `words` and `files`: as they are now, since they can still be changed
  // meanwhile. `open`: not closed yet; `left`: closed by a switch to another chat or with the box itself, not by the person.
  const askingSourcesRef = useRef<{
    action: NonNullable<ActiveMessageAction>;
    words: string;
    files: AttachmentRef[];
    mentionIds: string[];
    open: boolean;
    left: boolean;
  } | null>(null);

  /** Another chat opens, or the box goes: an edit whose sources are asked about is given back then, with its files. */
  const leaveEdit = useCallback(() => {
    const asking = askingSourcesRef.current;
    const waits = asking?.open === true;
    if (waits) {
      asking.left = true;
      // Only what is uploaded can wait with the edit's words.
      for (const file of filesIn(editFilesKey)) if (file.status === 'uploading') stopUpload(file.id);
    }
    leaveEditFilesRef.current(waits);
  }, [editFilesKey]);

  // Dismiss message action on slot switch
  useEffect(() => {
    leaveEdit();
    setActiveMessageAction(null);
    setRegenModelOverride(null);
    setTextPreviewFileId(null);
    if (!persistDraft) {
      setQuotedExcerpt(null);
      setQuotedExcerptTruncated(false);
    }
  }, [activeSlotId, persistDraft, leaveEdit]);

  // ── Execute message action (regenerate or edit query) ──
  // Runs the action as the box is by then, after its sources were asked about again.
  const runActionRef = useRef<(asked: NonNullable<ActiveMessageAction>) => void>(() => undefined);
  const editWords = useCallback(() => {
    const words = stripMentionPads(message, retainedMentions(message, mentions)).trim();
    return quotedExcerpt ? formatQuotedSelection(quotedExcerpt, words) : words;
  }, [message, mentions, quotedExcerpt]);
  const editMentionIds = useCallback(() => retainedMentions(message, mentions).map((node) => node.id), [message, mentions]);
  const executeMessageAction = useCallback((sourcesAsked = false) => {
    if (!activeMessageAction || askingSourcesRef.current?.action === activeMessageAction) return;

    const isEdit = activeMessageAction.type === 'editQuery';
    const af = activeMessageAction.appliedFilters;
    const nextQuery = isEdit ? editWords() : '';
    // An empty edit has no question to answer; stay in edit mode so the text can be fixed.
    if (isEdit && !nextQuery.trim()) return;
    const modelOverride = regenModelOverride ?? undefined;
    // The question's Author goes with it again, as Ask again sends it (`appliedFiltersToApi`).
    const originalFilters = appliedFiltersToApi(af, isAgentChat);
    // Only what changed is sent; an unchanged edit is a plain regenerate.
    const storedFiles = isEdit ? (activeMessageAction.attachments ?? []) : [];
    const editedFiles = uploadedRefs(uploadedFiles);
    const filesChanged = isEdit && !sameFiles(editedFiles, storedFiles);
    const textChanged = isEdit && nextQuery !== activeMessageAction.text.trim();
    const edit = textChanged || filesChanged
      ? { query: nextQuery, ...(filesChanged ? { attachments: editedFiles } : {}) }
      : undefined;
    // An answer in an agent thread or a private thread is re-asked on its own slot, an Edit as a Regenerate.
    const regenSlotId = activeMessageAction.slotId ?? activeSlotId;
    if (edit && regenSlotId && !sourcesAsked) {
      const state = useChatStore.getState();
      const asked = originalFilters ?? state.settings.filters;
      if (isPlainChat(state, regenSlotId) && !looksInNoSource(state, regenSlotId) && nothingOpenIn(asked, state.collectionMetaCache)) {
        // Access can be given back: asked once more while the edit is still open, and refused only if it still can't.
        const asking = { action: activeMessageAction, words: nextQuery, files: editedFiles, mentionIds: editMentionIds(), open: true, left: false };
        // As chosen in the chat it was written in, whatever is open once the check ends.
        const extras = requestExtrasOf();
        const { gates } = turnGatesField(useRunGatesStore.getState().turn, agentGates);
        askingSourcesRef.current = asking;
        void askedAgainHere(asked, regenSlotId).then((here) => {
          if (askingSourcesRef.current === asking) askingSourcesRef.current = null;
          if (here && !asking.left) {
            runActionRef.current(activeMessageAction);
            return;
          }
          const switched = asking.left || (asking.open && useChatStore.getState().activeSlotId !== activeSlotId);
          if (!activeSlotId || !switched) return;
          // The switch closed the edit: it waits in the chat it was written in, its words in the box, or above it with
          // its files, since the box takes back words only.
          if (asking.files.length > 0) {
            giveBackWithFiles(
              activeSlotId,
              {
                query: asking.words,
                attachments: asking.files,
                mentionIds: asking.mentionIds,
                requestExtras: extras,
                ...(gates ? { turn: { gates } } : {}),
              },
              t('chat.notSentChatChanged')
            );
          } else giveBackText(activeSlotId, asking.words);
        });
        return;
      }
    }
    if (edit && regenSlotId && refusesToAskAgain(regenSlotId, originalFilters)) {
      if (filesIn(chatFilesKey).length + uploadedFiles.length > CHAT_ATTACHMENT_MAX_FILES) {
        // More than one message takes: the edit stays open, with the reader's own files still waiting.
        toast.error(t('chat.attachments.tooManyFiles', { max: CHAT_ATTACHMENT_MAX_FILES }));
        return;
      }
      // Nothing is sent: the words and files stay in the box as a question of their own, the words before the text and
      // the files after the files the reader had there.
      setFilesIn(chatFilesKey, (held) => [...held, ...uploadedFiles]);
      setFilesIn(editFilesKey, []);
      setShowUploadArea(false);
      setActiveMessageAction(null);
      setRegenModelOverride(null);
      putBackDraft({ text: message, mentions, quote: quotedExcerpt, quoteTruncated: quotedExcerptTruncated });
      return;
    }
    // The files picked for the edit now belong to the question; what the reader had attached and written returns.
    leaveEditFiles(true);
    setActiveMessageAction(null);
    setRegenModelOverride(null);
    putBackDraft();
    if (regenSlotId) {
      const target = [regenSlotId, activeMessageAction.messageId, modelOverride, originalFilters] as const;
      // Kept until the re-run ends, so the card shows the answers it is running with.
      const regenAnswers = useChatStore.getState().regenAnswers;
      const answers =
        !isEdit && regenAnswers?.messageId === activeMessageAction.messageId ? regenAnswers.message : undefined;
      if (edit) streamRegenerateForSlot(...target, edit);
      else if (answers) streamRegenerateForSlot(...target, undefined, answers);
      else streamRegenerateForSlot(...target);
    }
  }, [activeMessageAction, regenModelOverride, activeSlotId, editWords, editMentionIds, message, mentions, quotedExcerpt, quotedExcerptTruncated, uploadedFiles, chatFilesKey, editFilesKey, leaveEditFiles, putBackDraft, isAgentChat, agentGates, t]);
  useEffect(() => {
    const asking = askingSourcesRef.current;
    if (asking) asking.open = asking.action === activeMessageAction;
    if (asking?.open) Object.assign(asking, { words: editWords(), files: uploadedRefs(uploadedFiles), mentionIds: editMentionIds() });
    runActionRef.current = (asked) => {
      // A file added meanwhile is still on its way: the edit stays open, as when it is submitted.
      if (activeMessageAction === asked && !waitForUploads()) executeMessageAction(true);
    };
  });

  // Submitting the reopened question card regenerates as the bar's button does, with the bar's model.
  useEffect(() => {
    const { register, unregister } = useCommandStore.getState();
    register('runRegenerate', () => executeMessageAction());
    return () => unregister('runRegenerate');
  }, [executeMessageAction]);

  const submitRef = useRef<((e: React.SyntheticEvent) => void) | null>(null);

  const handleSubmit = (e: React.SyntheticEvent) => {
    e.preventDefault();

    if (isListening) stopSpeech();

    // A built-in is never sent and never steered into a running task (SLASH2 §2.3).
    if (commandState.phase === 'builtin' && !activeMessageAction) {
      const { command, typed, args, reason } = commandState;
      if (reason) {
        setMenuAnnouncement(builtinReasonText(t, command, reason, repoReasonValues));
        return;
      }
      // A prompt command (`/review`, `/init`) goes as the next message; the server expands it (SLASH1 D2).
      if (!isPromptBuiltin(command)) {
        if (!(takesArgsFirst(command) && !args.trim())) runBuiltinCommand(command, args, typed);
        return;
      }
    }
    if (commandBlocked) return;
    if (harnessOn && !secretCleared.current && findPastedSecrets(message).length > 0) {
      setSecretFound(true);
      return;
    }
    secretCleared.current = false;
    const sid = variant === 'widget' ? null : useChatStore.getState().activeSlotId;
    const liveSlot = sid ? useChatStore.getState().slots[sid] : undefined;
    if (sid && canSteerSlot(liveSlot) && !activeMessageAction) {
      // A /command never joins a running task (SLASH1 D5): it runs as the next turn.
      if (commandState.phase === 'args') queueCommand(sid, commandState.command.name);
      else sendToRunningTask(sid);
      return;
    }
    // While the answer runs, a question can still join the queue; a regenerate or edit cannot.
    const runHolds = Boolean(liveSlot?.isStreaming && !liveSlot.stopping);
    if ((runHolds && !sendDuringRun && !(queueDuringRun && !activeMessageAction)) || isUniversalAgentLoading) return;
    // A run another person started holds the chat too (its record says in progress): a question then waits in the queue.
    if (liveSlot?.remoteRunInProgress && !(queueDuringRun && !activeMessageAction && shouldQueueSend(liveSlot))) {
      showRemoteRunInProgressToast();
      return;
    }
    // Block submit while any chip is still uploading — every chip must be
    // either `uploaded` (forwarded as a ref) or removed by the user before
    // we hand off to the runtime.
    if (waitForUploads()) return;

    // ── Message action intercept ──────────────────────────────
    if (activeMessageAction) {
      executeMessageAction();
      return;
    }

    // ── Agent tool validation ─────────────────────────────────
    const isUrlAgent = Boolean(agentId);
    const isUniversalAgentMode = !agentId && settings.queryMode === 'agent';
    // With Actions off the turn sends none of the agent's tools, so a retired one, or the
    // current selection, has nothing to block or check.
    const actionsOff = plusMenuCapabilities.actions?.on === false;
    if (isUrlAgent && !actionsOff && agentDeprecatedToolNames.length > 0) {
      toast.error(t('chat.toasts.deprecatedTools'), {
        action: {
          label: t('chat.toasts.openAgentBuilder'),
          onClick: () =>
            router.push(`/agents/edit?agentKey=${encodeURIComponent(agentId!)}`),
        },
      });
      return;
    }
    if ((isUrlAgent || isUniversalAgentMode) && !actionsOff) {
      const isProjectAgentMode = isUniversalAgentMode && isProjectChat;
      // MCP servers stay out of the one-instance-per-type check below, as in the other chats: they all share the
      // `mcp` type, but each server's tools carry its own `mcp_{server}_` prefix, so two servers never clash.
      const groups = isProjectAgentMode
        ? projectScope.toolGroups
        : isUniversalAgentMode
          ? universalAgentToolGroups
          : agentChatToolGroups;
      const toolsSel = isProjectAgentMode
        ? projectStreamToolsSel
        : isUniversalAgentMode
          ? universalAgentStreamTools
          : agentStreamToolsSel;

      // `toolsSel === null` means "everything selected" (no explicit
      // filter) — the wire format (runtime.ts) omits `tools` entirely in
      // that case, so the backend treats it as "use every configured
      // toolset" rather than an exploded per-action list. Lazy tool
      // disclosure (backend default ON) means the number of schemas bound
      // to the model no longer scales with toolset count either, so there
      // is nothing to guard here — only an actual explicit selection
      // (`toolsSel !== null`) needs a sanity cap, and even that is now
      // generous (matches the backend's own bound — see agent.py) rather
      // than a tight per-action count that a handful of multi-action
      // toolsets already exceeded with nothing deselected.
      if (toolsSel !== null) {
        // Count resolved (stripped + deduped) tools — mirrors the wire
        // format in runtime.ts where prefixed keys are stripped then deduped
        // via Set.
        const resolvedCount = new Set(toolsSel.map(bareToolFullName)).size;

        if (resolvedCount > 1024) {
          toast.error(
            t('chat.toolValidation.tooManyTools', {
              defaultValue:
                'Too many tools selected. Maximum 1024 tools are allowed per request due to performance limits.',
            })
          );
          return;
        }
      }

      // Detect multiple selected instances of the same toolset type.
      // Key format differs by mode:
      //   universal agent  → `${instanceId}:${fullName}` (prefixed)
      //   URL-scoped agent → bare `fullName`
      //
      // When toolsSel === null (default "all tools") and the groups list is empty
      // (panel hasn't loaded yet), skip the check — the user hasn't had a chance
      // to curate, and blocking without an actionable path is confusing.
      const instanceCountBySlug = new Map<string, number>();
      if (toolsSel === null) {
        if (groups.length === 0) {
          // Groups not loaded yet — let the request through; the backend will
          // use its own full set and handle any conflicts server-side.
        } else {
          for (const group of groups) {
            instanceCountBySlug.set(
              group.toolsetSlug,
              (instanceCountBySlug.get(group.toolsetSlug) ?? 0) + 1
            );
          }
        }
      } else {
        const selectedKeys = new Set(toolsSel);
        for (const group of groups) {
          const hasSelected = isUniversalAgentMode && !isProjectAgentMode
            // Universal: keys are `${instanceId}:${fullName}`
            ? group.fullNames.some((fn) => selectedKeys.has(`${group.instanceId ?? ''}:${fn}`))
            // URL-scoped agent and project: group keys already match the selection keys
            : group.fullNames.some((fn) => selectedKeys.has(fn));
          if (hasSelected) {
            instanceCountBySlug.set(
              group.toolsetSlug,
              (instanceCountBySlug.get(group.toolsetSlug) ?? 0) + 1
            );
          }
        }
      }
      const multiTypes = [...instanceCountBySlug.entries()]
        .filter(([, n]) => n > 1)
        .map(([slug]) => slug);
      if (multiTypes.length > 0) {
        const typeNames = multiTypes.join(', ');
        toast.error(
          t('chat.toolValidation.multipleInstances', {
            types: typeNames,
            defaultValue:
              `Multiple instances of the same action type (${typeNames}) cannot be used together. Open the Actions panel and select only one instance per type.`,
          })
        );
        return;
      }
    }

    // ── Normal send flow ──────────────────────────────────────
    // Only forward chips whose upload completed. A failed chip stays, with
    // its retry, and does not by itself enable send.
    const hasUploaded = uploadedFiles.some((f) => f.status === 'uploaded');
    if ((message.trim() || hasUploaded || quotedExcerpt) && onSend) {
      const refs = uploadedFiles
        .filter((f) => f.status === 'uploaded' && f.ref)
        .map((f) => f.ref!);
      const inBox = retainedMentions(message, mentions);
      const kept = projectMentionScope
        ? inBox.filter((node) => projectMentionPlace(node.id, projectMentionScope, useChatStore.getState().collectionMetaCache) !== 'outside')
        : inBox;
      if (sourcesOverCap(kept.length) > 0) {
        toast.error(t('chat.atMenu.tooManySources', { max: MENTION_SOURCES_MAX, defaultValue: 'A message can name up to {{max}} sources.' }));
        return;
      }
      let pressed = message;
      const resolved = composerInput.resolveSend(message, () => {
        // Another chat opened meanwhile: the box holds that chat's text, which nobody sent, or this one's for a moment
        // still. A new chat that only got its slot meanwhile is the same chat.
        const { activeSlotId: at, slots } = useChatStore.getState();
        const gotItsSlot = sid === null && at !== null && !slots[at]?.convId && messageRef.current === pressed;
        if (variant === 'widget' || at === sid || gotItsSlot) submitRef.current?.(e);
      });
      if (!resolved) {
        pressed = composerRef.current?.getValue?.().text ?? message;
        return;
      }
      // What the box holds as it goes: resolving may rewrite it (a typed name becomes its chip), and a send the host
      // confirms later must not take that rewrite for more typing and leave the sent text in the box.
      const sentBox = composerRef.current?.getValue?.().text ?? message;
      const sent = variant === 'widget'
        ? [
            ...kept,
            ...selectedIds(widgetFilters)
              .filter((id) => !kept.some((node) => node.id === id))
              .map((id) => {
                const meta = collectionMetaCache[id];
                return {
                  id,
                  name: collectionNamesCache[id] || meta?.name || id,
                  nodeType: meta?.nodeType || 'record',
                  connector: meta?.connector || '',
                  extension: meta?.extension,
                  mimeType: meta?.mimeType,
                };
              }),
          ]
        : kept;
      // The sources a message names scope that question only (the request adds them, see `runtime`): the chat's own
      // selection stays as the "+" panel set it. Their names are kept so the sent question shows them as chips.
      if (kept.length > 0) {
        const store = useChatStore.getState();
        const { names, meta } = mentionMeta(kept);
        store.setCollectionNamesCache({ ...store.collectionNamesCache, ...names });
        store.setCollectionMetaCache({ ...store.collectionMetaCache, ...meta });
      }
      const sentFiles = uploadedFiles.filter((f) => f.status === 'uploaded');
      const leftOut = uploadedFiles.filter((f) => f.status === 'error').map((f) => f.name);
      if (leftOut.length > 0) toast.error(t('chat.attachments.uploadFailedNamedRetry', { name: leftOut.join(', ') }));
      // A send the host confirms later may land after the person typed on: only what was sent leaves the box.
      const clearDraft = () => {
        const now = messageRef.current;
        // Typed on while the send was out (the box empties as it goes): only what was sent leaves.
        if (now !== '' && now !== message && now !== sentBox) {
          if (now.startsWith(sentBox)) composerRef.current?.setText(now.slice(sentBox.length).trimStart());
          return;
        }
        setMessage('');
        setMentions([]);
        setShowUploadArea(false);
        setQuotedExcerpt(null);
        setQuotedExcerptTruncated(false);
        composerRef.current?.clear();
      };
      // The text and its files leave the box before the send: the page may swap this composer for another while it is in
      // flight.
      const sentText = message;
      const sentFrom = draft.markSent();
      const sameSession = captureSession();
      const text = stripMentionPads(resolved.text, inBox);
      const question = quotedExcerpt ? formatQuotedSelection(quotedExcerpt, text) : text;
      const files = refs.length > 0 ? refs : undefined;
      const nodes = sent.length > 0 ? sent : undefined;
      setMessage('');
      setUploadedFiles((held) => held.filter((f) => !sentFiles.includes(f)));
      // As chosen in the chat it is sent from, whatever is open when it is refused.
      const extras = requestExtrasOf();
      const { gates } = turnGatesField(useRunGatesStore.getState().turn, agentGates);
      const putBack = () => {
        const { activeSlotId: openSlotId, slots } = useChatStore.getState();
        // Another chat is open by now: with files it waits above the box of its own, whose draft holds words only. One
        // sent in a special way (`extra`) never waits there as a plain question.
        if (files && !resolved.extra && boxSlotId && openSlotId !== boxSlotId && slots[boxSlotId]) {
          giveBackWithFiles(
            boxSlotId,
            {
              query: question,
              attachments: files,
              mentionIds: nodes?.map((node) => node.id),
              requestExtras: extras,
              ...(gates ? { turn: { gates } } : {}),
            },
            t('chat.notSentChatChanged')
          );
          return;
        }
        const quote = { excerpt: quotedExcerpt, truncated: quotedExcerptTruncated };
        if (draft.unmarkSent(sentText, sentFrom, quote)) setMessage((typedSince) => draft.withPutBack(typedSince, sentText, sentFrom));
        // Signed out meanwhile: the box may be the next person's by now.
        if (sameSession()) setUploadedFiles((held) => [...sentFiles, ...held]);
      };
      // A fourth argument only when there is something extra, so a caller sees the usual three-argument call.
      const sending = resolved.extra ? onSend(question, files, nodes, resolved.extra) : onSend(question, files, nodes);
      if (sending instanceof Promise) {
        // The host said why it refused (or failed); the text comes back, and stays the draft, for another try.
        void sending.then((ok) => (ok !== false ? clearDraft() : putBack()), putBack);
      } else if (sending !== false) {
        clearDraft();
      } else {
        putBack();
      }
    }
  };

  // Before the effects below: the secret prompt's resend must run this render's handleSubmit, with the draft it
  // left (the secret taken out), never the one before it.
  useEffect(() => {
    submitRef.current = handleSubmit;
  });

  /** A /command sent while a task runs: sent as the next turn once that task ends. */
  const queueCommand = (slotId: string, name: string) => {
    const text = message.trim();
    const waitThere = queueForReturn(slotId, queuedItem({ query: text, requestExtras: requestExtrasOf() }));
    composerRef.current?.clear();
    toast.success(t('slashCommands.queued', { name }), { description: t('slashCommands.queuedDescription') });
    void untilSlotIdle(slotId, Infinity).then(() => {
      if (useChatStore.getState().activeSlotId === slotId) onSend?.(text);
      else waitThere();
    });
  };

  useEffect(() => {
    if (!sendWithoutSecret) return;
    setSendWithoutSecret(false);
    submitRef.current?.({ preventDefault: () => undefined } as React.SyntheticEvent);
  }, [sendWithoutSecret]);
  const removeSecretFromDraft = () => {
    setMessage((current) => redactPastedSecrets(current).text);
    setSecretFound(false);
  };
  const sendWithSecretRemoved = () => {
    removeSecretFromDraft();
    secretCleared.current = true;
    setSendWithoutSecret(true);
  };
  const saveSecretAsCredential = () => {
    removeSecretFromDraft();
    window.open(PERSONAL_CREDENTIALS_PATH, '_blank', 'noopener');
  };

  /** A message while a durable run streams joins that running task (T2), with its files (C-21). */
  const sendToRunningTask = (slotId: string) => {
    const text = message.trim();
    if (waitForUploads()) return;
    const files = uploadedFiles.filter((f) => f.status === 'uploaded' && f.ref);
    const refs = files.map((f) => f.ref!);
    if (!text && refs.length === 0) return;
    const waitThere = queueForReturn(slotId, queuedItem({ query: text, attachments: refs, requestExtras: requestExtrasOf() }));
    composerRef.current?.clear();
    setUploadedFiles((held) => held.filter((f) => !files.includes(f)));
    setShowUploadArea(false);
    void steerRunningTask(slotId, text, refs).then((outcome) => {
      const stillOpen = useChatStore.getState().activeSlotId === slotId;
      if (outcome.status === 'queued') {
        // UXINT-5: shown in the reply at once, queued, until the run reads it; a toast alone was gone in seconds.
        const queued = useChatStore.getState().slots[slotId];
        if (queued) {
          useChatStore.getState().updateSlot(slotId, {
            queuedSteers: [...(queued.queuedSteers ?? []), { messageSeq: outcome.messageSeq, text }],
          });
        }
        toast.success(t('chat.steering.added'), { description: t('chat.steering.addedDescription') });
      } else if (outcome.status === 'next_run') {
        toast.success(t('chat.steering.nextRun'), { description: t('chat.steering.nextRunDescription') });
      } else if (outcome.status === 'not_active') {
        // The task finished meanwhile: this message starts the next one.
        if (stillOpen) onSend?.(text, refs.length > 0 ? refs : undefined);
        else waitThere();
      } else {
        toast.error(t('chat.steering.failed'));
        if (stillOpen && !messageRef.current.trim()) {
          setMessage(text);
          setUploadedFiles((held) => [...files, ...held]);
        } else {
          waitThere(t('chat.steering.failed'));
        }
      }
    });
  };

  const handleKeyDown = (e: React.KeyboardEvent) => {
    if (!MODIFIER_KEYS.has(e.key)) {
      // Ctrl+X, then Ctrl+S: send the first queued question now. Ctrl+X is not taken (a selection is still cut), and
      // Ctrl+S is left to the browser unless a queued question goes.
      const second = e.ctrlKey && !e.altKey && !e.metaKey && !e.shiftKey && e.key.toLowerCase() === 's';
      const armed = sendNowChordAt.current !== 0 && Date.now() - sendNowChordAt.current <= SEND_NOW_CHORD_MS;
      const first = e.ctrlKey && !e.altKey && !e.metaKey && !e.shiftKey && e.key.toLowerCase() === 'x';
      sendNowChordAt.current = first ? Date.now() : 0;
      const slotId = variant === 'widget' ? null : useChatStore.getState().activeSlotId;
      if (second && armed && slotId && !e.nativeEvent.isComposing && sendFirstQueuedNow(slotId)) {
        e.preventDefault();
        return;
      }
    }
    if (slashMenuOpen && slashEntries.length > 0) {
      const count = slashEntries.length;
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        e.preventDefault();
        setMenuIndex((i) => (i + (e.key === 'ArrowDown' ? 1 : count - 1)) % count);
        return;
      }
      if ((e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) || e.key === 'Tab') {
        e.preventDefault();
        selectCommand(slashEntries[Math.min(menuIndex, count - 1)]);
        return;
      }
      if (e.key === 'Escape') {
        e.preventDefault();
        setDismissedMenuText(message);
        return;
      }
    }
    // Escape cancels whichever action mode is active (edit or regenerate)
    if (e.key === 'Escape' && isActionMode) {
      e.preventDefault();
      handleDismissAction();
      return;
    }
    if (e.key === 'Escape' && quotedExcerpt) {
      e.preventDefault();
      handleDismissQuote();
      return;
    }
    if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      handleSubmit(e);
    }
  };

  /**
   * Fire the upload for a single chip. Called both on initial add and on
   * retry. The chip MUST already exist in `uploadedFiles` — we only flip
   * status and store the ref / error.
   *
   * On abort (user removed the chip mid-flight) we silently swallow the
   * error — the chip is already gone from state, no UX needed.
   */
  const startUpload = useCallback((file: UploadedFile) => {
    if (!onUploadFile) return;

    // Replaces any prior upload of this id (e.g. retry after error).
    const signal = beginUpload(file.id);

    onUploadFile(file.file, signal)
      .then((ref) => {
        if (signal.aborted) return;
        endUpload(file.id, { status: 'uploaded', ref });
      })
      .catch((err: unknown) => {
        if (signal.aborted) return;
        const errorMessage = attachmentErrorMessage(file.name, err, t);
        endUpload(file.id, { status: 'error', errorMessage, ref: undefined });
        toast.error(errorMessage);
      });
  }, [onUploadFile, t]);

  const processFiles = useCallback((
    files: FileList | File[],
    options?: {
      source?: UploadedFileSource;
      pastePreview?: string;
      pasteCharCount?: number;
      pasteLineCount?: number;
    },
  ) => {
    const fileArray = Array.from(files);

    const typeValid: File[] = [];
    const typeRejected: File[] = [];
    for (const f of fileArray) {
      if (isFileTypeSupported(f)) {
        typeValid.push(f);
      } else {
        typeRejected.push(f);
      }
    }
    if (typeRejected.length > 0) {
      toast.error(
        t('chat.attachments.unsupportedType', {
          names: typeRejected.map((f) => f.name).join(', '),
          types: SUPPORTED_FILE_TYPES.join(', '),
        })
      );
    }

    const sizeValid: File[] = [];
    // By the cap of each file's type: a presentation may be larger than the rest.
    const sizeRejected = new Map<number, File[]>();
    for (const f of typeValid) {
      const maxBytes = attachmentMaxBytes(f);
      if (f.size > maxBytes) {
        sizeRejected.set(maxBytes, [...(sizeRejected.get(maxBytes) ?? []), f]);
      } else {
        sizeValid.push(f);
      }
    }
    // One toast for every limit: a second toast would replace the first, and its files would vanish unexplained.
    const sizeGroups = Array.from(sizeRejected, ([maxBytes, rejected]) => ({
      names: rejected.map((f) => f.name).join(', '),
      maxMb: Math.round(maxBytes / (1024 * 1024)),
    }));
    if (sizeGroups.length === 1) {
      toast.error(t('chat.attachments.fileTooLarge', sizeGroups[0]));
    } else if (sizeGroups.length > 1) {
      toast.error(
        t('chat.attachments.filesTooLarge', {
          groups: sizeGroups
            .map((group) => t('chat.attachments.filesTooLargeGroup', group))
            .join(t('chat.attachments.filesTooLargeSeparator')),
        })
      );
    }

    if (sizeValid.length === 0) return;

    // Compute the new chips entirely outside of any setState call so the
    // arrays are stable — React Strict Mode calls updater functions twice
    // to detect impure updaters, which would push into `newFiles` twice and
    // produce duplicate chips and duplicate upload calls.
    const currentCount = uploadedFiles.length;
    const remaining = CHAT_ATTACHMENT_MAX_FILES - currentCount;
    const toAdd = sizeValid.slice(0, Math.max(0, remaining));
    if (toAdd.length < sizeValid.length) {
      toast.error(
        t('chat.attachments.tooManyFiles', {
          max: CHAT_ATTACHMENT_MAX_FILES,
        })
      );
    }
    if (toAdd.length === 0) return;

    const newFiles: UploadedFile[] = toAdd.map((file) => ({
      id: `${file.name}-${Date.now()}-${Math.random().toString(36).substring(2, 11)}`,
      file,
      name: file.name,
      size: file.size,
      type: file.type,
      status: 'uploading' as const,
      source: options?.source ?? 'upload',
      pastePreview: options?.pastePreview,
      pasteCharCount: options?.pasteCharCount,
      pasteLineCount: options?.pasteLineCount,
    }));

    // Pure state update — no side effects inside the updater.
    setUploadedFiles((prev) => [...prev, ...newFiles]);

    // Kick off uploads after the state update — never inside React's reducer.
    for (const file of newFiles) {
      startUpload(file);
    }

    setShowUploadArea(false);
  }, [t, startUpload, uploadedFiles, setUploadedFiles]);

  const uploadAreaOpenRef = useRef(showUploadArea);
  uploadAreaOpenRef.current = showUploadArea;
  const openFilePicker = () => {
    if (uploadKnownReady('attachment')) {
      fileInputRef.current?.click();
      return;
    }
    const slot = useChatStore.getState().activeSlotId;
    void checkUploadReady('attachment').then((ready) => {
      // Only for the box that asked: closed, or another chat opened meanwhile, and the press is let go.
      if (ready && uploadAreaOpenRef.current && useChatStore.getState().activeSlotId === slot) {
        fileInputRef.current?.click();
      }
    });
  };

  // The answer is ready by the time the person clicks the upload box.
  useEffect(() => {
    if (showUploadArea) void checkUploadReady('attachment');
  }, [showUploadArea]);

  const handleFileSelect = (e: React.ChangeEvent<HTMLInputElement>) => {
    if (e.target.files && e.target.files.length > 0) {
      // Whatever menu led to the picker sits over the chips row; a pick that
      // processFiles turns away early must still close it.
      setIsPlusMenuOpen(false);
      setIsMobilePlusMenuOpen(false);
      setIsCompactMenuOpen(false);
      setShowUploadArea(false);
      processFiles(e.target.files);
    }
    if (fileInputRef.current) {
      fileInputRef.current.value = '';
    }
  };

  const handleDragOver = (e: React.DragEvent) => {
    e.preventDefault();
    e.stopPropagation();
    setIsDragging(true);
  };

  const handleDragLeave = (e: React.DragEvent) => {
    e.preventDefault();
    e.stopPropagation();
    setIsDragging(false);
  };

  const handleDrop = (e: React.DragEvent) => {
    e.preventDefault();
    e.stopPropagation();
    setIsDragging(false);
    setIsPanelDragging(false);

    if (e.dataTransfer.files && e.dataTransfer.files.length > 0) {
      processFiles(e.dataTransfer.files, { source: 'drag' });
    }
  };

  // Panel-level drag handlers — activate the drop overlay when any file is
  // dragged over the whole chat input area (not just the upload-area box).
  const handlePanelDragEnter = (e: React.DragEvent) => {
    if (!canAcceptDrop) return;
    if (!e.dataTransfer?.types.includes('Files')) return;
    e.preventDefault();
    setIsPanelDragging(true);
  };

  const handlePanelDragOver = (e: React.DragEvent) => {
    if (!canAcceptDrop) return;
    if (!e.dataTransfer?.types.includes('Files')) return;
    e.preventDefault();
  };

  // Use relatedTarget to distinguish cursor-left-container from cursor-moved-to-child.
  // Handles drag-leaves-window (relatedTarget === null) correctly.
  const handlePanelDragLeave = (e: React.DragEvent) => {
    if (e.relatedTarget && containerRef.current?.contains(e.relatedTarget as Node)) return;
    setIsPanelDragging(false);
  };

  const handlePanelDrop = (e: React.DragEvent) => {
    e.preventDefault();
    e.stopPropagation();
    setIsPanelDragging(false);
    if (!canAcceptDrop) return;
    if (e.dataTransfer?.files && e.dataTransfer.files.length > 0) {
      processFiles(e.dataTransfer.files, { source: 'drag' });
    }
  };

  const removeFile = useCallback((fileId: string) => {
    // Abort any in-flight upload for this chip so the network call and its
    // `.then`/`.catch` handlers don't write back into state after the chip is gone.
    stopUpload(fileId);

    // Capture the record ref before setState — Strict Mode runs updaters twice,
    // so any side effect inside an updater fires twice.
    const fileToDelete = uploadedFiles.find((f) => f.id === fileId);

    // Pure state update — remove the chip.
    setUploadedFiles((prev) => prev.filter((f) => f.id !== fileId));

    // Fire-and-forget server delete outside the updater. A file stored with the question being
    // edited stays: the edit may not be sent, and a fork of the chat may use it.
    if (
      fileToDelete?.status === 'uploaded' &&
      !fileToDelete.existing &&
      fileToDelete.ref?.recordId &&
      onDeleteFile
    ) {
      onDeleteFile(fileToDelete.ref.recordId);
    }
  }, [uploadedFiles, setUploadedFiles, onDeleteFile]);

  const retryFile = useCallback((fileId: string) => {
    // Find the target outside the updater — Strict Mode runs updaters twice
    // which would trigger two upload calls for the same retry.
    const target = uploadedFiles.find((f) => f.id === fileId);
    if (target) startUpload(target);
  }, [uploadedFiles, startUpload]);

  /**
   * Handle Ctrl+V / paste events.
   *
   * Two things can be intercepted here:
   *  1. Clipboard items of kind `'file'` with a supported MIME type
   *     (screenshots, copied images/PDFs) — unchanged from before.
   *  2. A large plain-text paste (no file items) — auto-converted to a
   *     synthetic `.txt` attachment, mirroring ChatGPT/Claude. Held Shift
   *     (Cmd/Ctrl+Shift+V) bypasses this and pastes as plain text, same as
   *     ChatGPT's convention.
   *
   * In both cases we only call `e.preventDefault()` once we've actually
   * decided to consume the paste, so normal short-text pasting is never
   * disrupted.
   *
   * Both paths use the same gating as the attach control: enterprise search
   * (`mode === 'search'`) and web search do not accept attachments.
   */
  const classifyPaste = useCallback((data: DataTransfer | null | undefined): PasteIntent | null => {
    if (isRegenerateMode || isSearchMode || settings.queryMode === 'web-search') {
      return null;
    }
    const items = data?.items;
    if (!data || !items) return null;

    const fileItems: File[] = [];
    let hasFileItem = false;
    for (const item of Array.from(items)) {
      if (item.kind === 'file') {
        hasFileItem = true;
        const file = item.getAsFile();
        if (file && isFileTypeSupported(file)) {
          // Keep the original filename when the browser provides one.
          // Screenshot/copy-image pastes typically arrive with an empty name
          // or a bare extension-less name — only generate a fallback in those
          // cases so user-copied files preserve their real names.
          const hasRealName = file.name && file.name.trim() !== '' && file.name !== 'image';
          if (hasRealName) {
            fileItems.push(file);
          } else {
            const ext = pasteFallbackExtension(file);
            const named = new File([file], `pasted-${Date.now()}.${ext}`, {
              type: file.type,
            });
            fileItems.push(named);
          }
        }
      }
    }

    if (fileItems.length > 0) return { kind: 'files', files: fileItems };

    // No file items — check whether the plain text itself is large enough
    // to collapse into an attachment. Held Shift bypasses this entirely.
    if (hasFileItem || shiftKeyHeldRef.current) return null;
    const text = data.getData('text/plain') ?? '';
    return text && isLargePaste(text) ? { kind: 'text', text } : null;
  }, [isRegenerateMode, isSearchMode, settings.queryMode]);

  const handlePaste = useCallback((e: React.ClipboardEvent) => {
    const intent = classifyPaste(e.clipboardData);
    if (!intent) return;

    // Stop the event here — without this, bubbling causes the handler to fire
    // once for each ancestor that also has onPaste registered, producing
    // duplicate chips for the same paste action. preventDefault keeps the
    // browser from rendering raw image data (or the large text) into the field.
    e.stopPropagation();
    e.preventDefault();

    if (intent.kind === 'files') {
      processFiles(intent.files, { source: 'paste' });
      return;
    }

    const { text } = intent;
    const file = createPastedTextFile(text, {
      ...DEFAULT_PASTE_ATTACHMENT_CONFIG,
      truncationNotice: t('chat.attachments.pasteTruncated', {
        defaultValue:
          '\n\n[Content truncated: pasted text exceeded the maximum attachment size.]',
      }),
    });
    processFiles([file], {
      source: 'paste-text',
      pastePreview: generatePastePreview(text),
      pasteCharCount: text.length,
      pasteLineCount: text.split('\n').length,
    });
  }, [processFiles, classifyPaste, t]);

  /** The rich editor asks before inserting a paste: the container owns attachment and pasted-text chips. */
  const shouldDeferPaste = useCallback(
    (data: DataTransfer | null) => classifyPaste(data) !== null,
    [classifyPaste],
  );

  /**
   * "Show in text field" — moves a pasted-text chip's content back into the
   * textarea and removes the chip (aborting/deleting its upload via the
   * existing `removeFile` path, so there is exactly one place that does
   * that bookkeeping).
   */
  const handleShowInTextField = useCallback((file: UploadedFile) => {
    void file.file.text().then((text) => {
      setMessage((prev) => (prev.trim() ? `${prev}\n\n${text}` : text));
      removeFile(file.id);
      setTimeout(() => composerRef.current?.focus(), 0);
    });
  }, [removeFile]);

  // Added after what is already typed, never over it; nothing is sent.
  const handleInsertPrompt = useCallback((content: string) => {
    setMessage((prev) => (prev.trim() ? `${prev}\n\n${content}` : content));
    setTimeout(() => composerRef.current?.focus(), 0);
  }, []);

  // Track Shift key state for the paste-as-plain-text bypass (see handlePaste).
  // ClipboardEvent carries no modifier state, so it has to be tracked globally.
  useEffect(() => {
    // Read `shiftKey` off every key event, not just the Shift key itself, so any
    // keystroke re-syncs a ref left stale by a missed keyup.
    const sync = (e: KeyboardEvent) => {
      shiftKeyHeldRef.current = e.shiftKey;
    };
    // A keyup during Cmd+Tab or a native dialog is delivered to the other window
    // and never reaches us, which would strand the ref at true.
    const clear = () => {
      shiftKeyHeldRef.current = false;
    };
    window.addEventListener('keydown', sync);
    window.addEventListener('keyup', sync);
    window.addEventListener('blur', clear);
    return () => {
      window.removeEventListener('keydown', sync);
      window.removeEventListener('keyup', sync);
      window.removeEventListener('blur', clear);
    };
  }, []);

  // The files of a chat wait for its next box, uploads going on. This box's own, and a cancelled edit's, go with it.
  useEffect(
    () => () => {
      leaveEdit();
      for (const file of filesIn(ownFilesKey)) stopUpload(file.id);
      setFilesIn(ownFilesKey, []);
    },
    [ownFilesKey, leaveEdit],
  );

  const scrollChips = useCallback((direction: 'left' | 'right') => {
    const el = chipsScrollRef.current;
    if (!el) return;
    el.scrollBy({ left: direction === 'left' ? -220 : 220, behavior: 'smooth' });
  }, []);

  const toggleUploadArea = () => {
    const next = !showUploadArea;
    if (next) {
      // Close all other panels before opening the upload area
      setIsPlusMenuOpen(false);
      setIsAgentStrategyPanelOpen(false);
      setIsCollectionsPanelOpen(false);
      setIsAgentResourcesPanelOpen(false);
      setIsModelPanelOpen(false);
      setExpansionViewMode('inline');
      // Clear any stale drag overlay state so the panel overlay doesn't bleed
      // into the upload area UI when files were dragged prior to opening it.
      setIsPanelDragging(false);
    }
    setShowUploadArea(next);
  };

  const hasSendableAttachment = uploadedFiles.some((f) => f.status === 'uploaded');
  const pastedTextFiles = uploadedFiles.filter((f) => f.source === 'paste-text');
  const uploadedNonPasteFiles = uploadedFiles.filter((f) => f.source !== 'paste-text');
  const openAttachment = useAttachmentPreview();
  /** A panel shown in place of the text: the attachment rail steps aside with the text. */
  const inlinePanelOpen =
    (isAgentChat && isAgentStrategyPanelOpen) ||
    isModelPanelOpen ||
    (expansionViewMode === 'inline' &&
      ((usesScopedPanel && isAgentResourcesPanelOpen) ||
        (!usesScopedPanel && settings.queryMode === 'agent' && isCollectionsPanelOpen) ||
        (hubFilterQueryMode && isCollectionsPanelOpen)));
  /** An inline filter panel keeps the chosen sources and tools in view above it; the model and strategy panels do not. */
  const inlineFilterPanelOpen = inlinePanelOpen && !isModelPanelOpen && !(isAgentChat && isAgentStrategyPanelOpen);
  // A paste waiting in an empty box is what the next question is about.
  const fieldPlaceholder =
    wantsWorkspaceName &&
    !isActionMode &&
    !message.trim() &&
    uploadedFiles.some((f) => f.source === 'paste-text')
      ? t('chat.askAboutPaste')
      : resolvedPlaceholder;
  // The empty chat box teaches what it takes, one hint at a time after its placeholder: `@` for sources while the
  // field mentions them, an edition's own (people, agents, a shared chat's), and `/` while commands are on.
  const editionHints = composerInput.hints;
  const composerHints = useMemo(() => {
    if (!useWorkspacePlaceholder) return [];
    // Where `@` is off (an agent's or a project's own chat) only a list that replaces the plain chat's is taught.
    const commandsOn = !editionHints?.only && harnessOn;
    // `@` and `/` are taught in one line where both work, so the box cycles through fewer hints.
    const mentionHints = editionHints?.only
      ? editionHints.list
      : mentionsOff
        ? []
        : [t(commandsOn ? 'chat.hints.sourcesAndCommands' : 'chat.hints.sources'), ...(editionHints?.list ?? [])];
    const commands = commandsOn && mentionsOff ? [t('chat.hints.commands')] : [];
    return [...mentionHints, ...commands];
  }, [useWorkspacePlaceholder, editionHints, mentionsOff, harnessOn, t]);
  const hintList = useMemo(() => [fieldPlaceholder, ...composerHints], [fieldPlaceholder, composerHints]);
  const rotatingPlaceholder = useRotatingHint(
    hintList,
    fieldPlaceholder === resolvedPlaceholder &&
      !waitingForYou &&
      !message &&
      !interimTranscript &&
      !isListening &&
      !isActionMode &&
      !quotedExcerpt,
  );
  const hasContent = Boolean(message.trim()) || hasSendableAttachment || isListening || Boolean(quotedExcerpt);
  const hasUploadingAttachments = uploadedFiles.some((f) => f.status === 'uploading');
  const canSubmit =
    (hasContent || activeMessageAction !== null) &&
    !isUniversalAgentLoading &&
    !hasUploadingAttachments &&
    !commandBlocked;
  // Stop gives way to Send while there is a question to queue behind the running answer. A run that takes a
  // message into it keeps Stop: the steer button sends then.
  const showStop = runBusy && !(queueDuringRun && hasContent && activeMessageAction === null && !canSteer);
  /** Optical pull for the toolbar's first control: its 16px glyph then sits on the text's left edge. */
  const firstToolbarControlPull = touch ? 0 : 'calc(var(--space-1) / 4 - var(--space-2))';

  // Send takes Stop's place in the same button, so focus normally stays put. If the button was
  // replaced instead and focus fell to the page, it goes back to the editor.
  useEffect(() => {
    if (showStop || !stopHadFocusRef.current) return;
    stopHadFocusRef.current = false;
    if (typeof document !== 'undefined' && (document.activeElement === document.body || !document.activeElement)) {
      composerRef.current?.focus();
    }
  }, [showStop]);

  const speechTooltip =
    speechUnavailableReason === 'stt-not-configured'
      ? t('chat.voiceSttNotConfigured', {
          defaultValue:
            'Configure a Speech-to-Text (STT) model in AI Models settings to enable voice input.',
        })
      : speechUnavailableReason === 'stt-loading'
        ? t('chat.voiceSttLoading', {
            defaultValue: 'Checking speech capabilities…',
          })
        : speechUnavailableReason === 'stt-check-failed'
          ? t('chat.voiceSttCheckFailed')
          : !isSpeechSupported
            ? t('chat.voiceInputNotSupported')
            : isListening
              ? t('chat.listening')
              : t('chat.micTooltip');
  const isSpeechButtonDisabled = isRegenerateMode || !isSpeechSupported;

  // Compact toolbar: collapse secondary controls when the input box is narrow
  useEffect(() => {
    if (!containerRef.current) return;
    const observer = new ResizeObserver(([entry]) => {
      setIsCompactToolbar(entry.contentRect.width < 500);
    });
    observer.observe(containerRef.current);
    return () => observer.disconnect();
  }, []);

  // Close panels on outside click
  useEffect(() => {
    if (!modeChromeOpen && !isCollectionsPanelOpen && !isModelPanelOpen && !showUploadArea) return;
    function handleClickOutside(e: MouseEvent) {
      if (expansionViewMode === 'overlay') return;
      // A dialog or menu opened from a panel (an MCP server's key, a row's actions) is portaled outside
      // the input; closing the panel on a click inside it would unmount what it opened.
      if (
        (e.target as Element | null)?.closest?.(
          '[role="dialog"], [role="alertdialog"], [data-radix-popper-content-wrapper]'
        )
      )
        return;
      // While a modal opened from a panel is up, a click beside it only closes that modal.
      if (document.querySelector('[role="dialog"][data-state="open"], [role="alertdialog"][data-state="open"]')) return;

      if (containerRef.current && !containerRef.current.contains(e.target as Node)) {
        dismissExpansionPanelsRef.current();
      }
    }
    document.addEventListener('mousedown', handleClickOutside);
    return () => document.removeEventListener('mousedown', handleClickOutside);
  }, [modeChromeOpen, isCollectionsPanelOpen, isModelPanelOpen, showUploadArea, expansionViewMode]);

  // All Records dock: shrink when the click lands outside it. Draft text and
  // applied filters stay; only the open panels close. Like the chat composer's own outside click, a click in the
  // larger apps panel or in a dialog opened from a panel belongs to the composer: both are portaled outside it.
  useEffect(() => {
    if (variant !== 'widget' || !expandable || ownOverlayOpen) return;
    const shrink = () => {
      setIsExpanded(false);
      setIsCollectionsPanelOpen(false);
      setIsPlusMenuOpen(false);
      setIsMobilePlusMenuOpen(false);
      setIsModelPanelOpen(false);
      setIsAgentResourcesPanelOpen(false);
      setIsAgentStrategyPanelOpen(false);
      setIsCompactMenuOpen(false);
      setShowUploadArea(false);
    };
    const onDown = (e: MouseEvent) => {
      const t = e.target as Node | null;
      if (!t || containerRef.current?.contains(t)) return;
      if (t instanceof Element && t.closest('[data-composer-popover], [role="dialog"], [role="alertdialog"]')) return;
      shrink();
    };
    document.addEventListener('mousedown', onDown);
    return () => document.removeEventListener('mousedown', onDown);
  }, [variant, expandable, ownOverlayOpen]);

  // When this composer's larger apps panel stops showing, for whatever reason (closed, collapsed, or the composer
  // left the page), the shared view mode goes back to inline: a composer opened later must not inherit it.
  useEffect(() => {
    if (!ownOverlayOpen) return;
    return () => {
      if (useChatStore.getState().expansionViewMode === 'overlay') setExpansionViewMode('inline');
    };
  }, [ownOverlayOpen, setExpansionViewMode]);

  const handleExpand = () => {
    if (expandable && !isExpanded) {
      setIsExpanded(true);
    }
  };

  useComposerResizeAnimation(
    containerRef,
    [
      showFullUI,
      isAgentStrategyPanelOpen,
      isModelPanelOpen,
      isAgentResourcesPanelOpen,
      isCollectionsPanelOpen,
      expansionViewMode,
      showUploadArea,
      uploadedNonPasteFiles.length > 0,
      pastedTextFiles.length > 0,
      showSelectedCollectionsRow,
      Boolean(quotedExcerpt),
    ].join('|'),
  );

  // Auto-focus the textarea when expanding from widget to full
  useEffect(() => {
    if (isExpanded && variant === 'widget') {
      composerRef.current?.focus();
    }
  }, [isExpanded, variant]);

  useEffect(() => {
    if (!isAgentChat) {
      setIsAgentStrategyPanelOpen(false);
      setIsAgentResourcesPanelOpen(false);
    }
  }, [isAgentChat]);

  // Dismiss collections chrome when it no longer applies (stale panel / overlay).
  const prevQueryModeRef = useRef(settings.queryMode);
  useEffect(() => {
    const prev = prevQueryModeRef.current;
    prevQueryModeRef.current = settings.queryMode;
    if (!isCollectionsPanelOpen) return;
    if ((prev === 'agent' && settings.queryMode !== 'agent') || settings.queryMode === 'web-search') {
      setIsCollectionsPanelOpen(false);
      setExpansionViewMode('inline');
    }
  }, [settings.queryMode, isCollectionsPanelOpen, setExpansionViewMode]);

  if (!showFullUI) {
    return (
      <Flex
        ref={containerRef}
        direction="column"
        gap="0"
        data-composer-shell=""
        style={{
          width: 420,
          maxWidth: '100%',
          margin: '0 auto',
          pointerEvents: 'auto',
          background: 'color-mix(in srgb, var(--surface-raised) 42%, transparent)',
          border: '1px solid var(--border-subtle)',
          backdropFilter: 'var(--frost-filter)',
          WebkitBackdropFilter: 'var(--frost-filter)',
          borderRadius: 'var(--radius-1)',
          padding: '7px 8px',
          boxSizing: 'border-box',
          overflow: 'hidden',
        }}
      >
        {/* Single row: plus button + input + send */}
        {/* On phones the row is 44px but the field is 20px; a tap above or below it should still open the composer. */}
        <Flex
          align="center"
          justify="between"
          gap="1"
          onClick={isMobile ? (event) => { if (event.target === event.currentTarget) handleExpand(); } : undefined}
          style={{ height: touch ? TOUCH_TARGET_PX : 26 }}
        >
          {!isAgentChat && (
            <IconButton
              variant="ghost"
              color="gray"
              size="2"
              onClick={handleExpand}
              aria-label={t('chat.expandComposer', { defaultValue: 'Expand composer' })}
              style={{ margin: 0, cursor: 'pointer', flexShrink: 0, width: 26, height: 26, minWidth: 26, minHeight: 26, padding: 0, ...touchTarget(touch) }}
            >
              <MaterialIcon name="add" size={16} color="var(--text-secondary)" />
            </IconButton>
          )}

          {/* Input field: the same field as expanded, one line tall, so the draft and its chips mean the same in both. */}
          <div style={{ flex: 1, minWidth: 0, height: 20, overflow: 'hidden' }}>
            <chatSlots.ComposerField
              rich={composerInput.rich}
              ref={composerRef}
              value={message}
              interim={interimTranscript}
              onChange={setMessage}
              mentions={mentions}
              onMentionsChange={setMentions}
              onKeyDown={handleKeyDown}
              onFocus={handleExpand}
              placeholder={resolvedWidgetPlaceholder}
              ariaLabel={resolvedWidgetPlaceholder}
              maxHeightPx={20}
              mentionParent={mentionParent}
              mentionSelection={mentionSelection}
              onMentionSelectionChange={onMentionSelectionChange}
              mentionContext={mentionContext}
              mentionsOff={mentionsOff}
            />
          </div>

          {/* Send / Stop — same contract as full composer */}
          {canSteer && (message.trim() || hasSendableAttachment) && (
            <IconButton
              variant="solid"
              size="2"
              onClick={handleSubmit}
              aria-label={t('chat.steering.send')}
              data-testid="chat-steer-button"
              style={{ margin: 0, backgroundColor: activeToggleColor }}
            >
              <MaterialIcon name="arrow_upward" size={ICON_SIZES.PRIMARY} color="white" />
            </IconButton>
          )}
          {showStop ? (
            // aria-disabled, not disabled, once Stop is pressed: a disabled button drops keyboard focus to the page.
            <IconButton
              variant="solid"
              size="2"
              onClick={(event) => { if (!endsDoubleClickOnSend(event)) handleStopStream(); }}
              onFocus={() => { stopHadFocusRef.current = true; }}
              onBlur={() => { stopHadFocusRef.current = false; }}
              aria-disabled={isStopping || undefined}
              aria-label={t('chat.stopGenerating', { defaultValue: 'Stop generating' })}
              data-testid="chat-stop-button"
              style={{
                margin: 0,
                width: 26,
                height: 26,
                minWidth: 26,
                padding: 0,
                ...touchTarget(touch),
                borderRadius: 'var(--radius-2)',
                cursor: isStopping ? 'default' : 'pointer',
              }}
            >
              <StopMark />
            </IconButton>
          ) : (
            // Quiet while there is nothing to send, the brand solid once there is.
            <IconButton
              variant={canSubmit ? 'solid' : 'ghost'}
              color={canSubmit ? undefined : 'gray'}
              size="2"
              onClick={(event) => {
                if (!canSubmit) {
                  event.preventDefault();
                  return;
                }
                sendClickedAt = Date.now();
                handleSubmit(event);
              }}
              aria-disabled={!canSubmit}
              aria-label={t('chat.sendMessage')}
              style={{
                margin: 0,
                width: 26,
                height: 26,
                minWidth: 26,
                padding: 0,
                ...touchTarget(touch),
                borderRadius: 'var(--radius-2)',
                cursor: canSubmit ? 'pointer' : 'default',
                transition: 'background-color var(--motion-micro) var(--motion-ease)',
              }}
            >
              <MaterialIcon name="arrow_upward" size={16} />
            </IconButton>
          )}
        </Flex>
        <PastedSecretDialog
          open={secretFound}
          onSendWithout={sendWithSecretRemoved}
          onSaveAsCredential={saveSecretAsCredential}
          onKeepEditing={() => setSecretFound(false)}
        />
      </Flex>
    );
  }

  const composerActive =
    !showStop && (isInputFocused || message.trim() || isEditMode || isListening);
  // A panel shown in the composer reads on an opaque shell, as the design does above phone widths. Border and
  // shadow still follow focus: a panel opening is not the reader typing.
  const opaqueShell = composerActive || message.trim() || isListening || (!isMobile && inlinePanelOpen);

  return (
    <>
    {emptyChatRows.length > 0 ? (
      <Box style={{ width: '100%' }}>
        <BuiltinResultRows rows={emptyChatRows} rowKey={activeSlotId ?? NEW_CHAT_KEY} afterPairs={0} last />
      </Box>
    ) : null}
    <Flex
      ref={containerRef}
      data-composer-shell=""
      // Lets a popover from an extension line up with the composer card.
      data-composer-card
      direction="column"
      align="stretch"
      onPaste={handlePaste}
      onDragEnter={handlePanelDragEnter}
      onDragOver={handlePanelDragOver}
      onDragLeave={handlePanelDragLeave}
      onDrop={handlePanelDrop}
      style={{
        width: '100%',
        minWidth: 0,
        boxSizing: 'border-box',
        overflow: 'hidden',
        pointerEvents: 'auto',
        fontFamily: 'var(--default-font-family)',
        backdropFilter: opaqueShell ? 'none' : 'var(--frost-filter)',
        WebkitBackdropFilter: opaqueShell ? 'none' : 'var(--frost-filter)',
        background: opaqueShell ? 'var(--surface-subtle)' : 'var(--effects-translucent)',
        boxShadow:
          composerActive || message.trim() || isListening
            ? '0 12px 32px -16px rgba(0, 9, 50, 0.12), 0 12px 60px 0 rgba(0, 0, 0, 0.15)'
            : 'none',
        transition:
          'background-color var(--motion-micro) var(--motion-ease), border-color var(--motion-micro) var(--motion-ease), box-shadow var(--motion-micro) var(--motion-ease)',
        border: composerActive
          ? '1px solid var(--accent-11)'
          : temporaryChat
            ? '1px dashed var(--orange-8)'
            : '1px solid var(--border-subtle)',
        borderRadius: 'var(--radius-1)',
      }}
    >
      {/* Editing or regenerating resends the turn's own filters, so the composer's chips would not apply. */}
      {showComposerFilters && !activeMessageAction && (
        <ComposerFiltersRow
          onOpenFilters={() => {
            if (isMobile) {
              setMobileOptionsPanel('filters');
              setIsMobileOptionsOpen(true);
            } else if (isCompactToolbar) {
              setCompactMenuView('filters');
              setIsCompactMenuOpen(true);
            } else {
              setIsComposerFiltersOpen(true);
            }
          }}
          onEmptied={() => composerRef.current?.focus()}
        />
      )}

      {/* Uploaded Files Preview — inside the same bordered composer. Pastes ride on the chip rail instead. */}
      {uploadedNonPasteFiles.length > 0 && (
        <Flex
          align="center"
          style={{
            width: '100%',
            minWidth: 0,
            boxSizing: 'border-box',
            backgroundColor: 'var(--surface-raised)',
            borderBottom: '1px solid var(--border-subtle)',
            padding: 'var(--space-3) var(--space-4)',
            gap: 'var(--space-1)',
          }}
        >
          {/* Left scroll arrow */}
          {canScrollLeft && (
            <Box
              {...pressable(() => scrollChips('left'))}
              style={{
                flexShrink: 0,
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'center',
                width: 24,
                height: 24,
                borderRadius: '50%',
                backgroundColor: 'var(--fill-hover)',
                cursor: 'pointer',
              }}
              aria-label={t('chat.scrollAttachmentsLeft')}
            >
              <MaterialIcon name="chevron_left" size={16} color="var(--text-secondary)" />
            </Box>
          )}

          {/* Scrollable chips row */}
          <Box
            ref={chipsScrollRef}
            style={{
              flex: 1,
              overflowX: 'auto',
              overflowY: 'hidden',
              scrollbarWidth: 'none',
            }}
            className="no-scrollbar"
          >
          <Flex gap="2" style={{ minWidth: 'max-content' }}>
            {uploadedNonPasteFiles.map((file) => (
              <ComposerAttachmentTile
                key={file.id}
                file={file}
                onRemove={() => removeFile(file.id)}
                onRetry={() => retryFile(file.id)}
                onOpen={file.ref ? () => void openAttachment(file.ref!) : undefined}
              />
            ))}

          </Flex>
          </Box>

          {/* Right scroll arrow */}
          {canScrollRight && (
            <Box
              {...pressable(() => scrollChips('right'))}
              style={{
                flexShrink: 0,
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'center',
                width: 24,
                height: 24,
                borderRadius: '50%',
                backgroundColor: 'var(--fill-hover)',
                cursor: 'pointer',
              }}
              aria-label={t('chat.scrollAttachmentsRight')}
            >
              <MaterialIcon name="chevron_right" size={16} color="var(--text-secondary)" />
            </Box>
          )}
        </Flex>
      )}

      {/* Action pill bar — edit / regenerate chrome inside the composer */}
      {isActionMode && activeMessageAction && (
        <Flex
          style={{
            width: '100%',
            minWidth: 0,
            boxSizing: 'border-box',
            background: 'var(--surface-raised)',
            borderBottom: '1px solid var(--border-strong)',
            padding: 'var(--space-3) var(--space-4)',
          }}
        >
          <MessageActionIndicator
            action={activeMessageAction}
            onDismiss={handleDismissAction}
            onSubmit={() => {}}
          />
        </Flex>
      )}

      {quotedExcerpt && (
        <Flex
          style={{
            width: '100%',
            minWidth: 0,
            boxSizing: 'border-box',
            padding: isActionMode ? '0 var(--space-4)' : 'var(--space-2) var(--space-4) 0',
          }}
        >
          <QuotedExcerptChip
            excerpt={quotedExcerpt}
            truncated={quotedExcerptTruncated}
            onDismiss={handleDismissQuote}
          />
        </Flex>
      )}

      {/* Textarea + toolbar */}
      <Flex
      direction="column"
      gap="3"
      style={{
        width: '100%',
        minWidth: 0,
        boxSizing: 'border-box',
        position: 'relative',
        // 10px above and below, 16px at the sides: with the 20px text line and the 40px toolbar
        // row the resting composer is 94px tall.
        padding: 'calc(var(--space-2) + var(--space-1) / 2) var(--space-4)',
      }}
    >
      {pendingEngineShown || repoChipShown || gateChipsShown ? (
        <Flex gap="2" wrap="wrap" style={{ minWidth: 0 }}>
          {gateChipsShown ? <RunGateChips agentScoped={isAgentChat} /> : null}
          {newChatNoMessage ? <PendingEngineChip agentId={agentId ?? null} /> : null}
          {repoMenuEnabled ? <RepositoryChip session={repoSession} agentId={agentId ?? null} /> : null}
        </Flex>
      ) : null}
      {repoMenuEnabled ? <RepositoryPickerDialog session={repoSession} agentId={agentId ?? null} /> : null}
      <PastedSecretDialog
        open={secretFound}
        onSendWithout={sendWithSecretRemoved}
        onSaveAsCredential={saveSecretAsCredential}
        onKeepEditing={() => setSecretFound(false)}
      />

      {/* Hidden file input - always rendered so add button can access it */}
      <input
        ref={fileInputRef}
        type="file"
        multiple
        accept={[
          ...Object.keys(ACCEPTED_MIME_TYPES),
          ...ACCEPTED_EXTENSIONS.map((e) => `.${e}`),
        ].join(',')}
        onChange={handleFileSelect}
        style={{ display: 'none' }}
      />

      {/* Upload Area */}
      {showUploadArea && (
        <Flex direction="column" gap="2">
          <Text size="2" style={{ color: 'var(--slate-12)' }}>{t('chat.uploadYourFile')}</Text>
          <Box
            style={{
              position: 'relative',
              border: `2px dashed ${isDragging ? 'var(--accent-8)' : 'var(--slate-6)'}`,
              borderRadius: 'var(--radius-4)',
              padding: 'var(--space-7)',
              transition: 'background-color 150ms ease, border-color 150ms ease',
              backgroundColor: isDragging ? 'var(--accent-2)' : 'transparent',
              cursor: 'pointer',
            }}
            onDragOver={handleDragOver}
            onDragLeave={handleDragLeave}
            onDrop={handleDrop}
            {...pressable(openFilePicker)}
          >
            <Flex direction="column" align="center" gap="2">
              <MaterialIcon
                name={isDragging ? 'file_upload' : 'add'}
                size={isDragging ? 32 : 24}
                color={isDragging ? 'var(--accent-11)' : 'var(--slate-11)'}
              />
              <Text
                size="2"
                weight={isDragging ? 'medium' : 'regular'}
                style={{ color: isDragging ? 'var(--accent-11)' : 'var(--slate-12)' }}
              >
                {isDragging ? t('chat.dropFilesHere') : t('action.upload')}
              </Text>
              <Text size="1" style={{ color: 'var(--slate-11)' }}>
                {t('chat.supportsFileTypes', { types: SUPPORTED_FILE_TYPES.join(', ') })}
              </Text>
              <Text size="1" style={{ color: 'var(--slate-11)' }}>
                {uploadedFiles.length > 0
                  ? t('chat.uploadFilesRemaining', {
                      remaining: CHAT_ATTACHMENT_MAX_FILES - uploadedFiles.length,
                      total: CHAT_ATTACHMENT_MAX_FILES,
                    })
                  : t('chat.uploadFilesLimit', { count: CHAT_ATTACHMENT_MAX_FILES })}
              </Text>
            </Flex>
          </Box>
        </Flex>
      )}

      {/* Attachments ride inside the bar as the first row of the text column, 12px above the text: the selected
          sources and pastes on one rail. */}
      {pillStripVisible({ inlineFilterPanelOpen, inlinePanelOpen, showSelectedCollectionsRow, hasExtraFilterChips, pastedTextCount: pastedTextFiles.length }) && (
        <SelectedFiltersRow
          collections={showSelectedCollectionsRow ? selectedCollections : []}
          removable={!isRegenerateMode}
          onRemove={isRegenerateMode ? undefined : handleRemoveCollection}
          selection={isRegenerateMode ? undefined : mentionSelection}
          onSelectionChange={isRegenerateMode ? undefined : onMentionSelectionChange}
          toolGroups={showSelectedCollectionsRow ? selectedToolGroups : []}
          onRemoveToolGroup={removeSelectedToolGroup}
          onEmptied={() => composerRef.current?.focus()}
        >
          {/* Pastes ride with the text, so they step aside with it. */}
          {!inlinePanelOpen &&
            pastedTextFiles.map((file) => (
              <PastedTextChip
                key={file.id}
                file={file}
                onPreview={() => setTextPreviewFileId(file.id)}
                onRemove={() => removeFile(file.id)}
                onRetry={() => retryFile(file.id)}
              />
            ))}
        </SelectedFiltersRow>
      )}

      {/* Input or expansion panel (mutually exclusive) */}
      {isAgentChat && isAgentStrategyPanelOpen ? (
        <ChatInputExpansionPanel
          open={isAgentStrategyPanelOpen}
          onClose={() => setIsAgentStrategyPanelOpen(false)}
          minHeight="0px"
          height="fit-content"
        >
          <AgentStrategyModePanel
            activeStrategy={settings.agentStrategy}
            onSelect={(strategy) => {
              setAgentStrategy(strategy);
              setIsAgentStrategyPanelOpen(false);
            }}
          />
        </ChatInputExpansionPanel>
      ) : isModelPanelOpen ? (
        <ChatInputExpansionPanel
          id={modelPanelId}
          open={isModelPanelOpen}
          onClose={() => {
            // Escape: the panel goes and focus goes back to the chip that opened it.
            setIsModelPanelOpen(false);
            modelChipRef.current?.focus();
          }}
          height="auto"
        >
          <ModelSelectorPanel
            selectedModel={displayModel}
            onModelSelect={handleModelSelect}
            agentId={agentId}
            allowCompare
          />
        </ChatInputExpansionPanel>
      ) : usesScopedPanel && isAgentResourcesPanelOpen && expansionViewMode === 'inline' ? (
        <ChatInputExpansionPanel
          open={isAgentResourcesPanelOpen}
          onClose={() => {
            setIsAgentResourcesPanelOpen(false);
            setExpansionViewMode('inline');
          }}
        >
          <AgentScopedResourcesPanel
            viewMode="inline"
            onToggleView={handleToggleView}
            scope={isAgentChat ? 'agent' : 'project'}
          />
        </ChatInputExpansionPanel>
      ) : !usesScopedPanel && settings.queryMode === 'agent' && isCollectionsPanelOpen && expansionViewMode === 'inline' ? (
        <ChatInputExpansionPanel
          // The apps panel is 392px tall in both tabs.
          height="392px"
          open={isCollectionsPanelOpen}
          onClose={() => {
            setIsCollectionsPanelOpen(false);
            setExpansionViewMode('inline');
          }}
        >
          <UniversalAgentResourcesPanel
            switches={switches}
            viewMode="inline"
            onToggleView={handleToggleView}
            selection={composerFilters}
            onSelectionChange={variant === 'widget' ? setWidgetFilters : setFilters}
            onClose={dismissExpansionPanels}
          />
        </ChatInputExpansionPanel>
      ) : hubFilterQueryMode && isCollectionsPanelOpen && expansionViewMode === 'inline' ? (
        <ChatInputExpansionPanel
          height="392px"
          open={isCollectionsPanelOpen}
          onClose={() => {
            setIsCollectionsPanelOpen(false);
            setExpansionViewMode('inline');
          }}
        >
          <ConnectorsCollectionsPanel
            selection={composerFilters}
            onSelectionChange={variant === 'widget' ? setWidgetFilters : setFilters}
            onClose={dismissExpansionPanels}
            viewMode="inline"
            onToggleView={handleToggleView}
          />
        </ChatInputExpansionPanel>
      ) : ((usesScopedPanel && isAgentResourcesPanelOpen) || assistantCollectionsOverlayActive) &&
        expansionViewMode === 'overlay' ? (
        /* Render textarea underneath while overlay is open */
        <chatSlots.ComposerField
          rich={composerInput.rich}
          shouldDeferPaste={shouldDeferPaste}
          value={message}
          onChange={setMessage}
          mentions={mentions}
          onMentionsChange={setMentions}
          onKeyDown={handleKeyDown}
          onFocus={() => setIsInputFocused(true)}
          onBlur={() => setIsInputFocused(false)}
          placeholder={resolvedPlaceholder}
          ariaLabel={resolvedPlaceholder}
          mentionParent={mentionParent}
          mentionSelection={mentionSelection}
          onMentionSelectionChange={onMentionSelectionChange}
          mentionContext={mentionContext}
          mentionsOff={mentionsOff}
          muted
        />
      ) : !showUploadArea || isActionMode ? (
        // isActionMode keeps the textarea visible even when showUploadArea is true,
        // so the user can see / edit their query during edit or regenerate flows.
        // In regenerate mode the textarea is disabled and text is rendered dimmed;
        // in edit mode it is fully editable (focused immediately on activation).
        <Box ref={composerBoxRef} style={{ position: 'relative', width: '100%' }}>
          <SlashCommandMenu
            open={slashMenuOpen && !isActionMode}
            entries={slashEntries}
            highlighted={menuIndex}
            onHighlight={setMenuIndex}
            onSelect={selectCommand}
            onDismiss={() => setDismissedMenuText(message)}
            inputRef={composerBoxRef}
            announcement={menuAnnouncement}
            reasonValues={repoReasonValues}
          />
          <chatSlots.ComposerField
            rich={composerInput.rich}
            shouldDeferPaste={shouldDeferPaste}
            ref={composerRef}
            value={message}
            interim={interimTranscript}
            onChange={setMessage}
            mentions={mentions}
            onMentionsChange={setMentions}
            onKeyDown={handleKeyDown}
            onFocus={() => setIsInputFocused(true)}
            onBlur={() => setIsInputFocused(false)}
            placeholder={isListening ? t('chat.listening') : rotatingPlaceholder}
            ariaLabel={isListening ? t('chat.listening') : fieldPlaceholder}
            ariaDescription={!isActionMode && composerHints.length > 0 ? composerHints.join('. ') : undefined}
            readOnly={isRegenerateMode}
            mentionParent={mentionParent}
            mentionSelection={mentionSelection}
            onMentionSelectionChange={onMentionSelectionChange}
            mentionContext={mentionContext}
            mentionsOff={mentionsOff}
            listboxControls={slashMenuOpen ? SLASH_MENU_ID : undefined}
            listboxActiveDescendant={
              slashMenuOpen && slashEntries[menuIndex] ? slashOptionId(slashEntries[menuIndex].id) : undefined
            }
          />
          {outsideProjectMentions.length > 0 && !isActionMode ? (
            <Text as="div" size="1" role="status" data-testid="mention-outside-project" style={{ color: 'var(--amber-11)', padding: '2px 4px' }}>
              {t('chat.atMenu.notInProject', {
                names: outsideProjectMentions.map((node) => node.name).join(', '),
                defaultValue: 'Not in this project, so not sent: {{names}}',
              })}
            </Text>
          ) : null}
          {internalSearchOff && !isActionMode ? (
            <Flex align="center" gap="3" wrap="wrap" style={{ padding: sourcesNotSearched ? 'var(--space-1)' : undefined }}>
              {/* In place before its text, so a screen reader says the text when it comes. */}
              <Text size="1" role="status" data-testid="sources-not-searched" style={{ color: 'var(--amber-11)' }}>
                {sourcesNotSearched ? t('chat.atMenu.internalSearchOff') : null}
              </Text>
              {sourcesNotSearched ? (
                <Button
                  type="button"
                  variant="ghost"
                  color="gray"
                  size="1"
                  className="touch-size"
                  onClick={() => {
                    plusMenuCapabilities.onToggleInternalSearch(true);
                    // The button goes with the line: focus stays in the composer, not on the page.
                    composerRef.current?.focus();
                  }}
                >
                  {t('chat.atMenu.internalSearchTurnOn')}
                </Button>
              ) : null}
            </Flex>
          ) : null}
          {showsNothingOpen ? (
            <NothingOpenLine />
          ) : null}
          {commandState.phase === 'args' && !isActionMode ? <CommandArgsBar state={commandState} /> : null}
          {(commandState.phase === 'builtin' || commandState.phase === 'word') && !isActionMode && !slashMenuOpen ? (
            <BuiltinCommandBar state={commandState} announcement={menuAnnouncement} reasonValues={repoReasonValues} />
          ) : null}
        </Box>
      ) : null}

      {composerInput.overlay}

      {/* Bottom controls: one 40px row (the model group's height) so left/right share one baseline, phones included;
          44px touch targets make it taller. */}
      {/* The first control's box is pulled 7px left so its glyph, not its box, lines up with the text above.
          Not on touch screens, where the controls grow to 44px and there is no space to hang off the edge. */}
      <Flex align="center" justify="between" style={{ width: '100%', minWidth: 0, minHeight: 'var(--space-7)' }}>
        {/* Left side — search-view toggle (hidden for agent-scoped chats, which don't
            support the keyword-search-results view), plus the "+" attach & capabilities button. */}
        <Flex align="center" gap="1" style={{ minWidth: 0 }}>
          {!isAgentChat && (
            <Tooltip
              content={isSearchMode ? t('chat.backToChat', { defaultValue: 'Back to chat' }) : t('form.search')}
              side="top"
            >
              <IconButton
                className="touch-size"
                variant={isSearchMode ? 'soft' : 'ghost'}
                color="gray"
                size="2"
                disabled={isRegenerateMode}
                aria-label={
                  isSearchMode
                    ? t('chat.backToChat', { defaultValue: 'Back to chat' })
                    : t('chat.searchToggle.ariaLabel', { defaultValue: 'Switch to search view' })
                }
                onClick={
                  isSearchMode
                    ? () => {
                        setMode('chat');
                        useChatStore.getState().clearSearchResults();
                      }
                    : () => {
                        useCommandStore.getState().dispatch('newChat');
                        setMode('search');
                      }
                }
                style={{
                  ...composerIconButtonStyle,
                  ...touchTarget(touch),
                  marginLeft: firstToolbarControlPull,
                  cursor: isRegenerateMode ? 'default' : 'pointer',
                }}
              >
                <MaterialIcon
                  name={isSearchMode ? 'chat' : 'search'}
                  size={16}
                  color={isRegenerateMode ? 'var(--slate-5)' : toolbarIconColor}
                />
              </IconButton>
            </Tooltip>
          )}

          {/* "+" menu — attach files & Internal Search / Web Search capability toggles.
              Hidden in the keyword-search-results view (settings.mode === 'search'), which has
              no attach/capabilities concept, same as the old mode picker never showed there. */}
          {!isSearchMode && (
            isMobile ? (
              <IconButton
                variant="ghost"
                color="gray"
                size="2"
                disabled={isRegenerateMode}
                onClick={() => setIsMobilePlusMenuOpen(true)}
                className="touch-size"
                aria-label={
                  showPlusMenuFilterBadge
                    ? t('chat.plusMenu.ariaLabelFiltersApplied', {
                        defaultValue: 'Attach files and capabilities. Search filters applied',
                      })
                    : t('chat.plusMenu.ariaLabel', { defaultValue: 'Attach files and capabilities' })
                }
                style={{ margin: 0, ...touchTarget(isMobile), cursor: isRegenerateMode ? 'default' : 'pointer' }}
              >
                <PlusMenuTriggerIcon
                  color={isRegenerateMode ? 'var(--slate-5)' : activeIconColor}
                  showFilterBadge={showPlusMenuFilterBadge}
                />
              </IconButton>
            ) : (
              <PlusMenuButton
                open={isPlusMenuOpen}
                onOpenChange={(open) => {
                  if (open) {
                    setIsAgentStrategyPanelOpen(false);
                    setIsCollectionsPanelOpen(false);
                    setIsAgentResourcesPanelOpen(false);
                    setIsModelPanelOpen(false);
                    setShowUploadArea(false);
                  }
                  setIsPlusMenuOpen(open);
                }}
                disabled={isRegenerateMode}
                activeIconColor={toolbarIconColor}
                onAttachFiles={toggleUploadArea}
                // Agent chats have no search toggle, so the + is the first control and takes the pull.
                triggerStyle={{ ...touchTarget(touch), ...(isAgentChat ? { marginLeft: firstToolbarControlPull } : null) }}
                {...menuCapabilities}
                repository={repositoryMenuEntry}
                gates={gatesMenuEntry}
              />
            )
          )}

          {isPromptLibraryEnabled && !isSearchMode && (
            <Tooltip content={t('chat.promptLibrary.title')} side="top">
              <IconButton
                type="button"
                className="touch-size"
                variant="ghost"
                color="gray"
                size="2"
                disabled={isRegenerateMode}
                aria-label={t('chat.promptLibrary.title')}
                onClick={() => {
                  // an open panel or upload area hides the text field the prompt goes into
                  dismissExpansionPanels();
                  setIsPromptLibraryOpen(true);
                }}
                style={{ ...composerIconButtonStyle, ...touchTarget(isMobile), cursor: isRegenerateMode ? 'default' : 'pointer' }}
              >
                <MaterialIcon name="bookmarks" size={16} color={isRegenerateMode ? 'var(--slate-5)' : toolbarIconColor} />
              </IconButton>
            </Tooltip>
          )}
          {isPromptLibraryEnabled && promptLibraryShown.value && (
            <PromptLibraryDialog
              open={promptLibraryShown.open}
              onOpenChange={setIsPromptLibraryOpen}
              draft={message}
              onInsert={handleInsertPrompt}
            />
          )}
        </Flex>

        {/* Right side - Controls */}
        <Flex align="center" gap="1" style={{ minWidth: 0, flexShrink: 0 }}>
          {isMobile ? (
            /* Mobile: meatball opens bottom sheet; mic stays inline (attach files lives in the + menu). */
            <Flex align="center" gap="1">
              <IconButton
                aria-label={t('common.moreOptions')}
                variant="ghost"
                color="gray"
                size="2"
                onClick={() => {
                  setMobileOptionsPanel('root');
                  setIsMobileOptionsOpen(true);
                }}
                style={{ margin: 0, ...touchTarget(touch), cursor: 'pointer' }}
              >
                <MaterialIcon name="more_horiz" size={ICON_SIZES.PRIMARY} color={toolbarIconColor} />
              </IconButton>
              <SpeechInputButton
                tooltip={speechTooltip}
                ariaLabel={speechTooltip}
                isListening={isListening}
                isSupported={isSpeechSupported}
                isDisabled={isSpeechButtonDisabled}
                isRegenerateMode={isRegenerateMode}
                activeIconColor={toolbarIconColor}
                onToggle={toggleSpeech}
                style={touchTarget(touch)}
              />
            </Flex>
          ) : isCompactToolbar ? (
            /* Compact desktop: overflow popover with all secondary controls */
            <Popover.Root
              open={isCompactMenuOpen}
              onOpenChange={(open) => {
                setIsCompactMenuOpen(open);
                if (!open) setCompactMenuView('root');
              }}
            >
              <Popover.Trigger>
                <IconButton
                  variant={isCompactMenuOpen ? 'soft' : 'ghost'}
                  color="gray"
                  size="2"
                  style={{ margin: 0, cursor: 'pointer' }}
                  aria-label={t('common.moreOptions')}
                >
                  <MaterialIcon name="more_horiz" size={ICON_SIZES.PRIMARY} color={activeIconColor} />
                </IconButton>
              </Popover.Trigger>
              <Popover.Content
                data-composer-popover=""
                side="top"
                align="end"
                style={{
                  ...COMPOSER_POPOVER_FITS_VIEWPORT,
                  padding: 'var(--space-2)',
                  minWidth: '220px',
                  ...(compactMenuView === 'filters'
                    ? { width: `min(${COMPOSER_PANEL_WIDTH}, calc(100vw - var(--space-6)))`, padding: 'var(--space-3)' }
                    : {}),
                  backgroundColor: 'var(--color-panel-solid)',
                  borderRadius: 'var(--radius-3)',
                  boxShadow: 'var(--shadow-4)',
                }}
              >
                {compactMenuView === 'filters' ? (
                  <Flex direction="column" gap="2">
                    <Button
                      type="button"
                      variant="ghost"
                      color="gray"
                      size="1"
                      onClick={() => setCompactMenuView('root')}
                      style={{ alignSelf: 'flex-start', cursor: 'pointer', margin: 0 }}
                    >
                      <MaterialIcon name="chevron_left" size={16} color="currentColor" />
                      {t('common.back')}
                    </Button>
                    <ComposerFiltersPanel agentKey={isAgentChat ? agentId : null} selection={composerFilters} />
                  </Flex>
                ) : (
                <Flex direction="column" gap="1">
                  {/* Answer only from */}
                  {showComposerFilters && !isRegenerateMode && (
                    <Flex
                      asChild
                      align="center"
                      gap="2"
                      style={{
                        padding: 'var(--space-2) var(--space-2)',
                        borderRadius: 'var(--radius-2)',
                        cursor: 'pointer',
                        border: 'none',
                        background: composerFiltersSet > 0 ? 'var(--olive-3)' : 'transparent',
                        width: '100%',
                        textAlign: 'left',
                        font: 'inherit',
                      }}
                    >
                      <button
                        type="button"
                        data-testid="compact-composer-filters"
                        onClick={() => setCompactMenuView('filters')}
                      >
                        <MaterialIcon name="tune" size={ICON_SIZES.PRIMARY} color={activeIconColor} />
                        <Text size="2" style={{ color: 'var(--slate-12)' }}>
                          {composerFiltersSet > 0
                            ? t('chat.composerFilters.buttonWithCount', { count: composerFiltersSet })
                            : t('chat.composerFilters.button')}
                        </Text>
                      </button>
                    </Flex>
                  )}

                  {/* Collections / Connectors */}
                  {settings.queryMode !== 'web-search' && (
                    <Flex
                      align="center"
                      gap="2"
                      {...pressable(() => {
                        if (isRegenerateMode) return;
                        setIsCompactMenuOpen(false);
                        if (usesScopedPanel) {
                          const next = !isAgentResourcesPanelOpen;
                          if (isAgentResourcesPanelOpen) setExpansionViewMode('inline');
                          dismissExpansionPanels();
                          setIsAgentResourcesPanelOpen(next);
                        } else {
                          const next = !isCollectionsPanelOpen;
                          if (isCollectionsPanelOpen) setExpansionViewMode('inline');
                          dismissExpansionPanels();
                          setIsCollectionsPanelOpen(next);
                        }
                      }, { disabled: isRegenerateMode })}
                      style={{
                        padding: 'var(--space-2) var(--space-2)',
                        borderRadius: 'var(--radius-2)',
                        cursor: isRegenerateMode ? 'default' : 'pointer',
                        opacity: isRegenerateMode ? 0.5 : 1,
                        backgroundColor:
                          (usesScopedPanel ? isAgentResourcesPanelOpen || scopedResourcesCustomized : isCollectionsPanelOpen || (settings.queryMode === 'agent' ? universalAgentResourcesCustomized : selectedKbCount > 0))
                            ? 'var(--olive-3)'
                            : 'transparent',
                      }}
                    >
                      <Box style={{ position: 'relative', display: 'inline-flex' }}>
                        <MaterialIcon name="apps" size={ICON_SIZES.PRIMARY} color={isRegenerateMode ? 'var(--slate-5)' : activeIconColor} />
                        {showResourcesFilterBadge && !(usesScopedPanel ? isAgentResourcesPanelOpen : isCollectionsPanelOpen) && (
                          <Box
                            aria-hidden
                            style={{
                              position: 'absolute',
                              top: -1,
                              right: -1,
                              width: 7,
                              height: 7,
                              borderRadius: '50%',
                              backgroundColor: 'var(--red-9)',
                              boxShadow: '0 0 0 1.5px var(--color-panel-solid)',
                              pointerEvents: 'none',
                            }}
                          />
                        )}
                      </Box>
                      <Text size="2" style={{ color: isRegenerateMode ? 'var(--slate-5)' : 'var(--slate-12)' }}>
                        {isAgentChat
                          ? t('chat.agentResourcesTooltip', { defaultValue: 'Connectors & actions' })
                          : settings.queryMode === 'agent'
                            ? t('chat.agentResourcesTooltip', { defaultValue: 'Connectors, collections & actions' })
                            : t('chat.connectorsTooltip', { defaultValue: 'Connectors & collections' })}
                      </Text>
                    </Flex>
                  )}

                  {/* Model selector */}
                  <Flex
                    align="center"
                    gap="2"
                    data-testid="chat-model-selector"
                    {...pressable(() => {
                      setIsCompactMenuOpen(false);
                      const next = !isModelPanelOpen;
                      dismissExpansionPanels();
                      setIsModelPanelOpen(next);
                    })}
                    style={{
                      padding: 'var(--space-2) var(--space-2)',
                      borderRadius: 'var(--radius-2)',
                      cursor: 'pointer',
                      backgroundColor: isModelPanelOpen ? 'var(--olive-3)' : 'transparent',
                    }}
                  >
                    <MaterialIcon name="memory" size={ICON_SIZES.PRIMARY} color={activeIconColor} />
                    <Text
                      size="2"
                      style={{
                        color: 'var(--slate-12)',
                        overflow: 'hidden',
                        textOverflow: 'ellipsis',
                        whiteSpace: 'nowrap',
                        maxWidth: reasoningEffortLabel ? '110px' : '160px',
                        opacity: displayModel ? 1 : 0.7,
                      }}
                    >
                      {displayModelLabel || t('chat.aiModelsTooltip', { defaultValue: 'AI model' })}
                    </Text>
                    {reasoningEffortLabel && (
                      <Text
                        size="2"
                        style={{ color: 'var(--slate-11)', whiteSpace: 'nowrap', flexShrink: 0 }}
                      >
                        · {reasoningEffortLabel}
                      </Text>
                    )}
                  </Flex>

                  {/* Speech */}
                  {isSpeechSupported && (
                    <Flex
                      align="center"
                      gap="2"
                      {...pressable(() => {
                        if (isSpeechButtonDisabled) return;
                        setIsCompactMenuOpen(false);
                        toggleSpeech();
                      }, { disabled: isSpeechButtonDisabled })}
                      style={{
                        padding: 'var(--space-2) var(--space-2)',
                        borderRadius: 'var(--radius-2)',
                        cursor: isSpeechButtonDisabled ? 'default' : 'pointer',
                        opacity: isSpeechButtonDisabled ? 0.5 : 1,
                        backgroundColor: isListening ? 'var(--olive-3)' : 'transparent',
                      }}
                    >
                      <MaterialIcon
                        name={isListening ? 'mic' : 'mic_none'}
                        size={ICON_SIZES.PRIMARY}
                        color={isListening ? activeToggleColor : activeIconColor}
                      />
                      <Text size="2" style={{ color: 'var(--slate-12)' }}>
                        {isListening ? t('chat.stopListening', { defaultValue: 'Stop listening' }) : t('chat.voiceInput', { defaultValue: 'Voice input' })}
                      </Text>
                    </Flex>
                  )}
                </Flex>
                )}
              </Popover.Content>
            </Popover.Root>
          ) : (
            /* Desktop: full controls */
            <>

              {/* Model, apps and mic share one padded group, which makes the toolbar row 40px. */}
              <Flex align="center" gap="1" p="1">
                  
                {/* Model chip: which model answers, and at what effort. First in the cluster, so it reads as context for
                    the controls after it. Ghost at rest, soft brand while its panel is open, the 32px toolbar height. */}
                <Tooltip content={modelChipTooltip} side="top">
                  <Button
                    ref={modelChipRef}
                    type="button"
                    className="touch-size"
                    variant={isModelPanelOpen ? 'soft' : 'ghost'}
                    color={isModelPanelOpen ? undefined : 'gray'}
                    size="2"
                    m="0"
                    aria-expanded={isModelPanelOpen}
                    aria-controls={isModelPanelOpen ? modelPanelId : undefined}
                    aria-label={modelChipAriaLabel}
                    data-testid="chat-model-selector"
                    onClick={() => {
                      const next = !isModelPanelOpen;
                      dismissExpansionPanels();
                      setIsModelPanelOpen(next);
                    }}
                    style={{
                      // Radix trims a ghost button to its content; give the toolbar box back.
                      margin: 0,
                      boxSizing: 'border-box',
                      height: 'var(--base-button-height)',
                      paddingBlock: 0,
                      paddingInline: 'var(--space-2)',
                      gap: 'var(--space-1)',
                      fontWeight: 'var(--font-weight-regular)',
                      maxWidth: reasoningEffortLevelLabel ? '220px' : '180px',
                      flexShrink: 0,
                      cursor: 'pointer',
                    }}
                  >
                    <MaterialIcon name="memory" size={14} color={toolbarIconColor} style={{ flexShrink: 0 }} />
                    <Text
                      size="1"
                      style={{
                        color: toolbarIconColor,
                        whiteSpace: 'nowrap',
                        overflow: 'hidden',
                        textOverflow: 'ellipsis',
                        minWidth: 0,
                        opacity: displayModel ? 1 : 0.7,
                      }}
                    >
                      {displayModelLabel}
                    </Text>
                    {reasoningEffortLevelLabel && (
                      <>
                        <Text size="1" aria-hidden style={{ color: 'var(--gray-a11)', flexShrink: 0 }}>
                          ·
                        </Text>
                        <Text size="1" style={{ color: 'var(--text-secondary)', whiteSpace: 'nowrap', flexShrink: 0 }}>
                          {reasoningEffortLevelLabel}
                        </Text>
                      </>
                    )}
                  </Button>
                </Tooltip>
                {!usesScopedPanel && settings.queryMode !== 'web-search' ? (
                  <Tooltip
                  content={
                    settings.queryMode === 'agent'
                      ? t('chat.agentResourcesTooltip', { defaultValue: 'Connectors, collections & actions' })
                      : t('chat.connectorsTooltip')
                  }
                  side="top"
                >
                    <IconButton
                      className="touch-size"
                      variant="ghost"
                      color="gray"
                      size="2"
                      disabled={isRegenerateMode}
                      aria-label={
                        settings.queryMode === 'agent'
                          ? t('chat.agentResourcesTooltip', { defaultValue: 'Connectors, collections & actions' })
                          : t('chat.connectorsTooltip')
                      }
                      onClick={() => {
                        setIsCollectionsPanelOpen((prev) => {
                          if (prev) setExpansionViewMode('inline');
                          return !prev;
                        });
                        setIsPlusMenuOpen(false);
                        setIsAgentStrategyPanelOpen(false);
                        setIsModelPanelOpen(false);
                        setShowUploadArea(false);
                      }}
                      style={{
                        ...composerIconButtonStyle,
                        ...touchTarget(touch),
                        cursor: isRegenerateMode ? 'default' : 'pointer',
                        backgroundColor: isCollectionsPanelOpen ? 'var(--fill-muted)' : undefined,
                      }}
                    >
                      <Box style={{ position: 'relative', display: 'inline-flex' }}>
                        <MaterialIcon name="apps" size={16} color={isRegenerateMode ? undefined : toolbarIconColor} />
                        {showAppsButtonDot && !isCollectionsPanelOpen && (
                          <Box
                            aria-hidden
                            style={{
                              position: 'absolute',
                              top: -1,
                              right: -1,
                              width: 7,
                              height: 7,
                              borderRadius: '50%',
                              backgroundColor: 'var(--red-9)',
                              boxShadow: '0 0 0 1.5px var(--color-panel-solid)',
                              pointerEvents: 'none',
                            }}
                          />
                        )}
                      </Box>
                    </IconButton>
                  </Tooltip>
                ) : usesScopedPanel ? (
                  <Tooltip
                    content={
                      isAgentChat || settings.queryMode === 'agent'
                        ? t('chat.agentResourcesTooltip')
                        : t('chat.connectorsTooltip')
                    }
                    side="top"
                  >
                    <IconButton
                      className="touch-size"
                      variant="ghost"
                      color="gray"
                      size="2"
                      disabled={isRegenerateMode}
                      aria-label={
                        isAgentChat || settings.queryMode === 'agent'
                          ? t('chat.agentResourcesTooltip')
                          : t('chat.connectorsTooltip')
                      }
                      onClick={() => {
                        setIsAgentResourcesPanelOpen((prev) => {
                          if (prev) setExpansionViewMode('inline');
                          return !prev;
                        });
                        setIsPlusMenuOpen(false);
                        setIsAgentStrategyPanelOpen(false);
                        setIsCollectionsPanelOpen(false);
                        setIsModelPanelOpen(false);
                        setShowUploadArea(false);
                      }}
                      style={{
                        ...composerIconButtonStyle,
                        ...touchTarget(touch),
                        cursor: isRegenerateMode ? 'default' : 'pointer',
                        backgroundColor: isAgentResourcesPanelOpen ? 'var(--fill-muted)' : undefined,
                      }}
                    >
                      <Box style={{ position: 'relative', display: 'inline-flex' }}>
                        <MaterialIcon name="apps" size={16} color={isRegenerateMode ? undefined : toolbarIconColor} />
                        {showAppsButtonDot && !isAgentResourcesPanelOpen && (
                          <Box
                            aria-hidden
                            style={{
                              position: 'absolute',
                              top: -1,
                              right: -1,
                              width: 7,
                              height: 7,
                              borderRadius: '50%',
                              backgroundColor: 'var(--red-9)',
                              boxShadow: '0 0 0 1.5px var(--color-panel-solid)',
                              pointerEvents: 'none',
                            }}
                          />
                        )}
                      </Box>
                    </IconButton>
                  </Tooltip>
                ) : null}
                {showComposerFilters && !isRegenerateMode && (
                  <ComposerFiltersPopover
                    open={isComposerFiltersOpen}
                    onOpenChange={(open) => {
                      if (open) dismissExpansionPanels();
                      setIsComposerFiltersOpen(open);
                    }}
                    agentKey={isAgentChat ? agentId : null}
                    selection={composerFilters}
                  >
                    <ComposerFiltersButton
                      iconColor={toolbarIconColor}
                      active={isComposerFiltersOpen}
                      style={{ ...composerIconButtonStyle, ...touchTarget(touch) }}
                    />
                  </ComposerFiltersPopover>
                )}
                <SpeechInputButton
                  tooltip={speechTooltip}
                  ariaLabel={speechTooltip}
                  isListening={isListening}
                  isSupported={isSpeechSupported}
                  isDisabled={isSpeechButtonDisabled}
                  isRegenerateMode={isRegenerateMode}
                  activeIconColor={toolbarIconColor}
                  onToggle={toggleSpeech}
                  style={{ '--accent-a3': modeColors.bg } as React.CSSProperties}
                />
              </Flex>
            </>
          )}

          {/* Send / Stop button; while a durable run streams, a message joins it */}
          {canSteer && (message.trim() || hasSendableAttachment) && (
            <IconButton
              variant="solid"
              size="2"
              onClick={handleSubmit}
              aria-label={t('chat.steering.send')}
              data-testid="chat-steer-button"
              style={{ margin: 0, backgroundColor: activeToggleColor }}
            >
              <MaterialIcon name="arrow_upward" size={ICON_SIZES.PRIMARY} color="white" />
            </IconButton>
          )}
          {showStop ? (
            // aria-disabled, not disabled, once Stop is pressed: a disabled button drops keyboard focus to the page.
            <IconButton
              className="touch-size"
              variant="solid"
              size="2"
              onClick={(event) => { if (!endsDoubleClickOnSend(event)) handleStopStream(); }}
              onFocus={() => { stopHadFocusRef.current = true; }}
              onBlur={() => { stopHadFocusRef.current = false; }}
              aria-disabled={isStopping || undefined}
              aria-label={t('chat.stopGenerating', { defaultValue: 'Stop generating' })}
              data-testid="chat-stop-button"
              style={{
                ...composerIconButtonStyle,
                ...touchTarget(touch),
                cursor: isStopping ? 'default' : 'pointer',
              }}
            >
              <StopMark />
            </IconButton>
          ) : (
            // Soft gray while there is nothing to send, the brand solid once there is.
            <IconButton
              className="touch-size"
              variant={canSubmit ? 'solid' : 'soft'}
              color={canSubmit ? undefined : 'gray'}
              size="2"
              onClick={(event) => {
                if (!canSubmit) {
                  event.preventDefault();
                  return;
                }
                sendClickedAt = Date.now();
                handleSubmit(event);
              }}
              aria-disabled={!canSubmit}
              aria-label={t('chat.sendMessage')}
              style={{
                ...composerIconButtonStyle,
                ...touchTarget(touch),
                cursor: canSubmit ? 'pointer' : 'default',
                transition: 'background-color var(--motion-micro) var(--motion-ease)',
                // Radix draws a soft button's focus outline in --accent-8 (a pale gray here); every other variant
                // uses the product focus ring. Point it there so the ring reads the same at rest and when sendable.
                '--accent-8': 'var(--focus-ring)',
              } as React.CSSProperties}
            >
              <MaterialIcon name="arrow_upward" size={16} />
            </IconButton>
          )}
        </Flex>
      </Flex>

      {/* Drop overlay — shown only when the dedicated upload area is NOT open.
          When showUploadArea=true the inner drop box handles drag/drop directly. */}
      {isPanelDragging && !showUploadArea && (
        <Box
          style={{
            position: 'absolute',
            inset: 0,
            zIndex: 10,
            borderRadius: 'inherit',
            border: '2px dashed var(--accent-8)',
            backgroundColor: 'var(--accent-2)',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            flexDirection: 'column',
            gap: 'var(--space-2)',
            pointerEvents: 'none',
          }}
        >
          <MaterialIcon name="file_upload" size={36} color="var(--accent-11)" />
          <Text size="3" weight="medium" style={{ color: 'var(--accent-11)' }}>
            {t('chat.dropFilesHere')}
          </Text>
          <Text size="1" style={{ color: 'var(--slate-11)' }}>
            {t('chat.supportsFileTypes', { types: SUPPORTED_FILE_TYPES.join(', ') })}
          </Text>
          <Text size="1" style={{ color: 'var(--slate-11)' }}>
            {uploadedFiles.length > 0
              ? t('chat.uploadFilesRemaining', {
                  remaining: CHAT_ATTACHMENT_MAX_FILES - uploadedFiles.length,
                  total: CHAT_ATTACHMENT_MAX_FILES,
                })
              : t('chat.uploadFilesLimit', { count: CHAT_ATTACHMENT_MAX_FILES })}
          </Text>
        </Box>
      )}
    </Flex>
    </Flex>

    {/* Pasted-text attachment preview — composer chip click (pre-send) */}
    {textPreviewFileId && (() => {
      const previewFile = uploadedFiles.find((f) => f.id === textPreviewFileId);
      if (!previewFile) return null;
      return (
        <TextPreviewDialog
          key={previewFile.id}
          open
          onOpenChange={(open) => {
            if (!open) setTextPreviewFileId(null);
          }}
          title={t('chat.attachments.pastedText', { defaultValue: 'Pasted text' })}
          loadText={() => previewFile.file.text()}
          onShowInTextField={() => handleShowInTextField(previewFile)}
        />
      );
    })()}

    {/* Mobile query options sheet — meatball → sheet flow */}
    <MobileQueryOptionsSheet
      open={isMobileOptionsOpen}
      onOpenChange={setIsMobileOptionsOpen}
      isAgentChat={isAgentChat}
      isProjectChat={isProjectChat}
      agentId={agentId}
      switches={switches}
      selection={composerFilters}
      onSelectionChange={variant === 'widget' ? setWidgetFilters : setFilters}
      showFilters={showComposerFilters && !isRegenerateMode}
      initialPanel={mobileOptionsPanel}
    />

    <WebSearchSetupDialog
      open={isWebSearchSetupOpen}
      onOpenChange={setIsWebSearchSetupOpen}
      switchedOff={webSearchSwitchedOff}
    />

    {/* Mobile "+" menu sheet — attach files & Internal Search / Web Search toggles */}
    <PlusMenuSheet
      open={isMobilePlusMenuOpen}
      onOpenChange={setIsMobilePlusMenuOpen}
      onAttachFiles={toggleUploadArea}
      {...menuCapabilities}
      repository={repositoryMenuEntry}
      gates={gatesMenuEntry}
    />

    {/* Overlay panel — collections (assistant) or agent resources (overlay mode) */}
    <ChatInputOverlayPanel
      open={ownOverlayOpen}
      onCollapse={() => setExpansionViewMode('inline')}
    >
      {usesScopedPanel ? (
        <AgentScopedResourcesPanel
          viewMode="overlay"
          onToggleView={handleToggleView}
          scope={isAgentChat ? 'agent' : 'project'}
        />
      ) : settings.queryMode === 'agent' ? (
        <UniversalAgentResourcesPanel
          switches={switches}
          viewMode="overlay"
          onToggleView={handleToggleView}
          selection={composerFilters}
          onSelectionChange={variant === 'widget' ? setWidgetFilters : setFilters}
          onClose={dismissExpansionPanels}
        />
      ) : hubFilterQueryMode ? (
        <ConnectorsCollectionsPanel
          selection={composerFilters}
          onSelectionChange={variant === 'widget' ? setWidgetFilters : setFilters}
          viewMode="overlay"
          onToggleView={handleToggleView}
        />
      ) : null}
    </ChatInputOverlayPanel>

    </>
  );
}
