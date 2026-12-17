'use client';

import { useCallback, useEffect } from 'react';
import { useAui } from '@assistant-ui/react';
import { ChatInput } from '../chat-input';
import type { MentionNode } from '@/chat/utils/node-mentions';
import { useChatStore, ctxKeyFromAgent } from '@/chat/store';
import { useEffectiveAgentId } from '@/chat/hooks/use-effective-agent-id';
import { fetchModelsForContext } from '@/chat/utils/fetch-models-for-context';
import { ChatApi } from '@/chat/api';
import { useComposerPrefill } from '@/chat/commands';
import { type AttachmentRef, type SearchRequest } from '@/chat/types';
import { searchScopeOf } from '@/chat/utils/search-scope';
import {
  isRequestCancelledError,
  isSearchNoAccessibleDocumentsNotFound,
} from '@/lib/api';
import { useServicesHealthStore } from '@/lib/store/services-health-store';
import { InteractionWaitingBar } from '../interaction-waiting-bar';
import { JobAskFloat } from '../job-ask/job-ask-float';
import { sendChatMessage } from '../../send-chat-message';
import { i18n } from '@/lib/i18n';
import { toast } from '@/lib/store/toast-store';
import { readAccessNotices } from '@/app/components/feedback/access-notice';
import { chatSlots } from '@/config';
import type { ComposerSendExtra } from '../../chat-extension';
import { queueSend, shouldQueueSend } from '../../utils/queued-send';
import { requestExtrasOf } from '../../utils/request-extras-of';
import { QueueList } from './queue-list';
import { SEARCH_FETCH_LIMIT } from '../search-results/narrowing';
import { SetupRequiredCard } from '@/app/(main)/components/setup-required-card';
import type { HeldQuestion } from '@/lib/store/setup-required-store';
import { settleBeforeSend } from '@/app/(main)/chat/compare/compare-controller';
import { useSetupCardComposer } from '@/lib/store/setup-required-store';
import { streamMessageForSlot } from '../../streaming';
import { ATTACHMENT_ONLY_STREAM_QUERY, buildStreamChatRequestForSlot } from '../../runtime';

// Module-level abort controller for cancelling in-flight searches
let currentSearchAbort: AbortController | null = null;
/** Increments on each submit so superseded requests never clear loading for a newer search. */
let searchSubmitGeneration = 0;
let lastEffectiveAgentIdForQueryMode: string | null = null;

/**
 * Wrapper component that connects ChatInput to assistant-ui runtime.
 * Must be used inside AssistantRuntimeProvider.
 */
export function ChatInputWrapper() {
  // "Try it" from the skills editor (SLASH1): taken once, so a later visit to the chat starts empty.
  const prefill = useComposerPrefill((s) => s.prefill);
  useEffect(() => {
    if (prefill) useComposerPrefill.setState({ prefill: null });
  }, [prefill]);
  const aui = useAui();
  useSetupCardComposer();
  const effectiveAgentId = useEffectiveAgentId();
  const isAgentChat = Boolean(effectiveAgentId);
  const composerSend = chatSlots.useComposerSend({ isAgentChat, agentId: effectiveAgentId ?? null });
  const queueSends = composerSend.queueSends !== false;
  const openSlotId = useChatStore((s) => s.activeSlotId);
  const isTemporaryChat = useChatStore((s) =>
    s.activeSlotId ? Boolean(s.slots[s.activeSlotId]?.isTemporaryChat) : false,
  );

  useEffect(() => {
    if (effectiveAgentId) {
      lastEffectiveAgentIdForQueryMode = effectiveAgentId;
      const store = useChatStore.getState();
      store.setQueryMode('agent');
      if (store.settings.mode === 'search') {
        store.setMode('chat');
        store.clearSearchResults();
      }
      return;
    }

    if (lastEffectiveAgentIdForQueryMode !== null) {
      lastEffectiveAgentIdForQueryMode = null;
      useChatStore.getState().setQueryMode('agent');
    }
  }, [effectiveAgentId]);

  // Make sure models for the EFFECTIVE context (URL or slot agent) are loaded
  // and validated, regardless of which URL the page was opened on. This keeps
  // the pill + submit in sync when the active slot carries an agent that the
  // URL doesn't reflect (e.g. navigating into an existing agent conversation).
  // The fetch util dedupes so this is cheap when page.tsx already ran.
  useEffect(() => {
    const ctxKey = ctxKeyFromAgent(effectiveAgentId);
    fetchModelsForContext(ctxKey).catch((err) => {
      if (useServicesHealthStore.getState().apiServerReachable) {
        console.error('Failed to fetch models for effective context', ctxKey, err);
      }
    });
  }, [effectiveAgentId]);

  const handleSearchSubmit = async (query: string) => {
    const store = useChatStore.getState();

    // Cancel any in-flight search
    if (currentSearchAbort) {
      currentSearchAbort.abort();
    }
    const myGeneration = ++searchSubmitGeneration;
    const searchController = new AbortController();
    currentSearchAbort = searchController;

    store.setIsSearching(true);
    // The query first, so the heading shows while loading and a closed search can be told apart.
    store.setSearchResults([], null, query);

    // Inside a project, the project's sources and its id, as a chat question there sends them.
    const request: SearchRequest = {
      query,
      limit: SEARCH_FETCH_LIMIT,
      ...searchScopeOf(store, effectiveAgentId ?? null),
    };

    // Closing search (clearSearchResults) or a newer search makes this answer stale.
    const isStale = () =>
      myGeneration !== searchSubmitGeneration || useChatStore.getState().searchQuery !== query;

    try {
      const response = await ChatApi.search(request, searchController.signal);
      if (isStale()) return;
      store.setSearchResults(
        response.searchResponse.searchResults,
        response.searchId,
        query,
        response,
      );
    } catch (error: unknown) {
      if (isRequestCancelledError(error) || isStale()) return;
      if (isSearchNoAccessibleDocumentsNotFound(error)) {
        // Keep the server's reason ("No documents are available…") for the empty state.
        store.setSearchResults([], null, query, {
          message: (error as Error).message,
          // Codes say whether "nothing" is because a source is still syncing.
          searchResponse: { searchResults: [], accessNotices: (error as { details?: { accessNotices?: unknown } }).details?.accessNotices },
        });
        return;
      }
      // "We couldn't check which documents you have access to": said in the reader's language, not the server's.
      const noticed = readAccessNotices((error as { details?: { accessNotices?: unknown } }).details?.accessNotices);
      if (noticed.some((n) => n.code === 'check_unavailable')) {
        store.setSearchError(i18n.t('accessNotice.check_unavailable'));
        return;
      }
      store.setSearchError((error as Error)?.message || 'Search failed');
    } finally {
      if (currentSearchAbort === searchController) {
        currentSearchAbort = null;
      }
      if (myGeneration === searchSubmitGeneration) {
        store.setIsSearching(false);
      }
    }
  };

  /**
   * Per-file upload, fired by `ChatInput` the moment a chip is added to the
   * composer. Wraps the batch-upload endpoint with a single file in the
   * FormData so we don't need a new backend route. `signal` is forwarded so
   * `ChatInput` can abort when the user removes a chip mid-flight.
   */
  const handleUploadFile = useCallback(
    async (file: File, signal: AbortSignal): Promise<AttachmentRef> => {
      const store = useChatStore.getState();
      const slot = store.activeSlotId ? store.slots[store.activeSlotId] : null;
      const refs = await ChatApi.uploadAttachments([file], {
        agentId: effectiveAgentId,
        conversationId: slot?.convId ?? null,
        signal,
      });
      const ref = refs[0];
      if (!ref) throw new Error("The upload didn't finish. Please attach the file again.");
      return ref;
    },
    [effectiveAgentId],
  );

  const handleDeleteFile = useCallback(
    (recordId: string) => {
      // Fire and forget — must never block the UI.
      ChatApi.deleteAttachment(recordId, { agentId: effectiveAgentId }).catch(() => {
        // Swallow silently: an orphan record is acceptable; blocking the UI is not.
      });
    },
    [effectiveAgentId],
  );

  const handleSend = async (
    message: string,
    attachments?: AttachmentRef[],
    mentions?: MentionNode[],
    extra?: ComposerSendExtra,
  ) => {
    if (!message.trim() && (!attachments || attachments.length === 0)) return;

    let store = useChatStore.getState();

    // Search mode: direct API call, no slots/runtime (disabled for agent-scoped chat)
    if (store.settings.mode === 'search' && !isAgentChat) {
      if (message.trim()) handleSearchSubmit(message.trim());
      if (attachments && attachments.length > 0) {
        toast.info(
          i18n.t('chat.attachments.notUsedInSearch', {
            defaultValue: "Search doesn't use attachments, so your files weren't included.",
          }),
        );
      }
      return;
    }

    const intercepted = composerSend.intercept(message, attachments, extra, mentions);
    const handled = intercepted && (await intercepted);
    // `false` tells the composer to keep the draft.
    if (handled === 'keep') return false;
    if (handled) return;
    // The extension may have waited (a confirm dialog): decide on the chat as it is now.
    store = useChatStore.getState();

    // ── Chat mode ──
    // A question asked while the answer runs, or behind questions already
    // waiting, joins the queue above the box; a full queue keeps it in the box.
    const active = store.activeSlotId ? store.slots[store.activeSlotId] : undefined;
    if (queueSends && store.activeSlotId && shouldQueueSend(active)) {
      const mentionIds = mentions && mentions.length > 0 ? mentions.map((node) => node.id) : undefined;
      // The request fields are read now, from the box of the chat it was asked in: it goes out with them later.
      return queueSend(store.activeSlotId, {
        query: message,
        attachments,
        ...(mentionIds ? { mentionIds } : {}),
        requestExtras: requestExtrasOf(),
      })
        ? undefined
        : false;
    }
    // Nothing sent (a run still going, or one from before a refresh still writing): `false` keeps the
    // refused text in the composer.
    const sent = sendChatMessage(aui, message, attachments, mentions, {
      beforeAppend: () => composerSend.beforeAppend(extra),
      custom: () => composerSend.messageCustom(extra),
      afterAppend: () => composerSend.afterAppend(),
    });
    return sent ? undefined : false;
  };

  // A held question goes out the way a typed one does: behind what already waits, after a compare choice.
  const askHeldAgain = (held: HeldQuestion): boolean => {
    const { slotId, question, attachments, mentionIds } = held;
    const slot = useChatStore.getState().slots[slotId];
    if (!slot) return false;
    if (queueSends && shouldQueueSend(slot)) return queueSend(slotId, { query: question, attachments, ...(mentionIds ? { mentionIds } : {}) });
    // Without the queue, a send over a running answer would cut it off: the card keeps the question.
    if (slot.isStreaming) return false;
    const settling = settleBeforeSend(slotId);
    if (settling) {
      void settling.then(() => askHeldAgain(held));
      return true;
    }
    // Files with no text go out as they first did: the server refuses an empty query.
    const query = question || (attachments?.length ? ATTACHMENT_ONLY_STREAM_QUERY : '');
    const request = buildStreamChatRequestForSlot(slotId, query, undefined, undefined, mentionIds ? { mentionIds } : undefined);
    if (!request) return false;
    if (attachments?.length) request.attachments = attachments;
    void streamMessageForSlot(slotId, question, request);
    return true;
  };

  return (
    <>
      <JobAskFloat />
      <InteractionWaitingBar />
      {composerSend.accessories}
      <QueueList slotId={openSlotId} />
      {/* Only in the chat that asked: from another one, the question would go out unseen. */}
      <SetupRequiredCard onAskAgain={askHeldAgain} shownSlotId={openSlotId} />
      <ChatInput
        onSend={handleSend}
        placeholder={composerSend.placeholder ?? (isTemporaryChat ? i18n.t('chat.temporaryChatPlaceholder') : undefined)}
        sendDuringRun={composerSend.sendDuringRun}
        queueDuringRun={queueSends}
        onUploadFile={handleUploadFile}
        onDeleteFile={handleDeleteFile}
        isAgentChat={isAgentChat}
        agentId={effectiveAgentId}
        prefill={prefill}
        persistDraft
        useWorkspacePlaceholder
      />
    </>
  );
}
