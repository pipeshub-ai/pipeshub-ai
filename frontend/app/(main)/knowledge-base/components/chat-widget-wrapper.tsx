'use client';

import { useMemo, useCallback, useEffect } from 'react';
import { useTranslation } from 'react-i18next';
import { useRouter, usePathname } from 'next/navigation';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { ChatInput } from '@/chat/components/chat-input';
import { useKnowledgeBaseStore } from '../store';
import { usePendingChatStore } from '@/lib/store/pending-chat-store';
import type { PendingChatContext } from '@/lib/store/pending-chat-store';
import { ChatApi } from '@/chat/api';
import { ASSISTANT_CTX } from '@/chat/store';
import { fetchModelsForContext } from '@/chat/utils/fetch-models-for-context';
import { useNewChatComposerScope } from '@/chat/hooks/use-new-chat-composer-scope';
import type { AttachmentRef } from '@/chat/types';
import type { ComposerSendExtra } from '@/chat/chat-extension';
import { locateMentionNames, type MentionNode } from '@/chat/utils/node-mentions';
import { MAX_SELECTED_NODES } from '@/chat/utils/tree-selection';
import { toast } from '@/lib/store/toast-store';
import { toastApiFailure } from '@/lib/api/error-toast';
import { filterBarChatScope } from '../utils/filter-bar-chat-scope';
import { allCollectionsChatScope } from '../utils/root-app-list';

// A long collection or record name in the placeholder would push the input past its dock.
const MAX_PLACEHOLDER_TITLE_CHARS = 32;
const MAX_PLACEHOLDER_TITLE_CHARS_MOBILE = 12;
// Array.from counts code points, so slicing never splits a surrogate pair.
export const ellipsize = (title: string, max: number) => {
  const chars = Array.from(title);
  return chars.length > max ? `${chars.slice(0, max - 1).join('').trimEnd()}…` : title;
};

interface ChatWidgetWrapperProps {
  /** Currently displayed title (collection name, folder name, etc.) */
  currentTitle: string;
  /** The KB id of the current collection being viewed */
  selectedKbId: string | null;
  /** Whether we're in all-records mode */
  isAllRecordsMode: boolean;
  /**
   * The folder (or collection, or connector) currently open. A question
   * with no `@` mention is filtered to this node. `@` searches under it.
   */
  scopeNode?: MentionNode | null;
}

/**
 * Thin wrapper that connects `ChatInput` (widget variant) to the
 * knowledge-base page context. On send it stores a `PendingChatContext`
 * and navigates to `/chat` where the message is auto-sent.
 */
export function ChatWidgetWrapper({
  currentTitle,
  selectedKbId,
  isAllRecordsMode,
  scopeNode,
}: ChatWidgetWrapperProps) {
  const router = useRouter();
  const pathname = usePathname();
  const { t } = useTranslation();
  const maxTitleChars = useIsMobile() ? MAX_PLACEHOLDER_TITLE_CHARS_MOBILE : MAX_PLACEHOLDER_TITLE_CHARS;
  useNewChatComposerScope(null);

  // The chat page loads the configured models when it opens; so does this composer, or its model chip would read
  // "AI models" until its panel was opened. Cached and shared with the chat page. A failure shows in the panel.
  useEffect(() => {
    fetchModelsForContext(ASSISTANT_CTX).catch(() => {});
  }, []);

  // Read selected items from KB store
  const selectedItems = useKnowledgeBaseStore((s) => s.selectedItems);
  const selectedRecords = useKnowledgeBaseStore((s) => s.selectedRecords);

  const selectedSet = isAllRecordsMode ? selectedRecords : selectedItems;
  const barFilter = useKnowledgeBaseStore((s) => (isAllRecordsMode ? s.allRecordsFilter : s.filter));
  const barSources = useKnowledgeBaseStore(
    (s) => (isAllRecordsMode ? s.allRecordsTableData : s.tableData)?.filters?.available?.connectors
  );

  // Dynamic placeholder — comes from the parent page
  const widgetPlaceholder = useMemo(() => {
    const title = currentTitle || (isAllRecordsMode ? t('nav.allRecords') : t('nav.collections'));
    // A cut title brings its own "…", and some languages end the sentence with one.
    return t('chat.askInContext', { title: ellipsize(title, maxTitleChars) }).replace('……', '…');
  }, [currentTitle, isAllRecordsMode, maxTitleChars, t]);

  const expandedPlaceholder = useMemo(() => {
    const title = currentTitle || (isAllRecordsMode ? t('nav.allRecords') : t('nav.collections'));
    return t('chat.askAnythingInContext', { title: ellipsize(title, maxTitleChars) });
  }, [currentTitle, isAllRecordsMode, maxTitleChars, t]);

  /**
   * Per-file upload, fired the moment the user adds an attachment to the
   * widget composer (not at send time). The widget posts to the same
   * unscoped endpoint as the main chat composer; conversationId is null
   * because the widget always starts a fresh chat on /chat.
   */
  const handleUploadFile = useCallback(
    async (file: File, signal: AbortSignal): Promise<AttachmentRef> => {
      const refs = await ChatApi.uploadAttachments([file], {
        conversationId: null,
        signal,
      });
      const ref = refs[0];
      if (!ref) throw new Error('Upload returned no attachment ref');
      return ref;
    },
    [],
  );

  const handleDeleteFile = useCallback((recordId: string) => {
    // Fire and forget — orphan is preferable to blocking the widget UI.
    ChatApi.deleteAttachment(recordId, {}).catch(() => {});
  }, []);

  const handleSend = useCallback(
    async (message: string, attachments?: AttachmentRef[], mentions?: MentionNode[], extra?: ComposerSendExtra) => {
      if (!message.trim() && (!attachments || attachments.length === 0)) return false;

      // @ mentions, then the open node, then the open collection, then the filter bar,
      // then (at the Collections root) every collection.
      const mentioned = mentions ?? [];
      let selectedNodes: MentionNode[] | undefined =
        mentioned.length > 0 ? mentioned : scopeNode ? [scopeNode] : undefined;

      const collections: Array<{ id: string; name: string }> = [];
      if (!selectedNodes && selectedKbId && currentTitle) {
        collections.push({ id: selectedKbId, name: currentTitle });
      }
      if (!selectedNodes && collections.length === 0) {
        const fromBar = filterBarChatScope(barFilter, barSources ?? []);
        if (fromBar.length > MAX_SELECTED_NODES) {
          toast.error(t('kb.chatSelectionLimit', { max: MAX_SELECTED_NODES }));
          return false;
        }
        if (fromBar.length > 0) selectedNodes = fromBar;
      }
      // The API takes at most MAX_SELECTED_NODES (200) selected nodes, so a user with
      // more collections than that cannot ask the Collections root about all of them.
      if (!selectedNodes && collections.length === 0 && !isAllRecordsMode) {
        let all: MentionNode[] | null;
        try {
          all = await allCollectionsChatScope(MAX_SELECTED_NODES);
        } catch (error) {
          toastApiFailure(error, t('kb.chatCollectionsLoadFailed'));
          return false;
        }
        if (all === null) {
          toast.error(t('kb.chatTooManyCollections', { max: MAX_SELECTED_NODES }));
          return false;
        }
        // With no collection there is nothing to scope to, and an unscoped question would search everything.
        if (all.length === 0) {
          toast.error(t('kb.chatNoCollections'));
          return false;
        }
        selectedNodes = all;
      }

      const selectedRecordIds =
        selectedSet.size > 0 ? Array.from(selectedSet) : undefined;

      // Of the nodes sent, those the text names are its chips; the rest were ticked in the menu.
      const named = locateMentionNames(message, mentioned).map((span) => span.node);
      const context: PendingChatContext = {
        message,
        attachments,
        extra,
        ...(named.length > 0 ? { mentions: named } : {}),
        pageContext: {
          collections: collections.length > 0 ? collections : undefined,
          selectedNodes,
          selectedRecordIds,
          sourceLabel: currentTitle || undefined,
        },
        referrerPage: pathname,
      };

      usePendingChatStore.getState().setPending(context);
      router.push('/chat');
      return true;
    },
    [selectedKbId, currentTitle, selectedSet, scopeNode, barFilter, barSources, isAllRecordsMode, pathname, router, t],
  );

  return (
    <ChatInput
      variant="widget"
      expandable
      startsNewChat
      placeholder={expandedPlaceholder}
      widgetPlaceholder={widgetPlaceholder}
      onSend={handleSend}
      onUploadFile={handleUploadFile}
      onDeleteFile={handleDeleteFile}
      mentionParent={
        scopeNode ? { nodeType: scopeNode.nodeType, id: scopeNode.id } : null
      }
    />
  );
}
