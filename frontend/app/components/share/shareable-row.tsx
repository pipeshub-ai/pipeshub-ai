'use client';

import { useTranslation } from 'react-i18next';
import React from 'react';
import { Flex, Text, Box } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { AvatarCell } from '@/app/(main)/workspace/components/avatar-cell';
import type { ShareRole } from './types';
import { RoleDropdownMenu } from './role-dropdown-menu';

interface ShareableRowProps {
  type: 'team' | 'member';
  name: string;
  subtitle?: string;
  avatarUrl?: string;
  /** Whether this row is selected (for suggestion rows) */
  isSelected?: boolean;
  /** Whether this is the entity owner */
  isOwner?: boolean;
  /** Current role (for existing members) */
  role?: ShareRole;
  /** Whether to show the role dropdown */
  showRoleDropdown?: boolean;
  /** When provided, suppresses role options in the dropdown (e.g. for chat) */
  noRolesInfo?: { title: string; description: string };
  roleOptions?: { roles: ShareRole[]; labels?: Record<ShareRole, { label: string; description: string }> };
  /** A team row offers roles like a user row instead of "Teams do not have roles". */
  teamHasRoles?: boolean;
  /** Whether to show a radio button for selection */
  showRadio?: boolean;
  /** Whether to show "Invite to Pipeshub" link */
  showInvite?: boolean;
  /** Whether this is the current user */
  isCurrentUser?: boolean;
  /** Whether this is a service account (shows the badge) */
  isServiceAccount?: boolean;
  /** Callback when the row is toggled (selection) */
  onToggle?: () => void;
  /** Callback when role changes */
  onRoleChange?: (newRole: ShareRole) => void;
  /** Callback for invite action */
  onInvite?: () => void;
  /** Callback for remove action */
  onRemove?: () => void;
  /** Fires when the role dropdown open state changes */
  onRoleDropdownOpenChange?: (open: boolean) => void;
}

export function ShareableRow({
  type,
  name,
  subtitle,
  avatarUrl,
  isSelected = false,
  isOwner = false,
  role,
  showRoleDropdown = false,
  showRadio = false,
  showInvite = false,
  noRolesInfo,
  roleOptions,
  teamHasRoles = false,
  isCurrentUser = false,
  isServiceAccount = false,
  onToggle,
  onRoleChange,
  onInvite,
  onRemove,
  onRoleDropdownOpenChange,
}: ShareableRowProps) {
  const { t } = useTranslation();
  // A suggestion the person picks: a checkbox for the keyboard and screen readers, named by its content.
  const selectable = showRadio && onToggle !== undefined;
  return (
    <Flex
      align="center"
      gap="3"
      {...(selectable && {
        role: 'checkbox',
        'aria-checked': isSelected,
        tabIndex: 0,
        className: 'focus-ring-inset',
        onKeyDown: (e: React.KeyboardEvent<HTMLDivElement>) => {
          if (e.key === ' ' || e.key === 'Enter') {
            e.preventDefault();
            onToggle();
          }
        },
      })}
      style={{
        padding: '6px 0',
        minHeight: '40px',
        borderRadius: 'var(--radius-2)',
        cursor: showRadio ? 'pointer' : 'default',
      }}
      onClick={showRadio ? onToggle : undefined}
    >
      {/* Avatar / Team icon + Name + subtitle */}
      {type === 'team' ? (
        <>
          <Flex
            align="center"
            justify="center"
            style={{
              width: 24,
              height: 24,
              borderRadius: 'var(--radius-2)',
              backgroundColor: 'var(--slate-3)',
              flexShrink: 0,
            }}
          >
            <MaterialIcon name="group" size={18} color="var(--slate-11)" />
          </Flex>
          <Flex direction="column" style={{ flex: 1, minWidth: 0 }}>
            <Text
              size="2"
              weight="medium"
              style={{
                color: 'var(--slate-12)',
                overflow: 'hidden',
                textOverflow: 'ellipsis',
                whiteSpace: 'nowrap',
              }}
            >
              {name}
            </Text>
            {subtitle && (
              <Text
                size="1"
                style={{
                  color: 'var(--slate-11)',
                  overflow: 'hidden',
                  textOverflow: 'ellipsis',
                  whiteSpace: 'nowrap',
                }}
              >
                {subtitle}
              </Text>
            )}
          </Flex>
        </>
      ) : (
        <Box style={{ flex: 1, minWidth: 0 }}>
          <AvatarCell
            name={name}
            email={subtitle}
            avatarSize={32}
            profilePicture={avatarUrl}
            isSelf={isCurrentUser}
            badge={isServiceAccount ? t('workspace.serviceAccounts.memberBadge') : undefined}
          />
        </Box>
      )}

      {/* Right side: radio / role dropdown / owner label / invite */}
      {showRadio && (
        <Box
          aria-hidden="true"
          style={{
            width: 16,
            height: 16,
            borderRadius: '50%',
            border: `2px solid ${isSelected ? 'var(--accent-9)' : 'var(--slate-7)'}`,
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            flexShrink: 0,
          }}
        >
          {isSelected && (
            <Box
              style={{
                width: 8,
                height: 8,
                borderRadius: '50%',
                backgroundColor: 'var(--accent-9)',
              }}
            />
          )}
        </Box>
      )}

      {showRoleDropdown && role && (
        <RoleDropdownMenu
          role={role}
          onRoleChange={onRoleChange}
          onRemove={onRemove}
          memberName={name}
          isTeam={type === 'team' && !teamHasRoles}
          noRolesInfo={noRolesInfo}
          roles={roleOptions?.roles}
          labels={roleOptions?.labels}
          onOpenChange={onRoleDropdownOpenChange}
        />
      )}

      {isOwner && !showRoleDropdown && (
        <Text size="2" style={{ color: 'var(--slate-11)', flexShrink: 0 }}>
          {t('recordView.permissionOwner')}
        </Text>
      )}

      {showInvite && (
        <button
          type="button"
          className="focus-ring-inset"
          style={{
            padding: 0,
            border: 'none',
            borderRadius: 'var(--radius-1)',
            background: 'none',
            font: 'inherit',
            color: 'var(--accent-11)',
            cursor: 'pointer',
            flexShrink: 0,
          }}
          onClick={(e) => {
            e.stopPropagation();
            onInvite?.();
          }}
        >
          <Text size="2">{t('shareSidebar.invite')}</Text>
        </button>
      )}
    </Flex>
  );
}
