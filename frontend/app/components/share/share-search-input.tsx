'use client';

import React, { useEffect, useRef, type RefObject } from 'react';
import { useTranslation } from 'react-i18next';
import { Badge, Flex, Box, Text } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import type { ShareRole, ShareSelection } from './types';
import { RoleDropdownMenu } from './role-dropdown-menu';

interface ShareSearchInputProps {
  /** Currently selected items (shown as chips) */
  selections: ShareSelection[];
  /** Current search query */
  searchQuery: string;
  /** Currently selected role for new shares */
  selectedRole: ShareRole;
  /** Whether to show the role picker on chips */
  supportsRoles: boolean;
  /** Whether teams can be picked; the placeholder only mentions teams when they can. */
  supportsTeams?: boolean;
  /** Teams carry a role too, so a team-only selection still shows the role picker. */
  teamsHaveRoles?: boolean;
  roleOptions?: { roles: ShareRole[]; labels?: Record<ShareRole, { label: string; description: string }> };
  /** Callback when search query changes */
  onSearchChange: (query: string) => void;
  /** Callback when a selection is removed */
  onRemoveSelection: (id: string) => void;
  /** Callback when role changes */
  onRoleChange: (role: ShareRole) => void;
  /** Callback to remove the last selection (backspace behaviour) */
  onRemoveLastSelection?: () => void;
  /** Callback when user presses Enter/comma with an email-like value */
  onEmailSubmit?: (email: string) => void;
  /** Chips wrap onto new lines and the box grows with them, then scrolls, instead of one sideways-scrolling line. */
  multiline?: boolean;
  /** The text field, for a caller that puts the focus in it. */
  fieldRef?: RefObject<HTMLInputElement | null>;
}

export function ShareSearchInput({
  selections,
  searchQuery,
  selectedRole,
  supportsRoles,
  supportsTeams = true,
  teamsHaveRoles = false,
  roleOptions,
  onSearchChange,
  onRemoveSelection,
  onRoleChange,
  onRemoveLastSelection,
  onEmailSubmit,
  multiline = false,
  fieldRef,
}: ShareSearchInputProps) {
  const { t } = useTranslation();
  const searchLabel = t(supportsTeams ? 'shareSidebar.searchPlaceholderTeams' : 'shareSidebar.searchPlaceholderUsers');
  const ownRef = useRef<HTMLInputElement>(null);
  const inputRef = fieldRef ?? ownRef;
  const chipsRef = useRef<HTMLDivElement>(null);
  // Once the chips scroll, keep the input (the last row) in view as people are added.
  useEffect(() => {
    const box = chipsRef.current;
    if (multiline && box) box.scrollTop = box.scrollHeight;
  }, [multiline, selections.length]);
  const hasRoleSelection = selections.some((s) => s.type === 'user' || (teamsHaveRoles && s.type === 'team'));

  return (
    <Flex
      align="center"
      onClick={() => inputRef.current?.focus()}
      style={{
        border: '1px solid var(--slate-6)',
        borderRadius: 'var(--radius-3)',
        background: 'var(--tokens-colors-surface)',
        padding: '4px',
        cursor: 'text',
        minHeight: 40,
        gap: 0,
      }}
    >
      {/* Scrollable area for chips + input */}
      <Flex
        align="center"
        gap="2"
        ref={chipsRef}
        className={multiline ? undefined : 'no-scrollbar'}
        style={{
          flex: 1,
          minWidth: 0,
          overflowX: multiline ? 'hidden' : 'auto',
          overflowY: multiline ? 'auto' : 'hidden',
          flexWrap: multiline ? 'wrap' : 'nowrap',
          // About four rows of chips, then the box scrolls.
          maxHeight: multiline ? 136 : undefined,
          rowGap: multiline ? 6 : undefined,
          paddingLeft: 8,
          paddingRight: 4,
        }}
      >
        {/* Selected chips */}
        {selections.map((selection) => (
          <Flex
            key={selection.id}
            align="center"
            gap="1"
            style={{
              backgroundColor: selection.isInvalid ? 'var(--red-a3)' : 'var(--accent-a3)',
              borderRadius: 'var(--radius-2)',
              padding: '4px 8px',
              flexShrink: 0,
              // A long address must not push the chip wider than the box (it clipped at 375px).
              maxWidth: 'calc(100% - 8px)',
              minWidth: 0,
            }}
          >
            <Text
              size="2"
              title={selection.email || selection.name}
              style={{
                color: selection.isInvalid ? 'var(--red-11)' : 'var(--accent-11)',
                whiteSpace: 'nowrap',
                overflow: 'hidden',
                textOverflow: 'ellipsis',
                minWidth: 0,
              }}
            >
              {selection.email || selection.name}
            </Text>
            {selection.isServiceAccount && (
              <Badge color="gray" size="1" style={{ flexShrink: 0 }}>
                {t('workspace.serviceAccounts.memberBadge')}
              </Badge>
            )}
            <button
              type="button"
              className="focus-ring-inset"
              aria-label={t('shareSidebar.removeSelection', { name: selection.email || selection.name })}
              style={{
                display: 'flex',
                alignItems: 'center',
                padding: 0,
                border: 'none',
                borderRadius: 'var(--radius-1)',
                background: 'none',
                cursor: 'pointer',
              }}
              onClick={(e) => {
                e.stopPropagation();
                onRemoveSelection(selection.id);
              }}
            >
              <MaterialIcon name="close" size={14} color={selection.isInvalid ? 'var(--red-11)' : 'var(--accent-11)'} />
            </button>
          </Flex>
        ))}

        {/* Search input */}
        <input
          ref={inputRef}
          type="text"
          // A browser's saved addresses would cover the suggestions below.
          autoComplete="off"
          value={searchQuery}
          onChange={(e) => onSearchChange(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Backspace' && searchQuery === '' && selections.length > 0) {
              onRemoveLastSelection?.();
            }
            if ((e.key === 'Enter' || e.key === ',') && searchQuery.includes('@') && searchQuery.trim().length > 0) {
              e.preventDefault();
              onEmailSubmit?.(searchQuery.trim());
              onSearchChange('');
            }
          }}
          // Its name is the placeholder's words, kept when the placeholder goes after the first pick.
          aria-label={searchLabel}
          placeholder={selections.length === 0 ? searchLabel : ''}
          style={{
            border: 'none',
            outline: 'none',
            flex: 1,
            minWidth: 120,
            fontSize: '14px',
            fontFamily: 'var(--default-font-family)',
            backgroundColor: 'transparent',
            color: 'var(--slate-12)',
            padding: 0,
          }}
        />
      </Flex>

      {/* Role picker — users, plus teams where the entity gives teams a role */}
      {hasRoleSelection && supportsRoles && (
        <Box style={{ flexShrink: 0, paddingRight: 4 }}>
          <RoleDropdownMenu
            role={selectedRole}
            onRoleChange={onRoleChange}
            roles={roleOptions?.roles}
            labels={roleOptions?.labels}
          />
        </Box>
      )}
    </Flex>
  );
}
