'use client';

import React, { useEffect, useId } from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, Text } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { useInlineRename, INLINE_RENAME_MAX_LENGTH } from '../utils/use-inline-rename';
import { PermissionLockIcon } from '@/config';

interface InlineEditableNameProps {
  connectorId: string;
  name: string;
  /** Font size for the text and input (CSS value). Defaults to '14px'. */
  fontSize?: string;
  /** Radix Text `size` prop for the display text. Defaults to '2'. */
  textSize?: '1' | '2' | '3';
  /** Radix Text `weight` for the display text. Defaults to 'regular'. */
  textWeight?: 'regular' | 'medium' | 'bold';
  /** Edit icon size in px. Defaults to 14. */
  iconSize?: number;
  /** Whether to truncate the display text. Defaults to false. */
  truncate?: boolean;
  /** Additional inline styles on the root container. */
  style?: React.CSSProperties;
  /** The caller may not rename: the name is shown with a lock instead of the edit icon. */
  locked?: boolean;
  /** Renaming is off for a reason other than permission (the connector is being removed): no edit icon, and the reason is announced. */
  disabledReason?: string;
  /** After a saved rename, for a caller that reads the name from somewhere other than the connectors store. */
  onRenamed?: (name: string) => void;
}

export function InlineEditableName({
  connectorId,
  name,
  fontSize = '14px',
  textSize = '2',
  textWeight = 'regular',
  iconSize = 14,
  truncate = false,
  style,
  locked = false,
  disabledReason,
  onRenamed,
}: InlineEditableNameProps) {
  const { t } = useTranslation();
  const {
    isEditing,
    editValue,
    isBusy,
    renameError,
    inputRef,
    nameRef,
    measureRef,
    inputWidth,
    startEditing,
    saveRename,
    handleKeyDown,
    handleChange,
    cancelEditing,
  } = useInlineRename({ connectorId, currentName: name, onRenamed });
  const errorId = useId();

  // A rename open when the connector starts being removed is dropped, not saved: the server refuses it now.
  useEffect(() => {
    if (disabledReason && isEditing) cancelEditing();
  }, [disabledReason, isEditing, cancelEditing]);

  return (
    <Flex align="center" style={{ position: 'relative', minWidth: 0, ...style }}>
      {/* Hidden span for measuring text width */}
      <span
        ref={measureRef}
        style={{
          position: 'absolute',
          visibility: 'hidden',
          whiteSpace: 'pre',
          font: 'inherit',
          fontSize,
          padding: 'var(--space-1) var(--space-2)',
        }}
      />

      {isEditing ? (
        <Flex direction="column" gap="1" style={{ minWidth: 0, maxWidth: '100%' }}>
          <input
            ref={inputRef}
            aria-label={t('workspace.connectors.settingsTab.instanceName')}
            value={editValue}
            maxLength={INLINE_RENAME_MAX_LENGTH}
            onChange={handleChange}
            onBlur={() => void saveRename()}
            onKeyDown={handleKeyDown}
            onClick={(e) => e.stopPropagation()}
            disabled={isBusy}
            aria-invalid={renameError ? true : undefined}
            aria-describedby={renameError ? errorId : undefined}
            style={{
              font: 'inherit',
              fontSize,
              color: 'var(--gray-12)',
              backgroundColor: 'var(--color-surface)',
              border: `1px solid ${renameError ? 'var(--red-8)' : 'var(--accent-8)'}`,
              borderRadius: 'var(--radius-1)',
              padding: 'var(--space-1) var(--space-2)',
              outline: 'none',
              width: inputWidth ? `${inputWidth}px` : 'auto',
              minWidth: '60px',
              maxWidth: '100%',
              boxSizing: 'border-box',
            }}
          />
          {renameError ? (
            <Text id={errorId} role="alert" size="1" color="red" onClick={(e) => e.stopPropagation()}>
              {renameError}
            </Text>
          ) : null}
        </Flex>
      ) : (
        <Flex
          ref={nameRef}
          align="center"
          gap="2"
          onClick={(e) => {
            e.stopPropagation();
            if (!locked && !disabledReason) startEditing();
          }}
          {...(locked || disabledReason ? {} : {
            role: 'button',
            tabIndex: 0,
            onKeyDown: (e: React.KeyboardEvent) => {
              if (e.key !== 'Enter' && e.key !== ' ') return;
              e.preventDefault();
              startEditing();
            },
          })}
          title={disabledReason ?? (locked ? undefined : t('menu.rename'))}
          aria-disabled={disabledReason ? true : undefined}
          style={{
            cursor: locked || disabledReason ? 'default' : 'pointer',
            minHeight: 28,
            minWidth: 0,
            maxWidth: '100%',
          }}
        >
          <Text
            size={textSize}
            weight={textWeight}
            style={{
              color: 'var(--gray-12)',
              ...(truncate
                ? {
                    overflow: 'hidden',
                    textOverflow: 'ellipsis',
                    whiteSpace: 'nowrap',
                  }
                : {}),
            }}
          >
            {name}
          </Text>
          {disabledReason ? null : locked ? (
            <PermissionLockIcon />
          ) : (
            <MaterialIcon
              name="edit"
              size={iconSize}
              color="var(--gray-11)"
              style={{ flexShrink: 0 }}
            />
          )}
        </Flex>
      )}
    </Flex>
  );
}
