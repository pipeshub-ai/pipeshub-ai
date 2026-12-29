'use client';

import React, { useEffect, useId, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, Text, TextField } from '@radix-ui/themes';
import { AppDialog } from '@/app/components/ui/app-dialog';
import { Button } from '@/app/components/ui/button';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';

export interface DestructiveTypedConfirmationDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  heading: string;
  body: React.ReactNode;
  confirmationKeyword: string;
  confirmInputLabel: string;
  primaryButtonText: string;
  cancelLabel?: string;
  onConfirm: () => void;
  isLoading?: boolean;
  confirmLoadingLabel?: string;
  /**
   * Portal target for Radix's overlay + `Dialog.Content` — same contract as
   * {@link ConfirmationDialog}'s `container` prop. Pass the host from
   * `useWorkspaceDrawerNestedModalHost` when this dialog opens from inside
   * `WorkspaceRightPanel` (z-index ~9201): without it, the dialog portals to
   * `document.body` BEFORE the drawer's own portal, so the drawer paints on top.
   */
  container?: HTMLElement | null;
  /** A warning icon before the heading (org deletion, ORGDEL). */
  headingIcon?: string;
  /** An icon on the destructive button. */
  confirmIcon?: string;
  /** On a phone, open as a bottom sheet with full-width buttons. */
  phoneSheet?: boolean;
  /** Shown under the box while what is typed is not the keyword; a generic line when omitted. */
  mismatchHint?: string;
}

export function DestructiveTypedConfirmationDialog({
  open,
  onOpenChange,
  heading,
  body,
  confirmationKeyword,
  confirmInputLabel,
  primaryButtonText,
  cancelLabel = 'Cancel',
  onConfirm,
  isLoading = false,
  confirmLoadingLabel = '…',
  container,
  headingIcon,
  confirmIcon,
  phoneSheet = false,
  mismatchHint,
}: DestructiveTypedConfirmationDialogProps) {
  const { t } = useTranslation();
  const [input, setInput] = useState('');
  const hintId = useId();
  const isPhone = useIsMobile();
  const sheet = phoneSheet && isPhone;

  useEffect(() => {
    setInput('');
  }, [open, confirmationKeyword]);

  const matches = confirmationKeyword.length > 0 && input === confirmationKeyword;
  // An empty box is not a mistake yet; only text that is not the keyword gets the hint.
  const mismatch = input.length > 0 && !matches;

  const handleCancel = () => {
    if (!isLoading) onOpenChange(false);
  };

  return (
    <AppDialog
      open={open}
      onOpenChange={onOpenChange}
      busy={isLoading}
      container={container ?? undefined}
      onClick={(e) => e.stopPropagation()}
      title={
        headingIcon ? (
          <Flex as="span" align="center" gap="2">
            <MaterialIcon name={headingIcon} size={20} color="var(--red-11)" />
            {heading}
          </Flex>
        ) : (
          heading
        )
      }
      style={
        sheet
          ? {
              position: 'fixed',
              insetInline: 0,
              bottom: 0,
              width: '100vw',
              maxWidth: '100vw',
              maxHeight: '92dvh',
              margin: 0,
              borderRadius: 'var(--radius-5) var(--radius-5) 0 0',
            }
          : undefined
      }
      footer={
        <>
          <Button
            intent="secondary"
            size={sheet ? 'lg' : 'md'}
            onClick={handleCancel}
            disabled={isLoading}
            style={sheet ? { width: '100%' } : undefined}
          >
            {cancelLabel}
          </Button>
          <Button
            intent="danger"
            size={sheet ? 'lg' : 'md'}
            icon={confirmIcon}
            onClick={onConfirm}
            disabled={!matches}
            loading={isLoading}
            loadingLabel={confirmLoadingLabel}
            style={sheet ? { width: '100%', order: -1 } : undefined}
          >
            {primaryButtonText}
          </Button>
        </>
      }
    >
      <Flex direction="column" gap="4">
        <Flex direction="column" gap="2">
          {body}
        </Flex>
        <Flex direction="column" gap="2">
          <Text as="label" htmlFor={`${hintId}-input`} size="2" weight="medium">
            {confirmInputLabel}
          </Text>
          <TextField.Root
            // The accent focus ring reads as "correct": keep it grey until the text matches.
            color={matches ? undefined : 'gray'}
            value={input}
            onChange={(e) => setInput(e.target.value)}
            disabled={isLoading || confirmationKeyword.length === 0}
            autoComplete="off"
            id={`${hintId}-input`}
            aria-invalid={mismatch || undefined}
            aria-describedby={mismatch ? hintId : undefined}
            data-state={matches ? 'match' : mismatch ? 'mismatch' : 'empty'}
            data-testid="typed-confirm-input"
            style={matches ? { boxShadow: 'inset 0 0 0 1px var(--accent-8), 0 0 0 1px var(--accent-8)' } : undefined}
          >
            {matches && (
              <TextField.Slot side="right">
                <span className="pop-in" style={{ display: 'inline-flex' }}>
                  <MaterialIcon name="check_circle" size={16} color="var(--accent-11)" />
                </span>
              </TextField.Slot>
            )}
          </TextField.Root>
          {mismatch && (
            <Flex align="center" gap="1" id={hintId} data-testid="typed-confirm-mismatch">
              <MaterialIcon name="info" size={14} color="var(--text-secondary)" />
              <Text size="1" style={{ color: 'var(--text-secondary)' }}>
                {mismatchHint ?? t('dialog.typedConfirmMismatch')}
              </Text>
            </Flex>
          )}
        </Flex>
      </Flex>
    </AppDialog>
  );
}
