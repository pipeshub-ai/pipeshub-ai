'use client';

import { useId, useState } from 'react';
import { Flex, Select, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { ProjectApi } from '@/chat/project-api';
import { useChatProjectAccess } from '@/chat/hooks/use-chat-project-access';
import type { ProjectChatVisibility } from '@/chat/project-types';
import { useChatStore } from '@/chat/store';
import { toast } from '@/lib/store/toast-store';
import { toastApiFailure } from '@/lib/api/error-toast';

/**
 * Owner-only setting at the top of a project chat's Share panel: whether the people of the project can read the chat.
 */
export function ChatProjectSharing({ conversationId }: { conversationId: string }) {
  const { t } = useTranslation();
  const labelId = useId();
  const { access, projectId } = useChatProjectAccess(conversationId, true);
  /** What was picked here, over what was read; undefined until a pick, and again after a refused one. */
  const [picked, setPicked] = useState<ProjectChatVisibility | undefined>(undefined);
  const [saving, setSaving] = useState(false);
  const projectName = useChatStore((s) => s.projects.find((p) => p._id === projectId)?.name);

  if (access === 'loading') return null;
  if (access === 'unknown') {
    return (
      <Text as="p" role="status" size="1" style={{ color: 'var(--text-secondary)' }}>
        {t('chat.projects.chatAccess.loadFailed')}
      </Text>
    );
  }
  // Taken out of its project since the page loaded it.
  if (!projectId) return null;

  const value = picked ?? access;
  const save = async (next: ProjectChatVisibility) => {
    const before = picked;
    setPicked(next);
    setSaving(true);
    try {
      await ProjectApi.setConversationProjectVisibility(conversationId, next, { quiet: true });
      // The project's chat list files the chat by what its open copy says.
      const { slots, updateSlot } = useChatStore.getState();
      for (const [slotId, slot] of Object.entries(slots)) {
        if (slot.convId === conversationId) updateSlot(slotId, { projectVisibility: next });
      }
      toast.success(t('chat.projects.sharingSettings.saved'));
    } catch (error) {
      setPicked(before);
      toastApiFailure(error, t('chat.projects.chatAccess.saveFailed'));
    } finally {
      setSaving(false);
    }
  };

  return (
    <Flex
      direction="column"
      gap="1"
      p="3"
      style={{
        border: '1px solid var(--olive-3)',
        borderRadius: 'var(--radius-2)',
        background: 'var(--olive-2)',
      }}
    >
      <Text as="label" id={labelId} size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
        {projectName
          ? t('chat.projects.chatAccess.label', { project: projectName })
          : t('chat.projects.chatAccess.labelUnnamed')}
      </Text>
      <Select.Root
        value={value}
        disabled={saving}
        onValueChange={(next) => {
          if (next !== value) void save(next as ProjectChatVisibility);
        }}
      >
        <Select.Trigger aria-labelledby={labelId} style={{ minHeight: 36 }} />
        <Select.Content position="popper" style={{ zIndex: 10000 }}>
          <Select.Item value="private">{t('chat.projects.chatAccess.private')}</Select.Item>
          <Select.Item value="project">{t('chat.projects.chatAccess.project')}</Select.Item>
        </Select.Content>
      </Select.Root>
      <Text size="1" style={{ color: 'var(--text-secondary)' }}>
        {value === 'project' ? t('chat.projects.chatAccess.projectHint') : t('chat.projects.chatAccess.privateHint')}
      </Text>
    </Flex>
  );
}
