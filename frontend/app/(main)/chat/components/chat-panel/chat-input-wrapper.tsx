'use client';

import { useCallback, useEffect } from 'react';
import { useAui } from '@assistant-ui/react';
import { ChatInput } from '../chat-input';
import type { MentionNode } from '@/chat/utils/node-mentions';
import { useChatStore, ctxKeyFromAgent } from '@/chat/store';
import { useEffectiveAgentId } from '@/chat/hooks/use-effective-agent-id';
import { fetchModelsForContext } from '@/chat/utils/fetch-models-for-context';
import { ChatApi } from '@/chat/api';
import { sourceChecksDone } from '@/chat/utils/check-sources';
import { isPlainChat, openChatNow, picksAreClosed, sayNothingOpen } from '@/chat/utils/open-scope';
import { runSearch } from '@/chat/utils/run-search';
import { useComposerPrefill } from '@/chat/commands';
import type { AttachmentRef } from '@/chat/types';
import { useServicesHealthStore } from '@/lib/store/services-health-store';
import { InteractionWaitingBar } from '../interaction-waiting-bar';
import { JobAskFloat } from '../job-ask/job-ask-float';
import { sendChatMessage } from '../../send-chat-message';
import { i18n } from '@/lib/i18n';
import { toast } from '@/lib/store/toast-store';
import { chatSlots } from '@/config';
import type { ComposerSendExtra } from '../../chat-extension';
import { queueSend, shouldQueueSend } from '../../utils/queued-send';
import { requestExtrasOf } from '../../utils/request-extras-of';
import { QueueList } from './queue-list';
import { SetupRequiredCard } from '@/app/(main)/components/setup-required-card';
import { useSetupRequiredStore } from '@/lib/store/setup-required-store';
import type { HeldQuestion } from '@/lib/store/setup-required-store';
import { applyCompareToRequest, onPrimarySettled, settleBeforeSend } from '@/app/(main)/chat/compare/compare-controller';
import { useSetupCardComposer } from '@/lib/store/setup-required-store';
import { streamMessageForSlot } from '../../streaming';
import { ATTACHMENT_ONLY_STREAM_QUERY, buildStreamChatRequestForSlot } from '../../runtime';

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
    // A restored source may still be being checked: the question waits to know which of them can be opened.
    const checks = sourceChecksDone();
    if (checks) {
      const askedIn = openChatNow();
      await checks;
      store = useChatStore.getState();
      // Another chat was opened meanwhile: it is not asked there, and the composer files it as the first one's draft.
      if (openChatNow() !== askedIn) {
        toast.info(i18n.t('chat.notSentChatChanged'));
        return false;
      }
    }
    // None of the picked sources can be opened any more: said here, and the question stays in the box.
    const nothingOpen = (): boolean => {
      if (!isPlainChat(store, store.activeSlotId, effectiveAgentId) || !picksAreClosed(store)) return false;
      sayNothingOpen('picked');
      return true;
    };

    // Search mode: direct API call, no slots/runtime (disabled for agent-scoped chat)
    if (store.settings.mode === 'search' && !isAgentChat) {
      if (nothingOpen()) return false;
      if (message.trim()) void runSearch(message.trim());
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
    if (!mentions?.length && nothingOpen()) return false;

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
    // An unchosen compare is settled before the box lets go of the message: refused, the box keeps it, files and all.
    if (store.activeSlotId && active && !(active.isStreaming && !active.stopping) && !active.remoteRunInProgress) {
      const settling = settleBeforeSend(store.activeSlotId);
      // Another chat opened meanwhile is not the one it was asked in: the box keeps it for that chat.
      if (settling && (!(await settling) || useChatStore.getState().activeSlotId !== store.activeSlotId)) return false;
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
    const { slotId, question, attachments, mentionIds, turn } = held;
    const slot = useChatStore.getState().slots[slotId];
    if (!slot) return false;
    if (queueSends && shouldQueueSend(slot)) return queueSend(slotId, { query: question, attachments, ...(mentionIds ? { mentionIds } : {}), ...(turn ? { turn } : {}) });
    // Without the queue, a send over a running answer would cut it off, and one over another tab's run goes nowhere.
    if (slot.isStreaming || slot.remoteRunInProgress) return false;
    const settling = settleBeforeSend(slotId);
    if (settling) {
      // The card has let go of it by now: a retry that can't go out hands it back.
      void settling.then((settled) => {
        if (!(settled && askHeldAgain(held)) && !useSetupRequiredStore.getState().held) useSetupRequiredStore.setState({ held, fromChat: true });
      });
      return true;
    }
    // Files with no text go out as they first did: the server refuses an empty query.
    const query = question || (attachments?.length ? ATTACHMENT_ONLY_STREAM_QUERY : '');
    const request = buildStreamChatRequestForSlot(slotId, query, undefined, undefined, mentionIds ? { mentionIds } : undefined);
    if (!request) return false;
    if (attachments?.length) request.attachments = attachments;
    Object.assign(request, turn);
    const compared = applyCompareToRequest(slotId, request, question);
    const run = streamMessageForSlot(slotId, question, request);
    if (compared) void run.finally(() => onPrimarySettled(slotId));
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
