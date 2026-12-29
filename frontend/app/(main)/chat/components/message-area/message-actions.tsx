'use client';

import React, { useState, useCallback, useEffect, useRef } from 'react';
import { useRouter } from 'next/navigation';
import { Flex, Box, Text, Popover, Tooltip, DropdownMenu, TextArea } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { IconButton } from '@/app/components/ui/icon-button';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { IconSwap } from '@/app/components/ui/icon-swap';
import { IconMenuItem } from '@/app/components/ui/icon-menu-item';
import { ICON_SIZES } from '@/lib/constants/icon-sizes';
import { outsideCode, stripMarkdownAndCitations } from '@/lib/utils/markdown-text';
import type { ModelInfo, AppliedFilters, MessagePart } from '@/chat/types';
import type { CitationMaps } from './response-tabs/citations';
import { useCommandStore } from '@/lib/store/command-store';
import { BUILTIN_BUS } from '../../builtin-commands';
import { ChatMessageExtras, chatExtension, chatModelOptions, FeedbackDislikeExtras } from '@/config';
import { toast } from '@/lib/store/toast-store';
import { getUserFacingErrorMessage } from '@/lib/api/api-error';
import { useChatSpeechSynthesis } from '@/lib/hooks/use-chat-speech-synthesis';
import { AgentsApi } from '@/app/(main)/agents/api';
import { ChatApi, type FeedbackPayload } from '../../api';
import { buildChatHref } from '../../build-chat-url';
import { useChatStore } from '../../store';
import type { CitedAnswer } from '../../utils/cited-answer';
import { modelDisplayLabel } from '../../utils/apply-conversation-model-info';
import { useFeatureFlagsStore, selectProjectsEnabled } from '@/lib/store/feature-flags-store';
import { answerSlotIdNow, useAnswerSlotId, useScopedSlotId } from './answer-slot-scope';
import { toastApiFailure } from '@/lib/api/error-toast';
import { safeRecordUrl } from '@/lib/utils/safe-record-url';

// ========================================
// Types & Constants
// ========================================

type FeedbackValue = 'like' | 'dislike';

interface FeedbackCategory {
  value: string;
  i18nKey: string;
}

const LIKE_CATEGORIES: FeedbackCategory[] = [
  { value: 'excellent_answer', i18nKey: 'chat.feedbackCategoryExcellentAnswer' },
  { value: 'well_explained', i18nKey: 'chat.feedbackCategoryWellExplained' },
  { value: 'helpful_citations', i18nKey: 'chat.feedbackCategoryHelpfulCitations' },
  { value: 'other', i18nKey: 'chat.feedbackCategoryOther' },
];

const DISLIKE_CATEGORIES: FeedbackCategory[] = [
  { value: 'incorrect_information', i18nKey: 'chat.feedbackCategoryIncorrectInfo' },
  { value: 'missing_information', i18nKey: 'chat.feedbackCategoryMissingInfo' },
  { value: 'irrelevant_information', i18nKey: 'chat.feedbackCategoryIrrelevantInfo' },
  { value: 'unclear_explanation', i18nKey: 'chat.feedbackCategoryUnclearExplanation' },
  { value: 'poor_citations', i18nKey: 'chat.feedbackCategoryPoorCitations' },
  { value: 'other', i18nKey: 'chat.feedbackCategoryOther' },
];

const OTHER_VALUE = 'other';

/**
 * The answer toolbar's icon buttons: a 32px ghost box around a 16px glyph, the
 * same recipe for every action so the row reads as one set. On a touch screen the
 * box grows to the 44px target.
 */
interface MessageActionsProps {
  /** Tighter bottom spacing, for a reply row that has a line under it. */
  compact?: boolean;
  /** The raw markdown content of the message */
  content: string;
  /** What the run answered before `content`, each with its own citations: Copy takes them too, in order. */
  earlierAnswers?: readonly CitedAnswer[];
  /** Citation maps for resolving [N] markers in copied markdown */
  citationMaps?: CitationMaps;
  /** Model info for displaying mode + model labels */
  modelInfo?: ModelInfo;
  /** Whether the message is currently streaming */
  isStreaming?: boolean;
  /** Backend _id of the bot_response (used for regenerate) */
  messageId?: string;
  /** The original question text (used for regenerate to populate input) */
  question?: string;
  /** Whether this is the last bot message in the conversation */
  isLastMessage?: boolean;
  /** Filters that were active when this message was originally sent */
  appliedFilters?: AppliedFilters;
  /** Persisted feedback value — initialises the like/dislike button state on load */
  feedbackInfo?: { value?: 'like' | 'dislike' };
  /** False for a reply that ran an action a person approved: regenerating could run it again. */
  canRegenerate?: boolean;
  /** A durable run wrote it (G-15). */
  runLinked?: boolean;
  /** The answer's tool activity. */
  parts?: MessagePart[];
  /** Offer Regenerate on the last answer. Defaults to the owner rule: not on a chat someone shared with the viewer. */
  allowRegenerate?: boolean;
  /** Offer Helpful and Not helpful. Defaults to the owner rule: not on an agent chat someone shared with the viewer. */
  allowFeedback?: boolean;
  /** Offer Fork. Defaults to the owner rule: not on a chat someone shared with the viewer. */
  allowFork?: boolean;
  /** First on the row: the answer's Sources. */
  leadingActions?: React.ReactNode;
  /** A group chat's answer: its Sources, Reply and Share, and its spacing in the room. `leadingActions` is not drawn. */
  room?: RoomToolbar;
}

/** What a group chat adds to its answer's row: Reply after Copy, Share after Fork (Sources comes first in every chat). */
export interface RoomToolbar {
  sources?: React.ReactNode;
  /** Quotes the start of the answer into the composer; unset for someone who can't write. */
  onReply?: () => void;
  /** Reply's tooltip when replying says more than "Reply". */
  replyHint?: string;
  share?: React.ReactNode;
}

const citationOf = (chunkIndex: number, { citations, citationsOrder }: CitationMaps) => citations[citationsOrder[chunkIndex]];

/**
 * Replace [N] citation markers in markdown with [recordName](webUrl) links
 * using the resolved citation data, or with [recordName] where there is no usable
 * URL. A source the reader can't open has no name here: its marker is removed.
 * Code, and a number that is no citation of this answer, stay as they are.
 */
function resolveMarkdownCitations(text: string, citationMaps?: CitationMaps): string {
  if (!citationMaps) return text;
  return outsideCode(text, (words) => words.replace(/([ \t]*)\[{1,2}(\d+)\]{1,2}/g, (marker, space: string, numStr: string) => {
    const citation = citationOf(parseInt(numStr, 10), citationMaps);
    if (!citation) return marker;
    const link = citation.hideWeburl ? undefined : safeRecordUrl(citation.webUrl);
    const name = (citation.recordName ?? '').replace(/\.[^/.]+$/, '');
    // A record's link is a path in this app: with the address in front it opens from anywhere it is pasted.
    if (link) return `${space}[${name}](${new URL(link, window.location.origin).href})`;
    return name ? `${space}[${name}]` : '';
  }));
}

const joinAnswers = (texts: string[]): string => texts.filter((text) => text.trim() !== '').join('\n\n');

async function submitFeedbackToApi(
  scopedSlotId: string | null,
  messageId: string,
  payload: FeedbackPayload,
): Promise<void> {
  const slotId = answerSlotIdNow(scopedSlotId);
  const slot = slotId ? useChatStore.getState().slots[slotId] : null;
  const convId = slot?.convId;
  if (!convId) return;

  const agentId = slot?.threadAgentId;
  if (agentId) {
    await ChatApi.submitAgentFeedback(agentId, convId, messageId, payload);
  } else {
    await ChatApi.submitFeedback(convId, messageId, payload);
  }
}

// ========================================
// Component
// ========================================


/**
 * The new chat a fork made, listed where the rail shows it, without reloading the rail: the agent's chats for an
 * agent's chat, its project's own rail for a project chat (Your chats lists none of those while Projects is on), and
 * Your chats otherwise.
 */
function listForkedChat(result: { id: string; title: string; projectId?: string }, agentId: string | null | undefined) {
  const store = useChatStore.getState();
  const now = Date.now();
  const at = new Date(now).toISOString();
  const row = {
    id: result.id,
    title: result.title,
    createdAt: at,
    updatedAt: at,
    lastActivityAt: now,
    isShared: false,
    sharedWith: [],
    isOwner: true,
    ...(result.projectId ? { projectId: result.projectId } : {}),
  };
  if (agentId) {
    if (store.agentConversationsAgentId === agentId) store.insertConversationRow(row, 'agentConversations');
    return;
  }
  if (result.projectId) store.bumpProjectsVersion();
  if (!result.projectId || !selectProjectsEnabled(useFeatureFlagsStore.getState())) {
    store.insertConversationRow(row, 'conversations');
  }
}

export function MessageActions({
  content,
  earlierAnswers,
  citationMaps,
  modelInfo,
  isStreaming = false,
  messageId,
  question,
  isLastMessage = false,
  appliedFilters,
  feedbackInfo,
  canRegenerate = true,
  runLinked = false,
  allowRegenerate,
  allowFeedback,
  allowFork,
  leadingActions,
  room,
  compact = false,
}: MessageActionsProps) {
  const [feedbackGiven, setFeedbackGiven] = useState<FeedbackValue | null>(feedbackInfo?.value ?? null);
  const [copyPopoverOpen, setCopyPopoverOpen] = useState(false);
  const [copiedTooltipOpen, setCopiedTooltipOpen] = useState(false);
  const [copiedMessage, setCopiedMessage] = useState('');
  const copiedTooltipTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const [isForking, setIsForking] = useState(false);
  const { t, i18n } = useTranslation();
  const router = useRouter();
  const forkLabel = isLastMessage ? t('chat.fork') : t('chat.forkFromHere');
  const scopedSlotId = useScopedSlotId();
  const answerSlotId = useAnswerSlotId();
  const ownsChat = useChatStore((s) => (answerSlotId ? s.slots?.[answerSlotId]?.isOwner : undefined) !== false);
  const isTemporaryChat = useChatStore((s) => {
    const slot = answerSlotId ? s.slots?.[answerSlotId] : undefined;
    return Boolean(slot?.isTemporaryChat || slot?.openedTemporaryChat);
  });
  const canFork = (allowFork ?? ownsChat) && !isTemporaryChat;
  // Only the owner may rate or regenerate an agent chat (the server refuses a recipient with 404),
  // so a recipient of a shared agent chat is not offered those buttons.
  const isAgentThread = useChatStore((s) => Boolean(answerSlotId && s.slots?.[answerSlotId]?.threadAgentId));
  const canGiveFeedback = allowFeedback ?? (ownsChat || !isAgentThread);

  // ── Like popover state ──
  const [likeOpen, setLikeOpen] = useState(false);
  const [likeShowOther, setLikeShowOther] = useState(false);
  const [likeComment, setLikeComment] = useState('');
  const [likeSubmitting, setLikeSubmitting] = useState(false);

  // ── Dislike popover state ──
  const [dislikeOpen, setDislikeOpen] = useState(false);
  const [dislikeShowOther, setDislikeShowOther] = useState(false);
  const [dislikeComment, setDislikeComment] = useState('');
  const [dislikeSubmitting, setDislikeSubmitting] = useState(false);
  // Fields the popover's extras add to this rating's body; reset each time it opens.
  const [dislikeExtra, setDislikeExtra] = useState<Record<string, unknown>>({});

  const switchingRef = useRef(false);
  const dislikeButtonRef = useRef<HTMLButtonElement>(null);
  // The press that closed the Like form was on Dislike: the person changed their mind.
  const pressedDislike = useRef(false);
  // A group chat's ⋯, which a Like or Dislike form picked there opens from, and that pick until the menu has closed.
  const moreRef = useRef<HTMLButtonElement>(null);
  const picked = useRef<'like' | 'dislike' | null>(null);
  // A Dislike not set yet is behind ⋯: a Like form closed by opening ⋯ waits for the menu, as the next pick may be it.
  const moreOpen = useRef(false);
  const likeWaits = useRef(false);

  const { isSpeaking, isSupported: isTtsSupported, speak, stop: stopSpeech } = useChatSpeechSynthesis({
    lang: i18n.language,
    onError: (error, refusal, cause) => {
      if (refusal) {
        toast.error(refusal);
      } else if (error === 'not-supported') {
        toast.error(t('chat.ttsNotSupported'));
      } else {
        // The server's reason when it wrote one for a reader; otherwise our own line.
        toast.error(getUserFacingErrorMessage(cause, t('chat.ttsFailed')));
      }
    },
  });

  const handleReadAloud = useCallback(() => {
    if (isSpeaking) {
      stopSpeech();
    } else {
      const plainText = stripMarkdownAndCitations(content);
      speak(plainText);
    }
  }, [isSpeaking, stopSpeech, content, speak]);

  // ── Thumbs up ──
  const handleLikeClick = useCallback(() => {
    if (!messageId) return;
    if (dislikeOpen) {
      switchingRef.current = true;
      setDislikeOpen(false);
    }
    setLikeShowOther(false);
    setLikeComment('');
    setLikeOpen(true);
  }, [messageId, dislikeOpen]);

  const handleLikeChipClick = useCallback(async (cat: FeedbackCategory) => {
    if (!messageId) return;
    if (cat.value === OTHER_VALUE) {
      setLikeShowOther(true);
      return;
    }
    setLikeOpen(false);
    try {
      await submitFeedbackToApi(scopedSlotId, messageId, { isHelpful: true, categories: [cat.value] });
      // Pressed once saved, as the form's own submit does: a failed save leaves the button as it was.
      setFeedbackGiven('like');
      toast.success(t('chat.thankYouForFeedback'), { description: t('chat.feedbackHelpsImprove') });
    } catch (error) {
      toastApiFailure(error, t('chat.feedbackError', 'Failed to submit feedback'));
    }
  }, [messageId, scopedSlotId, t]);

  const handleLikeOtherSubmit = useCallback(async () => {
    if (!messageId) return;
    setLikeSubmitting(true);
    try {
      await submitFeedbackToApi(scopedSlotId, messageId, {
        isHelpful: true,
        categories: [OTHER_VALUE],
        ...(likeComment.trim() ? { comments: { positive: likeComment.trim() } } : {}),
      });
      setFeedbackGiven('like');
      setLikeOpen(false);
      toast.success(t('chat.thankYouForFeedback'), { description: t('chat.feedbackHelpsImprove') });
    } catch (error) {
      toastApiFailure(error, t('chat.feedbackError', 'Failed to submit feedback'));
    } finally {
      setLikeSubmitting(false);
    }
  }, [messageId, likeComment, scopedSlotId, t]);

  // The reason is optional, so a form closed without one still saves the Like.
  const saveLikeAlone = useCallback(() => {
    if (!messageId) return;
    submitFeedbackToApi(scopedSlotId, messageId, { isHelpful: true }).then(
      () => {
        setFeedbackGiven('like');
        toast.success(t('chat.thankYouForFeedback'), { description: t('chat.feedbackHelpsImprove') });
      },
      (error) => toastApiFailure(error, t('chat.feedbackError', 'Failed to submit feedback')),
    );
  }, [messageId, scopedSlotId, t]);

  const handleLikePopoverClose = useCallback(() => {
    if (switchingRef.current) {
      switchingRef.current = false;
      return;
    }
    setLikeShowOther(false);
    setLikeComment('');
    setLikeOpen(false);
    const toDislike = pressedDislike.current;
    pressedDislike.current = false;
    if (toDislike || likeSubmitting || feedbackGiven === 'like') return;
    if (moreOpen.current) likeWaits.current = true;
    else saveLikeAlone();
  }, [likeSubmitting, feedbackGiven, saveLikeAlone]);

  // ── Thumbs down ──
  const handleDislikeClick = useCallback(() => {
    if (!messageId) return;
    if (likeOpen) {
      switchingRef.current = true;
      setLikeOpen(false);
    }
    setDislikeShowOther(false);
    setDislikeComment('');
    setDislikeExtra({});
    setDislikeOpen(true);
  }, [messageId, likeOpen]);

  const handleDislikeChipClick = useCallback(async (cat: FeedbackCategory) => {
    if (!messageId) return;
    if (cat.value === OTHER_VALUE) {
      setDislikeShowOther(true);
      return;
    }
    setDislikeOpen(false);
    try {
      await submitFeedbackToApi(scopedSlotId, messageId, {
        isHelpful: false,
        categories: [cat.value],
        ...dislikeExtra,
      });
      // Pressed once saved, as the form's own submit does: a failed save leaves the button as it was.
      setFeedbackGiven('dislike');
      toast.success(t('chat.thankYouForFeedback'), { description: t('chat.feedbackHelpsImprove') });
    } catch (error) {
      toastApiFailure(error, t('chat.feedbackError', 'Failed to submit feedback'));
    }
  }, [messageId, scopedSlotId, t, dislikeExtra]);

  const handleDislikeOtherSubmit = useCallback(async () => {
    if (!messageId) return;
    setDislikeSubmitting(true);
    try {
      await submitFeedbackToApi(scopedSlotId, messageId, {
        isHelpful: false,
        categories: [OTHER_VALUE],
        ...(dislikeComment.trim() ? { comments: { negative: dislikeComment.trim() } } : {}),
        ...dislikeExtra,
      });
      setFeedbackGiven('dislike');
      setDislikeOpen(false);
      toast.success(t('chat.thankYouForFeedback'), { description: t('chat.feedbackHelpsImprove') });
    } catch (error) {
      toastApiFailure(error, t('chat.feedbackError', 'Failed to submit feedback'));
    } finally {
      setDislikeSubmitting(false);
    }
  }, [messageId, dislikeComment, scopedSlotId, t, dislikeExtra]);

  const handleDislikePopoverClose = useCallback(() => {
    if (switchingRef.current) {
      switchingRef.current = false;
      return;
    }
    setDislikeShowOther(false);
    setDislikeComment('');
    setDislikeOpen(false);
  }, []);

  const handleRegenerate = useCallback(() => {
    if (!messageId) return;
    useCommandStore.getState().dispatch('showRegenBar', {
      messageId,
      text: question,
      appliedFilters,
      ...(scopedSlotId ? { slotId: scopedSlotId } : {}),
    });
  }, [messageId, question, appliedFilters, scopedSlotId]);

  const handleFork = useCallback(async () => {
    if (!messageId || isForking) return;
    const forkSlotId = answerSlotIdNow(scopedSlotId);
    const slot = forkSlotId ? useChatStore.getState().slots[forkSlotId] : null;
    const convId = slot?.convId;
    if (!convId) return;

    setIsForking(true);
    try {
      const agentId = slot.threadAgentId;
      const result = agentId
        ? await AgentsApi.forkAgentConversation(agentId, convId, messageId)
        : await ChatApi.forkConversation(convId, messageId);
      listForkedChat(result, agentId);
      // The original keeps its cached copy when the user comes back, so it learns of the fork now, not on reload.
      // Read the slot again: a reload during the request may have changed its forks or the chat it holds.
      const latest = useChatStore.getState();
      const current = forkSlotId ? latest.slots[forkSlotId] : null;
      if (forkSlotId && current?.convId === convId && !current.forks?.some((f) => f.conversationId === result.id)) {
        latest.updateSlot(forkSlotId, {
          forks: [...(current.forks ?? []), { conversationId: result.id, title: result.title, fromMessageId: messageId }],
        });
      }
      router.push(
        buildChatHref({
          agentId,
          conversationId: result.id,
          projectId: result.projectId,
        }),
      );
      toast.success(t('chat.toasts.forkSuccess'));
    } catch (error) {
      toastApiFailure(error, t('chat.toasts.forkError'));
    } finally {
      setIsForking(false);
    }
  }, [messageId, isForking, scopedSlotId, router, t]);

  const copyToClipboard = useCallback(
    async (text: string, message: string) => {
      try {
        await navigator.clipboard.writeText(text);
        setCopyPopoverOpen(false);
        setCopiedMessage(message);
        setCopiedTooltipOpen(true);

        if (copiedTooltipTimerRef.current) clearTimeout(copiedTooltipTimerRef.current);
        copiedTooltipTimerRef.current = setTimeout(() => {
          setCopiedTooltipOpen(false);
        }, 2000);
      } catch {
        // eslint-disable-next-line api-errors/no-toast-without-error -- a clipboard write failed in the browser, not an API call
        toast.error(
          t('chat.copyFailed', { defaultValue: "Couldn't copy. Select the text and copy it manually." }),
        );
      }
    },
    [t],
  );

  const handleCopyMarkdown = useCallback(() => {
    const resolved = joinAnswers([
      ...(earlierAnswers ?? []).map((reply) =>
        resolveMarkdownCitations(chatExtension.answer.toPlainText(reply.text), reply.citationMaps),
      ),
      resolveMarkdownCitations(chatExtension.answer.toPlainText(content), citationMaps),
    ]);
    copyToClipboard(resolved, t('chat.copiedAsMarkdown'));
  }, [content, earlierAnswers, citationMaps, copyToClipboard, t]);

  const availableModels = useChatStore((s) => s.settings.availableModels);

  const handleCopyText = useCallback(() => {
    // Each on its own: a reply that starts with a source marker would take the empty line before it along.
    const plain = (text: string, maps?: CitationMaps) =>
      stripMarkdownAndCitations(
        chatExtension.answer.toPlainText(text),
        maps && ((n) => citationOf(n, maps) !== undefined),
      );
    const plainText = joinAnswers([
      ...(earlierAnswers ?? []).map((reply) => plain(reply.text, reply.citationMaps)),
      plain(content, citationMaps),
    ]);
    copyToClipboard(plainText, t('chat.copiedAsText'));
  }, [content, earlierAnswers, citationMaps, copyToClipboard, t]);

  // `/copy` and `/feedback` (SLASH2) act on the last answer with these same handlers; none while it streams.
  const actionsRef = useRef<HTMLDivElement>(null);
  const builtinsOn = isLastMessage && !isStreaming;
  useEffect(() => {
    if (!builtinsOn) return undefined;
    const { register, unregister } = useCommandStore.getState();
    register(BUILTIN_BUS.copyLastAnswer, () => handleCopyMarkdown());
    return () => unregister(BUILTIN_BUS.copyLastAnswer);
  }, [builtinsOn, handleCopyMarkdown]);
  useEffect(() => {
    if (!builtinsOn || !messageId) return undefined;
    const { register, unregister } = useCommandStore.getState();
    register(BUILTIN_BUS.feedbackLastAnswer, (payload) => {
      actionsRef.current?.scrollIntoView({ block: 'nearest' });
      if (payload === 'like') handleLikeClick();
      else handleDislikeClick();
    });
    return () => unregister(BUILTIN_BUS.feedbackLastAnswer);
  }, [builtinsOn, messageId, handleLikeClick, handleDislikeClick]);

  if (isStreaming) return null;

  const likeControl = (
    <>
        {/* ── Thumbs up with optional comment popover ── */}
        {messageId && canGiveFeedback && (
          <Popover.Root open={likeOpen} onOpenChange={(open) => { if (!open) handleLikePopoverClose(); }}>
            {/* Behind ⋯ until set: the form opens from there. */}
            {feedbackGiven !== 'like' ? (
              <Popover.Anchor virtualRef={moreRef as React.RefObject<HTMLButtonElement>} />
            ) : (
            <Tooltip content={t('chat.like')} side="top">
              <Popover.Trigger>
                <IconButton
                  size="md"
                  className="touch-size"
                  active
                  onClick={handleLikeClick}
                  aria-label={t('chat.like')}
                >
                  <MaterialIcon name="thumb_up" size={ICON_SIZES.SECONDARY} variant="filled" />
                </IconButton>
              </Popover.Trigger>
            </Tooltip>
            )}
            <Popover.Content
              side="top"
              align="start"
              // A form opened from ⋯ has no button of its own to hand the focus back to.
              onCloseAutoFocus={(event) => { event.preventDefault(); moreRef.current?.focus(); }}
              onPointerDownOutside={(event) => {
                pressedDislike.current = dislikeButtonRef.current?.contains(event.target as Node) ?? false;
              }}
              size="2"
              maxWidth="360px"
              style={{ width: 'calc(100vw - var(--space-6))' }}
            >
              <FeedbackForm
                title={t('chat.feedbackLikeTitle', 'What did you like about this response? (optional)')}
                placeholder={t('chat.feedbackOtherPlaceholder', 'Add specific details...')}
                categories={LIKE_CATEGORIES}
                writing={likeShowOther}
                comment={likeComment}
                submitting={likeSubmitting}
                onPick={handleLikeChipClick}
                onComment={setLikeComment}
                onBack={() => setLikeShowOther(false)}
                onSubmit={handleLikeOtherSubmit}
                onClose={handleLikePopoverClose}
              />
            </Popover.Content>
          </Popover.Root>
        )}
    </>
  );
  const dislikeControl = (
    <>
        {/* ── Thumbs down with category chips + optional text ── */}
        {messageId && canGiveFeedback && (
          <Popover.Root open={dislikeOpen} onOpenChange={(open) => { if (!open) handleDislikePopoverClose(); }}>
            {/* Behind ⋯ until set: the form opens from there. */}
            {feedbackGiven !== 'dislike' ? (
              <Popover.Anchor virtualRef={moreRef as React.RefObject<HTMLButtonElement>} />
            ) : (
            <Tooltip content={t('chat.dislike')} side="top">
              <Popover.Trigger>
                <IconButton
                  size="md"
                  className="touch-size"
                  ref={dislikeButtonRef}
                  active
                  onClick={handleDislikeClick}
                  aria-label={t('chat.dislike')}
                >
                  <MaterialIcon name="thumb_down" size={ICON_SIZES.SECONDARY} variant="filled" />
                </IconButton>
              </Popover.Trigger>
            </Tooltip>
            )}
            <Popover.Content
              side="top"
              align="start"
              // A form opened from ⋯ has no button of its own to hand the focus back to.
              onCloseAutoFocus={(event) => { event.preventDefault(); moreRef.current?.focus(); }}
              size="2"
              maxWidth="360px"
              style={{ width: 'calc(100vw - var(--space-6))' }}
            >
              <FeedbackForm
                title={t('chat.feedbackDislikeTitle', "What didn't you like about this response?")}
                placeholder={t('chat.feedbackDislikeOtherPlaceholder', 'Please describe the issue...')}
                categories={DISLIKE_CATEGORIES}
                writing={dislikeShowOther}
                comment={dislikeComment}
                submitting={dislikeSubmitting}
                onPick={handleDislikeChipClick}
                onComment={setDislikeComment}
                onBack={() => setDislikeShowOther(false)}
                onSubmit={handleDislikeOtherSubmit}
                onClose={handleDislikePopoverClose}
              >
                <FeedbackDislikeExtras messageId={messageId} runLinked={runLinked} onChange={setDislikeExtra} />
              </FeedbackForm>
            </Popover.Content>
          </Popover.Root>
        )}
    </>
  );
  const copyControl = (
    <>
        {/* Copy with popover & copied tooltip */}
        <Tooltip
          content={copiedTooltipOpen ? copiedMessage : t('chat.copy')}
          open={copiedTooltipOpen ? true : undefined}
          side="top"
          align="center"
          delayDuration={0}
        >
          <Box style={{ display: 'inline-flex', position: 'relative' }}>
            <Popover.Root
              open={copyPopoverOpen}
              onOpenChange={setCopyPopoverOpen}
            >
              <Popover.Trigger>
                <IconButton size="md" className="touch-size" aria-label={copiedTooltipOpen ? copiedMessage : t('chat.copy')}>
                  <IconSwap from="content_copy" to="check" swapped={copiedTooltipOpen} size={ICON_SIZES.SECONDARY} />
                </IconButton>
              </Popover.Trigger>

              <Popover.Content side="bottom" align="start" size="1" style={{ padding: 'var(--space-1)' }}>
                <Flex direction="column">
                  <CopyOption label={t('chat.markdownWithCitations')} onClick={handleCopyMarkdown} />
                  <CopyOption label={t('chat.onlyTextWithoutCitations')} onClick={handleCopyText} />
                </Flex>
              </Popover.Content>
            </Popover.Root>
          </Box>
        </Tooltip>
    </>
  );
  const forkControl = (
    <>
        {messageId && canFork && (
          <Tooltip content={forkLabel} side="top">
            <IconButton size="md" className="touch-size" loading={isForking} onClick={handleFork} aria-label={forkLabel}>
              <MaterialIcon name="call_split" size={ICON_SIZES.SECONDARY} />
            </IconButton>
          </Tooltip>
        )}
    </>
  );
  const readControl = (
    <>
        {/* Read aloud */}
        {isTtsSupported && (
          <Tooltip content={isSpeaking ? t('chat.stopReading') : t('chat.readAloud')} side="top">
            <IconButton
              size="md"
              className="touch-size"
              onClick={handleReadAloud}
              aria-label={isSpeaking ? t('chat.stopReading') : t('chat.readAloud')}
            >
              <MaterialIcon
                name={isSpeaking ? 'stop_circle' : 'volume_up'}
                size={ICON_SIZES.SECONDARY}
                variant={isSpeaking ? 'filled' : 'outlined'}
              />
            </IconButton>
          </Tooltip>
        )}
    </>
  );

  const canRegenerateHere = isLastMessage && Boolean(messageId) && canRegenerate && (allowRegenerate ?? ownsChat);
  const feedbackOn = Boolean(messageId) && canGiveFeedback;
  // ⋯ holds Read aloud and Regenerate, then Like and Dislike less the one you set (it is on the row), a line between
  // the two groups only when both have something.
  const actionItems = [
    isTtsSupported && !isSpeaking && (
      <IconMenuItem key="read" icon="volume_up" onSelect={handleReadAloud}>
        {t('chat.readAloud')}
      </IconMenuItem>
    ),
    canRegenerateHere && (
      <IconMenuItem key="regenerate" icon="refresh" onSelect={handleRegenerate}>
        {t('chat.regenerate')}
      </IconMenuItem>
    ),
  ].filter(Boolean);
  const rateItems = [
    feedbackOn && feedbackGiven !== 'like' && (
      <IconMenuItem key="like" icon="thumb_up_off_alt" onSelect={() => { picked.current = 'like'; }}>
        {t('chat.like')}
      </IconMenuItem>
    ),
    feedbackOn && feedbackGiven !== 'dislike' && (
      <IconMenuItem key="dislike" icon="thumb_down_off_alt" onSelect={() => { picked.current = 'dislike'; }}>
        {t('chat.dislike')}
      </IconMenuItem>
    ),
  ].filter(Boolean);
  const moreItems =
    actionItems.length > 0 && rateItems.length > 0
      ? [...actionItems, <DropdownMenu.Separator key="sep" />, ...rateItems]
      : [...actionItems, ...rateItems];

  // The right side names the model and nothing else: the answer's tabs and its
  // trail already show which searches ran.
  const answerLabel = chatModelOptions.answerLabel(t, modelInfo);
  const catalogModels = Object.values(availableModels).flatMap((entry) => entry.models);
  const modelName = answerLabel?.label || modelDisplayLabel(modelInfo, catalogModels);

  return (
    <>
      <Flex
        ref={actionsRef}
        data-testid="message-actions"
        data-latest={isLastMessage ? 'true' : undefined}
        className="conversation-fade-in"
        align="center"
        justify="between"
        style={{
          width: '100%',
          // A room's row sits close under its answer, the last thing in its turn: the room's gap between turns follows.
          marginTop: room ? 'var(--space-2)' : 'var(--space-5)',
          paddingBottom: room ? 0 : compact ? 'var(--space-1)' : 'var(--space-4)',
          flexWrap: 'wrap',
          rowGap: 'var(--space-1)',
        }}
      >
      {/* ── Left: Action buttons ── */}
      {/* The buttons touch, as the design's row: each 32 px box already pads its glyph. */}
      {/* In a room the first control's glyph lines up with the answer's text: an icon's 32 px box pads it by 8,
          Sources by its 6 px inline padding. */}
      <Flex
        align="center"
        gap="0"
        style={{
          flexShrink: 0,
          marginInlineStart: room ? (room.sources ? 'calc(var(--space-1) * -1.5)' : 'calc(var(--space-2) * -1)') : undefined,
        }}
      >
        {/* Every answer's row (the design's AnswerToolbar): Sources, then what people do with an answer (Copy, a group
            chat's Reply, Fork, a group chat's Share), then the rest behind ⋯. A like or dislike you set stays on the
            row, filled, as does Stop speaking while it reads aloud. */}
        {room ? room.sources : leadingActions}
        {copyControl}
        {room?.onReply && (
          <Tooltip content={room.replyHint ?? t('chat.selectionActions.reply')} side="top">
            <IconButton size="md" className="touch-size" aria-label={t('chat.selectionActions.reply')} onClick={room.onReply}>
              <MaterialIcon name="reply" size={ICON_SIZES.SECONDARY} />
            </IconButton>
          </Tooltip>
        )}
        {forkControl}
        {room?.share}
        {likeControl}
        {dislikeControl}
        {isTtsSupported && isSpeaking && readControl}
        {moreItems.length > 0 && (
          <DropdownMenu.Root onOpenChange={(open) => { moreOpen.current = open; }}>
            <Tooltip content={t('common.moreOptions')} side="top">
              <DropdownMenu.Trigger>
                <IconButton
                  size="md"
                  ref={moreRef}
                  className="touch-size"
                  aria-label={t('common.moreOptions')}
                  data-testid="answer-more"
                >
                  <MaterialIcon name="more_horiz" size={ICON_SIZES.SECONDARY} />
                </IconButton>
              </DropdownMenu.Trigger>
            </Tooltip>
            <DropdownMenu.Content
              align="start"
              variant="soft"
              // A pick that opens a form keeps the focus for that form, not the ⋯.
              onCloseAutoFocus={(event) => {
                const pick = picked.current;
                picked.current = null;
                if (pick === 'like' || pick === 'dislike') event.preventDefault();
                const likeWaited = likeWaits.current;
                likeWaits.current = false;
                if (pick === 'like') handleLikeClick();
                else if (pick === 'dislike') handleDislikeClick();
                else if (likeWaited) saveLikeAlone();
              }}
            >
              {moreItems}
            </DropdownMenu.Content>
          </DropdownMenu.Root>
        )}
      </Flex>

      {/* ── Right: Model info labels — pushed to the far right by the outer
           justify="between" Flex on wide screens. When the row wraps on narrow
           screens it falls to a new line left-aligned (flex space-between aligns
           a lone item to the start of its row), which reads cleanly under the
           action buttons. ── */}
      <Flex align="center" style={{ flexShrink: 0 }}>
        <ChatMessageExtras messageId={messageId} />

        {/* Model name with icon */}
        {modelName && (
          <OptionalTooltip content={answerLabel?.tooltip}>
            <Flex
              align="center"
              justify="center"
              gap="1"
              // Focusable only when it opens a tooltip, so keyboard users can read it.
              tabIndex={answerLabel?.tooltip ? 0 : undefined}
              style={{
                height: 'var(--space-5)',
                padding: '0 var(--space-2)',
                borderRadius: 'var(--radius-1)',
              }}
            >
              <MaterialIcon
                name={answerLabel?.icon ?? 'memory'}
                size={ICON_SIZES.SECONDARY}
                color="var(--text-secondary)"
              />
              <Text
                size="1"
                style={{
                  color: 'var(--text-secondary)',
                  lineHeight: 'var(--line-height-1)',
                  whiteSpace: 'nowrap',
                }}
              >
                {modelName}
              </Text>
            </Flex>
          </OptionalTooltip>
        )}
      </Flex>
      </Flex>

    </>
  );
}

// ========================================
// Sub-components
// ========================================

interface CopyOptionProps {
  label: string;
  onClick: () => void;
}

function CopyOption({ label, onClick }: CopyOptionProps) {
  return (
    <Button intent="quiet" size="sm" type="button" onClick={onClick} style={{ justifyContent: 'flex-start' }}>
      {label}
    </Button>
  );
}

interface FeedbackFormProps {
  title: string;
  placeholder: string;
  categories: FeedbackCategory[];
  /** "Other" was picked: a text box takes the place of the categories. */
  writing: boolean;
  comment: string;
  submitting: boolean;
  onPick: (category: FeedbackCategory) => void;
  onComment: (comment: string) => void;
  onBack: () => void;
  onSubmit: () => void;
  onClose: () => void;
  /** More fields under the form. */
  children?: React.ReactNode;
}

/** The Like and the Dislike form: a reason to pick, or a few words of your own. */
function FeedbackForm({
  title,
  placeholder,
  categories,
  writing,
  comment,
  submitting,
  onPick,
  onComment,
  onBack,
  onSubmit,
  onClose,
  children,
}: FeedbackFormProps) {
  const { t } = useTranslation();
  return (
    <Flex key={writing ? 'writing' : 'picking'} direction="column" gap="2" className={writing ? 'question-step-enter' : undefined}>
      <Flex align="center" gap="1">
        {writing && <IconButton icon="arrow_back" onClick={onBack} aria-label={t('common.back')} />}
        <Text size="1" weight="medium" style={{ color: 'var(--text-secondary)', flex: 1 }}>
          {title}
        </Text>
        <IconButton icon="close" onClick={onClose} aria-label={t('common.close')} />
      </Flex>
      {writing ? (
        <Box position="relative">
          <TextArea
            value={comment}
            onChange={(e) => onComment(e.target.value)}
            placeholder={placeholder}
            rows={3}
            autoFocus
            size="2"
            resize="none"
            style={{ width: '100%', paddingRight: 'var(--space-6)' }}
          />
          <IconButton
            intent="primary"
            round
            icon="arrow_upward"
            loading={submitting}
            onClick={onSubmit}
            aria-label={t('chat.sendFeedback')}
            style={{ position: 'absolute', right: 'var(--space-2)', bottom: 'var(--space-2)' }}
          />
        </Box>
      ) : (
        <Flex wrap="wrap" gap="2">
          {categories.map((category) => (
            <Button key={category.value} intent="secondary" size="sm" type="button" onClick={() => onPick(category)}>
              {t(category.i18nKey)}
            </Button>
          ))}
        </Flex>
      )}
      {children}
    </Flex>
  );
}

function OptionalTooltip({ content, children }: { content?: string; children: React.ReactElement }) {
  return content ? <Tooltip content={content} side="top">{children}</Tooltip> : children;
}
