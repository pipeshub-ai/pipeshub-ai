'use client';

import { useTranslation } from 'react-i18next';

import React from 'react';
import { Badge, Flex, Text } from '@radix-ui/themes';
import { UserAvatar } from '@/app/components/ui/user-avatar';
export type { UserAvatarProps, UserAvatarProfile } from '@/app/components/ui/user-avatar';
export { UserAvatar } from '@/app/components/ui/user-avatar';

/**
 * AvatarCell — avatar + name (+ optional email)
 */

export interface AvatarCellProps {
  /** Full name to display */
  name: string;
  /** Email to display below name (optional) */
  email?: string;
  /** Avatar size in px (default: 32) */
  avatarSize?: number;
  /** Whether this is the current user (appends "(You)") */
  isSelf?: boolean;
  /** Optional profile picture URL */
  profilePicture?: string;
  /** Small label beside the name (optional) */
  badge?: string;
}

/**
 * AvatarCell — renders avatar with initials + name (+ optional email).
 *
 * Used in:
 * - Users table: User column (avatar + name + email)
 * - Groups/Teams: Name column (avatar + name), Created by column (avatar + name + email)
 */
export function AvatarCell({
  name,
  email,
  avatarSize = 32,
  isSelf = false,
  profilePicture,
  badge,
}: AvatarCellProps) {
  const { t } = useTranslation();
  const displayName = isSelf ? `${name} (${t('common.you')})` : name;

  return (
    <Flex align="center" gap="3" style={{ minWidth: 0, overflow: 'hidden' }}>
      {/* Decorative: the name beside it is the accessible name, so initials are not read before it */}
      <Flex aria-hidden flexShrink="0">
        <UserAvatar fullName={name} email={email} src={profilePicture} size={avatarSize} radius='small'/>
      </Flex>
      <Flex direction="column" style={{ overflow: 'hidden', minWidth: 0 }}>
        <Flex align="center" gap="2" style={{ minWidth: 0 }}>
          <Text
            size="2"
            weight="medium"
            title={displayName}
            style={{
              color: 'var(--slate-12)',
              whiteSpace: 'nowrap',
              overflow: 'hidden',
              textOverflow: 'ellipsis',
            }}
          >
            {displayName}
          </Text>
          {badge && (
            <Badge color="gray" size="1" style={{ flexShrink: 0 }}>
              {badge}
            </Badge>
          )}
        </Flex>
        {email && (
          <Text
            size="1"
            title={email}
            style={{
              color: 'var(--slate-11)',
              whiteSpace: 'nowrap',
              overflow: 'hidden',
              textOverflow: 'ellipsis',
            }}
          >
            {email}
          </Text>
        )}
      </Flex>
    </Flex>
  );
}
