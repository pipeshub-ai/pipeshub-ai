'use client';

import React, { useMemo, useState } from 'react';
import { Flex, Box, Text, DropdownMenu } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { useCanHover } from '@/lib/hooks/use-can-hover';
import { Button } from '@/app/components/ui/button';
import { EmptyState } from '@/app/components/ui/empty-state';
import { IconButton } from '@/app/components/ui/icon-button';
import { IconMenuItem } from '@/app/components/ui/icon-menu-item';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { ListSkeleton } from '@/app/components/ui/list-skeleton';
import { Fold } from '@/app/components/ui/fold';
import { SIDEBAR_FOCUS_CLASS, SIDEBAR_ROW_TINT_CLASS } from '@/app/components/sidebar/sidebar-focus-style';
import { SidebarExpandButton } from '@/app/components/sidebar/sidebar-expand-button';
import { SidebarItem } from '@/chat/sidebar/sidebar-item';
import {
  CHAT_ITEM_HEIGHT,
  SIDEBAR_WIDTH,
  HEADER_HEIGHT,
  CONTENT_PADDING,
  ICON_SIZE_DEFAULT,
  KBD_BADGE_PADDING,
} from '@/app/components/sidebar';
import { getModifierSymbol } from '@/lib/utils/platform';
import { useToastStore } from '@/lib/store/toast-store';
import { toastApiFailure } from '@/lib/api/error-toast';
import { Spinner } from '@/app/components/ui/spinner';
import type { Conversation, AgentArchivedGroup } from '../types';
import { ArchivedChatsApi } from '../api';
import { DeleteConfirmDialog } from './delete-confirm-dialog';
import { chatExtension } from '@/config';
import { LoadFailed } from '@/app/(main)/workspace/components/load-failed';

interface ArchivedChatsSidebarProps {
  conversations: Conversation[];
  agentGroups: AgentArchivedGroup[];
  isLoading: boolean;
  isLoadingAgentGroups: boolean;
  /** Set when one of the two lists could not be read. */
  onRetry?: () => void;
  selectedConversationId: string | null;
  selectedAgentKey: string | null;
  onSelect: (conversation: Conversation, agentKey?: string | null) => void;
  onSearchClick: () => void;
  onLoadMoreForAgent: (agentKey: string, page: number) => void;
  // Normal chats pagination
  assistantChatsTotalCount: number;
  assistantChatsHasMore: boolean;
  isLoadingMoreAssistantChats: boolean;
  onLoadMoreAssistantChats: () => void;
  // Agent groups pagination
  agentGroupsTotalCount: number;
  agentGroupsHasMore: boolean;
  isLoadingMoreAgentGroups: boolean;
  onLoadMoreAgentGroups: () => void;
  // Post-action callbacks (called after successful API response)
  onRestored: (conversationId: string, agentKey: string | null) => void;
  /** Fill the container instead of the fixed sidebar width (phone list view). */
  fullWidth?: boolean;
  onDeleted: (conversationId: string, agentKey: string | null) => void;
}

// ── Inline item menu ─────────────────────────────────────────────────────────

interface ArchivedChatItemMenuProps {
  isParentHovered: boolean;
  isRestoring: boolean;
  /** Only the chat's owner can delete it; `false` hides the entry. */
  isOwner?: boolean;
  onOpenChange?: (open: boolean) => void;
  onRestore: () => void;
  onDelete: () => void;
}

function ArchivedChatItemMenu({
  isParentHovered,
  isRestoring,
  isOwner,
  onOpenChange,
  onRestore,
  onDelete,
}: ArchivedChatItemMenuProps) {
  const { t } = useTranslation();
  const [isOpen, setIsOpen] = useState(false);
  const canHover = useCanHover();
  const visible = isParentHovered || isOpen || !canHover;

  const handleOpenChange = (open: boolean) => {
    setIsOpen(open);
    onOpenChange?.(open);
  };

  if (!visible) return null;

  return (
    <DropdownMenu.Root open={isOpen} onOpenChange={handleOpenChange} modal={false}>
      <DropdownMenu.Trigger>
        <IconButton
          type="button"
          icon="more_horiz"
          aria-label={t('common.moreOptions')}
          onClick={(e) => e.stopPropagation()}
        />
      </DropdownMenu.Trigger>
      <DropdownMenu.Content side="bottom" align="end" sideOffset={4}>
        <DropdownMenu.Item
          disabled={isRestoring}
          onSelect={(event) => {
            event.preventDefault();
            onRestore();
          }}
        >
          {isRestoring ? <Spinner size={16} /> : <MaterialIcon name="restore" size={16} color="var(--text-secondary)" />}
          {isRestoring ? t('action.loading') : t('workspace.archivedChats.restore')}
        </DropdownMenu.Item>
        {isOwner !== false && (
          <IconMenuItem
            icon="delete"
            color="red"
            onClick={(e) => {
              e.stopPropagation();
              onDelete();
            }}
          >
            {t('workspace.archivedChats.permanentlyDelete')}
          </IconMenuItem>
        )}
      </DropdownMenu.Content>
    </DropdownMenu.Root>
  );
}

// ─────────────────────────────────────────────────────────────────────────────

const KbdBadge = ({ children }: { children: React.ReactNode }) => (
  <span
    style={{
      background: 'var(--surface-raised)',
      border: '1px solid var(--border-subtle)',
      padding: KBD_BADGE_PADDING,
      borderRadius: 'var(--radius-2)',
      fontSize: 'var(--font-size-1)',
      lineHeight: '16px',
      letterSpacing: '0.04px',
      color: 'var(--text-primary)',
      fontWeight: 400,
    }}
  >
    {children}
  </span>
);

const SectionHeader = ({ label, count }: { label: string; count?: number }) => (
  <Box style={{ padding: '4px 8px 2px', display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
    <Text
      size="1"
      weight="medium"
      style={{
        color: 'var(--text-secondary)',
      }}
    >
      {label}
    </Text>
    {count != null && count > 0 && (
      <Text size="1" style={{ color: 'var(--text-secondary)' }}>
        {count}
      </Text>
    )}
  </Box>
);

function LoadMoreButton({
  onClick,
  isLoading,
  label,
}: {
  onClick: () => void;
  isLoading: boolean;
  label: string;
}) {
  return (
    <Button intent="link" size="sm" type="button" icon="expand_more" loading={isLoading} onClick={onClick} m="2">
      {label}
    </Button>
  );
}

interface AgentGroupSectionProps {
  group: AgentArchivedGroup;
  selectedConversationId: string | null;
  selectedAgentKey: string | null;
  onSelect: (conversation: Conversation, agentKey: string) => void;
  onLoadMore: (agentKey: string, page: number) => void;
  hoveredId: string | null;
  openMenuId: string | null;
  restoringId: string | null;
  onHoverChange: (id: string | null) => void;
  onMenuOpenChange: (id: string | null) => void;
  onRestore: (convId: string, agentKey: string) => void;
  onDeleteRequest: (convId: string, agentKey: string) => void;
}

function AgentGroupSection({
  group,
  selectedConversationId,
  selectedAgentKey,
  onSelect,
  onLoadMore,
  hoveredId,
  openMenuId,
  restoringId,
  onHoverChange,
  onMenuOpenChange,
  onRestore,
  onDeleteRequest,
}: AgentGroupSectionProps) {
  const { t } = useTranslation();
  const [isExpanded, setIsExpanded] = useState(true);

  const displayName = group.agentName ?? group.agentKey;

  return (
    <Box>
      {/* Agent name header — click to collapse/expand */}
      <button
        type="button"
        aria-expanded={isExpanded}
        className={`${SIDEBAR_FOCUS_CLASS} ${SIDEBAR_ROW_TINT_CLASS}`}
        onClick={() => setIsExpanded((p) => !p)}
        style={{
          appearance: 'none',
          border: 'none',
          cursor: 'pointer',
          width: '100%',
          display: 'flex',
          alignItems: 'center',
          gap: 4,
          padding: '4px 8px',
          borderRadius: 'var(--radius-1)',
        }}
      >
        <MaterialIcon
          name={isExpanded ? 'expand_more' : 'chevron_right'}
          size={16}
          color="var(--text-secondary)"
        />
        <Text
          size="1"
          weight="medium"
          style={{
            color: 'var(--text-secondary)',
            overflow: 'hidden',
            textOverflow: 'ellipsis',
            whiteSpace: 'nowrap',
            flex: 1,
            textAlign: 'left',
          }}
        >
          {displayName}
        </Text>
        <Text size="1" style={{ color: 'var(--text-secondary)', flexShrink: 0 }}>
          {group.pagination.totalCount}
        </Text>
      </button>

      <Fold open={isExpanded}>
        <Flex direction="column" gap="0" style={{ paddingLeft: 8 }}>
          {group.conversations.map((conv) => {
            const isActive =
              selectedConversationId === conv.id &&
              selectedAgentKey === group.agentKey;
            return (
              <SidebarItem
                key={conv.id}
                isActive={isActive}
                onClick={() => onSelect(conv, group.agentKey)}
                forceHighlight={openMenuId === conv.id}
                onHoverChange={(isHovered) => onHoverChange(isHovered ? conv.id : null)}
                label={
                  <Text
                    size="2"
                    style={{
                      overflow: 'hidden',
                      textOverflow: 'ellipsis',
                      whiteSpace: 'nowrap',
                      display: 'block',
                      lineHeight: `${CHAT_ITEM_HEIGHT}px`,
                      color: isActive ? 'var(--text-primary)' : 'var(--text-secondary)',
                      fontWeight: isActive ? 500 : 400,
                    }}
                  >
                    {chatExtension.formatConversationTitle(conv.title)}
                  </Text>
                }
                rightSlot={
                  <ArchivedChatItemMenu
                    isParentHovered={hoveredId === conv.id || openMenuId === conv.id}
                    isRestoring={restoringId === conv.id}
                    isOwner={conv.isOwner}
                    onOpenChange={(open) => onMenuOpenChange(open ? conv.id : null)}
                    onRestore={() => onRestore(conv.id, group.agentKey)}
                    onDelete={() => onDeleteRequest(conv.id, group.agentKey)}
                  />
                }
              />
            );
          })}

          {group.pagination.hasNextPage && (
            <LoadMoreButton
              isLoading={group.isLoadingMore}
              label={t('workspace.archivedChats.showMore')}
              onClick={() => {
                onLoadMore(group.agentKey, group.pagination.page + 1);
              }}
            />
          )}
        </Flex>
      </Fold>
    </Box>
  );
}

export function ArchivedChatsSidebar({
  conversations,
  agentGroups,
  isLoading,
  isLoadingAgentGroups,
  onRetry,
  selectedConversationId,
  selectedAgentKey,
  onSelect,
  onSearchClick,
  onLoadMoreForAgent,
  assistantChatsTotalCount,
  assistantChatsHasMore,
  isLoadingMoreAssistantChats,
  onLoadMoreAssistantChats,
  agentGroupsTotalCount,
  agentGroupsHasMore,
  isLoadingMoreAgentGroups,
  onLoadMoreAgentGroups,
  onRestored,
  onDeleted,
  fullWidth,
}: ArchivedChatsSidebarProps) {
  const { t } = useTranslation();
  const modKey = useMemo(() => getModifierSymbol(), []);
  const canHover = useCanHover();
  const addToast = useToastStore((s) => s.addToast);

  const hasNormal = conversations.length > 0;
  const hasAgents = agentGroups.length > 0;

  // Per-item hover / menu-open tracking
  const [hoveredId, setHoveredId] = useState<string | null>(null);
  const [openMenuId, setOpenMenuId] = useState<string | null>(null);

  // Restore / delete state
  const [restoringId, setRestoringId] = useState<string | null>(null);
  const [pendingDelete, setPendingDelete] = useState<{
    conversationId: string;
    agentKey: string | null;
  } | null>(null);
  const [isDeletingId, setIsDeletingId] = useState<string | null>(null);

  const handleRestore = async (convId: string, convAgentKey: string | null) => {
    if (restoringId) return;
    setRestoringId(convId);
    try {
      if (convAgentKey) {
        await ArchivedChatsApi.restoreAgentConversation(convAgentKey, convId);
      } else {
        await ArchivedChatsApi.restoreConversation(convId);
      }
      addToast({
        variant: 'success',
        title: t('workspace.archivedChats.restoreSuccess'),
        icon: 'restore',
      });
      onRestored(convId, convAgentKey);
    } catch (err: unknown) {
      toastApiFailure(err, t('workspace.archivedChats.restoreError'));
    } finally {
      setRestoringId(null);
    }
  };

  const handleDeleteConfirm = async () => {
    if (!pendingDelete || isDeletingId) return;
    const { conversationId, agentKey } = pendingDelete;
    setIsDeletingId(conversationId);
    try {
      if (agentKey) {
        await ArchivedChatsApi.deleteAgentConversation(agentKey, conversationId);
      } else {
        await ArchivedChatsApi.deleteConversation(conversationId);
      }
      setPendingDelete(null);
      addToast({
        variant: 'success',
        title: t('workspace.archivedChats.deleteSuccess'),
        description: t('workspace.archivedChats.deleteSuccessDescription'),
        icon: 'check',
      });
      onDeleted(conversationId, agentKey);
    } catch (err: unknown) {
      toastApiFailure(err, t('workspace.archivedChats.deleteError'));
    } finally {
      setIsDeletingId(null);
    }
  };

  return (
    <Flex
      direction="column"
      style={{
        width: fullWidth ? '100%' : `${SIDEBAR_WIDTH}px`,
        flexShrink: 0,
        height: '100%',
        borderRight: '1px solid var(--border-subtle)',
        backgroundColor: 'var(--surface-raised)',
        overflow: 'hidden',
      }}
    >
      {/* Header */}
      <Box
        style={{
          height: `${HEADER_HEIGHT}px`,
          flexShrink: 0,
          display: 'flex',
          alignItems: 'center',
          gap: 'var(--space-2)',
          padding: '0 var(--space-4)',
          backgroundColor: 'var(--surface-raised)',
        }}
      >
        <SidebarExpandButton placement="inline" />
        <Text size="2" weight="medium" style={{ color: 'var(--text-secondary)' }}>
          {t('workspace.archivedChats.title')}
        </Text>
      </Box>

      {/* Search Chats button */}
      <Box style={{ padding: '0 var(--space-2) var(--space-2)', flexShrink: 0 }}>
        <SidebarItem
          icon={<MaterialIcon name="search" size={ICON_SIZE_DEFAULT} />}
          label={t('nav.searchChats')}
          onClick={onSearchClick}
          rightSlot={canHover ? <KbdBadge>{modKey}+K</KbdBadge> : undefined}
        />
      </Box>

      {/* List */}
      <Box
        className="no-scrollbar"
        style={{ flex: 1, overflowY: 'auto', padding: CONTENT_PADDING }}
      >
        {/* ── Normal chats ───────────────────────────────────────── */}
        {(isLoading || hasNormal) && (
          <Box style={{ marginBottom: 12 }}>
            <SectionHeader
              label={t('workspace.archivedChats.assistantChat')}
              count={assistantChatsTotalCount}
            />
            {isLoading ? (
              <ListSkeleton variant="sidebar-row" count={5} statusLabel={t('action.loading')} />
            ) : (
              <div className="enter-fade">
                {conversations.map((conversation) => {
                  const isActive =
                    selectedConversationId === conversation.id && !selectedAgentKey;
                  return (
                    <SidebarItem
                      key={conversation.id}
                      isActive={isActive}
                      onClick={() => onSelect(conversation, null)}
                      forceHighlight={openMenuId === conversation.id}
                      onHoverChange={(isHovered) =>
                        setHoveredId(isHovered ? conversation.id : null)
                      }
                      label={
                        <Text
                          size="2"
                          style={{
                            overflow: 'hidden',
                            textOverflow: 'ellipsis',
                            whiteSpace: 'nowrap',
                            display: 'block',
                            lineHeight: `${CHAT_ITEM_HEIGHT}px`,
                            color: isActive ? 'var(--text-primary)' : 'var(--text-secondary)',
                            fontWeight: isActive ? 500 : 400,
                          }}
                        >
                          {chatExtension.formatConversationTitle(conversation.title)}
                        </Text>
                      }
                      rightSlot={
                        <ArchivedChatItemMenu
                          isParentHovered={
                            hoveredId === conversation.id ||
                            openMenuId === conversation.id
                          }
                          isRestoring={restoringId === conversation.id}
                          isOwner={conversation.isOwner}
                          onOpenChange={(open) =>
                            setOpenMenuId(open ? conversation.id : null)
                          }
                          onRestore={() => void handleRestore(conversation.id, null)}
                          onDelete={() =>
                            setPendingDelete({
                              conversationId: conversation.id,
                              agentKey: null,
                            })
                          }
                        />
                      }
                    />
                  );
                })}
                {assistantChatsHasMore && (
                  <LoadMoreButton
                    isLoading={isLoadingMoreAssistantChats}
                    label={t('workspace.archivedChats.showMore')}
                    onClick={onLoadMoreAssistantChats}
                  />
                )}
              </div>
            )}
          </Box>
        )}

        {/* ── Agent chats ────────────────────────────────────────── */}
        {(isLoadingAgentGroups || hasAgents) && (
          <Box>
            <SectionHeader
              label={t('workspace.archivedChats.agents')}
              count={agentGroupsTotalCount}
            />
            {isLoadingAgentGroups ? (
              <ListSkeleton variant="sidebar-row" count={3} statusLabel={t('action.loading')} />
            ) : (
              <Flex direction="column" gap="1" mt="1" className="enter-fade">
                {agentGroups.map((group) => (
                  <AgentGroupSection
                    key={group.agentKey}
                    group={group}
                    selectedConversationId={selectedConversationId}
                    selectedAgentKey={selectedAgentKey}
                    onSelect={onSelect}
                    onLoadMore={onLoadMoreForAgent}
                    hoveredId={hoveredId}
                    openMenuId={openMenuId}
                    restoringId={restoringId}
                    onHoverChange={setHoveredId}
                    onMenuOpenChange={(id) => setOpenMenuId(id)}
                    onRestore={(convId, agentKey) => void handleRestore(convId, agentKey)}
                    onDeleteRequest={(convId, agentKey) =>
                      setPendingDelete({ conversationId: convId, agentKey })
                    }
                  />
                ))}
                {agentGroupsHasMore && (
                  <LoadMoreButton
                    isLoading={isLoadingMoreAgentGroups}
                    label={t('workspace.archivedChats.moreAgents')}
                    onClick={onLoadMoreAgentGroups}
                  />
                )}
              </Flex>
            )}
          </Box>
        )}

        {/* ── Empty state ────────────────────────────────────────── */}
        {!isLoading && !isLoadingAgentGroups && onRetry && <LoadFailed onRetry={onRetry} />}
        {!isLoading && !isLoadingAgentGroups && !onRetry && !hasNormal && !hasAgents && (
          <EmptyState
            icon={<MaterialIcon name="archive" size={32} color="var(--text-tertiary)" />}
            title={t('workspace.archivedChats.emptyList')}
          />
        )}
      </Box>

      {/* Permanent delete confirmation */}
      <DeleteConfirmDialog
        open={pendingDelete !== null}
        isLoading={isDeletingId !== null}
        onOpenChange={(open) => {
          if (!open) setPendingDelete(null);
        }}
        onConfirm={() => void handleDeleteConfirm()}
      />
    </Flex>
  );
}
