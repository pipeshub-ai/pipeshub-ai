'use client';

import { useEffect, useState } from 'react';
import { Dialog, Flex, RadioGroup, Text, VisuallyHidden } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { LoadingButton } from '@/app/components/ui/loading-button';
import { ProjectApi } from '@/chat/project-api';
import { getUserFacingErrorMessage } from '@/lib/api/api-error';
import { useChatProjectAccess, type ChatProjectAccess } from '@/chat/hooks/use-chat-project-access';
import type { ProjectSummary } from '@/chat/project-types';
import { useChatStore } from '@/chat/store';
import { useFocusReturn } from '@/lib/hooks/use-focus-return';
import { ListSkeleton } from '@/app/components/ui/list-skeleton';

export interface MoveToProjectDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  conversationId: string;
  /** Current project this conversation is linked to, if any. */
  currentProjectId?: string | null;
  onConfirm: (projectId: string | null) => Promise<void>;
}

/** Who can read the chat once it is in `project`: a move keeps the chat's setting, so the new project's people get it. */
function readersKey(access: ChatProjectAccess['access'], project: ProjectSummary): string {
  switch (access) {
    case 'loading':
      return 'chat.projects.moveDialog.checkingReaders';
    case 'unknown':
      return 'chat.projects.moveDialog.readersUnknown';
    case 'private':
      return 'chat.projects.moveDialog.staysPrivate';
    case 'project':
      return project.visibility === 'org'
        ? 'chat.projects.moveDialog.opensToOrganization'
        : 'chat.projects.moveDialog.opensToProject';
  }
}

/**
 * Lets the user move a conversation into a project (or back out to "No
 * project"). Reuses `useChatStore.projects` — the same list the sidebar's
 * `ProjectsSection` shows — fetching it lazily the first time this opens.
 */
export function MoveToProjectDialog({
  open,
  onOpenChange,
  conversationId,
  currentProjectId,
  onConfirm,
}: MoveToProjectDialogProps) {
  const { t } = useTranslation();
  const projects = useChatStore((s) => s.projects);
  const setProjects = useChatStore((s) => s.setProjects);
  const [isLoading, setIsLoading] = useState(false);
  const [isMoving, setIsMoving] = useState(false);
  const [selected, setSelected] = useState<string | null>(currentProjectId ?? null);
  // Opened from a row's menu, whose item is gone by the time this closes: focus goes back to the menu's trigger.
  const focusReturn = useFocusReturn();
  const { access } = useChatProjectAccess(conversationId, open);
  const target = selected && selected !== currentProjectId ? projects.find((p) => p._id === selected) : undefined;

  useEffect(() => {
    if (!open) return;
    setSelected(currentProjectId ?? null);
    if (projects.length > 0) return;
    setIsLoading(true);
    ProjectApi.list({ scope: 'all', limit: 100, includeArchived: false })
      .then((res) => setProjects(res.projects))
      .catch(() => setProjects([]))
      .finally(() => setIsLoading(false));
  }, [open, currentProjectId]);

  const [error, setError] = useState<string | null>(null);

  const handleConfirm = async () => {
    if (isMoving) return;
    setIsMoving(true);
    setError(null);
    try {
      await onConfirm(selected);
      onOpenChange(false);
    } catch (e: unknown) {
      setError(getUserFacingErrorMessage(e, t('chat.projects.moveDialog.moveFailed', 'Failed to move conversation')));
    } finally {
      setIsMoving(false);
    }
  };

  return (
    <Dialog.Root open={open} onOpenChange={(v) => !isMoving && onOpenChange(v)}>
      <Dialog.Content {...focusReturn} style={{ maxWidth: 'min(26rem, calc(100vw - 2 * var(--space-4)))', width: '100%', padding: 'var(--space-5)' }}>
        <VisuallyHidden>
          <Dialog.Title>{t('chat.projects.moveDialog.title')}</Dialog.Title>
        </VisuallyHidden>
        <Flex direction="column" gap="4">
          <Text size="4" weight="bold" style={{ color: 'var(--olive-12)' }}>
            {t('chat.projects.moveDialog.title')}
          </Text>

          {isLoading ? (
            <ListSkeleton variant="menu-row" count={4} glyphSize={16} glyphShape="circle" rowHeight={36} />
          ) : (
            <RadioGroup.Root value={selected ?? '__none__'} onValueChange={(v) => setSelected(v === '__none__' ? null : v)}>
              <Flex direction="column" gap="2" style={{ maxHeight: 280, overflowY: 'auto' }}>
                <Flex asChild align="center" gap="2" style={{ padding: 'var(--space-2)', cursor: 'pointer' }}>
                  <label>
                    <RadioGroup.Item value="__none__" />
                    <Text size="2">{t('chat.projects.moveDialog.removeOption')}</Text>
                  </label>
                </Flex>
                {projects.length === 0 ? (
                  <Text size="2" style={{ color: 'var(--slate-11)', padding: 'var(--space-2)' }}>
                    {t('chat.projects.moveDialog.noProjects')}
                  </Text>
                ) : (
                  projects.map((p) => (
                    <Flex
                      asChild
                      key={p._id}
                      align="center"
                      gap="2"
                      style={{ padding: 'var(--space-2)', cursor: 'pointer' }}
                    >
                      <label>
                        <RadioGroup.Item value={p._id} />
                        <MaterialIcon name="folder" size={16} color="var(--slate-11)" />
                        <Text size="2" style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                          {p.name}
                        </Text>
                      </label>
                    </Flex>
                  ))
                )}
              </Flex>
            </RadioGroup.Root>
          )}

          {target && (
            <Text as="p" role="status" size="2" style={{ color: 'var(--slate-11)' }}>
              {t(readersKey(access, target), { project: target.name })}
            </Text>
          )}

          {error && (
            <Text size="1" style={{ color: 'var(--red-11)' }}>{error}</Text>
          )}
          <Flex gap="2" justify="end">
            <LoadingButton
              type="button"
              variant="outline"
              color="gray"
              size="2"
              onClick={() => onOpenChange(false)}
              disabled={isMoving}
            >
              {t('action.cancel')}
            </LoadingButton>
            <LoadingButton
              type="button"
              size="2"
              color="jade"
              onClick={() => void handleConfirm()}
              loading={isMoving}
              loadingLabel={t('chat.projects.moveDialog.moving')}
              disabled={selected === (currentProjectId ?? null) || (target !== undefined && access === 'loading')}
            >
              {t('action.save')}
            </LoadingButton>
          </Flex>
        </Flex>
      </Dialog.Content>
    </Dialog.Root>
  );
}
