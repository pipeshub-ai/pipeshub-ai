'use client';

import React from 'react';
import { Box, Flex, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { UserAvatar } from '@/app/components/ui/user-avatar';
import { useUserDirectoryEntry } from '@/lib/hooks/use-user-directory-entry';
import { userDisplayName } from '@/lib/utils/formatters';
import { SharedAvatarStack } from '@/app/components/share/shared-avatar-stack';
import type { TFunction } from 'i18next';
import { useUserStore } from '@/lib/store/user-store';
import type { ProjectDetail } from '@/chat/project-types';
import { PanelCard, PanelHeader, PanelRow } from './panel-section';

interface AboutCardProps {
  project: ProjectDetail;
  isOwner: boolean;
  /** Opens the Share dialog from the Members row (owner only). */
  onOpenShare?: () => void;
}

/** Who can see the project: the whole org, the people it is shared with, or only its owner. */
export function projectVisibilityLabel(
  project: Pick<ProjectDetail, 'visibility' | 'members'>,
  isOwner: boolean,
  t: TFunction,
): string {
  if (project.visibility === 'org') return t('chat.projects.workspace.visibilityOrg');
  const count = project.members?.length ?? 0;
  if (count > 0) {
    return t('chat.projects.workspace.visibilityShared', {
      members: t('chat.projects.workspace.memberCount', { count }),
    });
  }
  return isOwner ? t('chat.projects.workspace.visibilityPrivate') : t('chat.projects.workspace.visibilityPrivateOwner');
}

/** Avatars shown in the Members row; one directory lookup each. */
const MAX_AVATARS = 3;

export function AboutCard({ project, isOwner, onOpenShare }: AboutCardProps) {
  const { t } = useTranslation();
  const profile = useUserStore((s) => s.profile);
  const owner = useUserDirectoryEntry(isOwner ? null : project.userId);

  const ownerAvatar = isOwner ? (
    <UserAvatar
      fullName={profile?.fullName}
      firstName={profile?.firstName}
      lastName={profile?.lastName}
      email={profile?.email}
      src={profile?.avatarUrl}
      size={20}
    />
  ) : (
    <UserAvatar fullName={owner?.name} email={owner?.email} src={owner?.profilePicture} size={20} />
  );
  const ownerName = isOwner
    ? t('chat.projects.workspace.youLabel', { defaultValue: 'You' })
    : userDisplayName(owner) ?? t('chat.projects.roles.owner');

  const visibilityLabel = projectVisibilityLabel(project, isOwner, t);
  const memberCount = project.members?.length ?? 0;
  // The project document carries bare member ids: look the shown users up (batched, cached) for name and photo.
  const shown = (project.members ?? []).slice(0, MAX_AVATARS);
  const userIdAt = (i: number) => (shown[i]?.principalType === 'user' ? shown[i].principalId : null);
  const looked = [useUserDirectoryEntry(userIdAt(0)), useUserDirectoryEntry(userIdAt(1)), useUserDirectoryEntry(userIdAt(2))];
  const avatarMembers = (project.members ?? []).map((m, i) => ({
    id: `${m.principalType}:${m.principalId}`,
    name: m.name || userDisplayName(looked[i]) || m.email || '',
    avatarUrl: looked[i]?.profilePicture,
    type: m.principalType,
  }));

  return (
    <PanelCard>
      <PanelHeader title={t('chat.projects.workspace.aboutTitle', { defaultValue: 'About' })} />
      <Box style={{ padding: '0 var(--space-4)' }}>
        <PanelRow
          label={t('chat.projects.workspace.ownerLabel', { defaultValue: 'Owner' })}
          value={
            <Flex align="center" gap="2">
              {ownerAvatar}
              <Text size="1" style={{ color: 'var(--slate-11)' }}>
                {ownerName}
              </Text>
            </Flex>
          }
          isFirst
        />
        <PanelRow
          label={t('chat.projects.workspace.visibilityLabel', { defaultValue: 'Visibility' })}
          value={visibilityLabel}
        />
        <PanelRow
          label={t('chat.projects.workspace.membersTitle')}
          onClick={isOwner ? onOpenShare : undefined}
          value={
            <Flex align="center" gap="2">
              {memberCount > 0 && <SharedAvatarStack members={avatarMembers} maxVisible={MAX_AVATARS} size={20} />}
              <Text size="1" style={{ color: 'var(--slate-11)' }}>
                {memberCount > 0
                  ? t('chat.projects.workspace.memberCount', { count: memberCount })
                  : t('chat.projects.workspace.membersStatusOnlyYou')}
              </Text>
            </Flex>
          }
        />
      </Box>
    </PanelCard>
  );
}
