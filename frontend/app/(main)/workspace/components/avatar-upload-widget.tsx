'use client';

import React from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, Avatar, DropdownMenu } from '@radix-ui/themes';
import { IconButton } from '@/app/components/ui/icon-button';
import { IconMenuItem } from '@/app/components/ui/icon-menu-item';

export interface AvatarUploadWidgetProps {
  /** URL of the current image (null = no image) */
  src: string | null;
  /** Fallback initial character shown when no image is present */
  initial: string;
  /** Whether an upload is currently in progress */
  uploading?: boolean;
  /** Called when the user wants to upload / change the image */
  onEditClick: () => void;
  /** Called when the user wants to remove the image (dropdown shown only when defined AND src is set) */
  onDeleteClick?: () => void;
  /** Accessible name for the trigger button (covers both the plain-edit and dropdown-menu states) */
  triggerAriaLabel?: string;
}

/**
 * AvatarUploadWidget — small thumbnail (image or initial) + edit icon button.
 *
 * When an image is present and `onDeleteClick` is provided, the edit button
 * opens a dropdown with "Change" and "Remove" options. Otherwise it triggers
 * the file picker directly.
 *
 * Used by both the General settings page (company logo) and the Profile
 * settings page (user profile picture).
 */
export function AvatarUploadWidget({
  src,
  initial,
  uploading = false,
  onEditClick,
  onDeleteClick,
  triggerAriaLabel,
}: AvatarUploadWidgetProps) {
  const { t } = useTranslation();
  const showDropdown = !!src && !!onDeleteClick;

  return (
    <Flex align="center" justify="end" gap="2">
      <Avatar
        size="2"
        variant="soft"
        src={src ?? undefined}
        fallback={uploading ? '…' : initial}
        style={{ flexShrink: 0, borderRadius: 'var(--radius-2)' }}
      />

      {showDropdown ? (
        <DropdownMenu.Root>
          <DropdownMenu.Trigger>
            <IconButton intent="secondary" size="md" icon="edit" disabled={uploading} aria-label={triggerAriaLabel} />
          </DropdownMenu.Trigger>
          <DropdownMenu.Content align="end" sideOffset={4}>
            <IconMenuItem icon="upload" onClick={onEditClick}>
              {t('action.upload')}
            </IconMenuItem>
            <IconMenuItem icon="delete" color="red" onClick={onDeleteClick}>
              {t('action.remove')}
            </IconMenuItem>
          </DropdownMenu.Content>
        </DropdownMenu.Root>
      ) : (
        <IconButton
          intent="secondary"
          size="md"
          icon="edit"
          onClick={onEditClick}
          disabled={uploading}
          aria-label={triggerAriaLabel}
        />
      )}
    </Flex>
  );
}
