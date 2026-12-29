'use client';

import React from 'react';
import { useTranslation } from 'react-i18next';
import { AlertDialog, Text } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { DIALOG_WIDTHS, type DialogWidth } from '@/app/components/ui/design-config';
import { AlertDialog as AlertDialogPrimitive } from 'radix-ui';
import { useFocusReturn } from '@/lib/hooks/use-focus-return';

// ========================================
// Types
// ========================================

export interface ConfirmationDialogProps {
  /** Controls open/close */
  open: boolean;
  onOpenChange: (open: boolean) => void;

  /** Dialog title (e.g. "Remove user?") */
  title: string;

  /** Descriptive message body */
  message: React.ReactNode;

  /** Label for the confirm button (e.g. "Remove") */
  confirmLabel: string;

  /** Label for the cancel button */
  cancelLabel?: string;

  /** Visual style of the confirm button */
  confirmVariant?: 'danger' | 'primary';

  /** Whether the confirm action is in-progress */
  isLoading?: boolean;

  /** Label shown on the confirm button while loading (default: "Removing...") */
  confirmLoadingLabel?: string;

  /** When true, the confirm button is hidden (informational dialog only) */
  hideConfirm?: boolean;

  /** Callback when confirm is clicked */
  onConfirm: () => void;

  /**
   * Portal container for overlay + content. Pass the host from
   * {@link useWorkspaceDrawerNestedModalHost} when this dialog must stack above
   * {@link WorkspaceRightPanel} (z-index ~9201); otherwise omit for default body portal.
   */
  container?: HTMLElement | null;

  /**
   * When true, closing returns focus to the element that opened the dialog,
   * or to its menu's trigger when it was opened from a menu item.
   */
  returnFocus?: boolean;

  /** With `returnFocus`: where focus goes when the opener is gone. */
  returnFocusFallback?: () => HTMLElement | null;

  /** Wider only when the message holds a form or a preview. Default: `sm`. */
  width?: DialogWidth;
}

// ========================================
// Component
// ========================================

/**
 * ConfirmationDialog — reusable modal for destructive or important actions.
 *
 * When opened from inside {@link WorkspaceRightPanel}, pass `container` from
 * `useWorkspaceDrawerNestedModalHost(open)` so the overlay sits above the drawer
 * (same pattern as {@link InstanceManagementPanel} delete confirmation).
 */
export function ConfirmationDialog({
  open,
  onOpenChange,
  title,
  message,
  confirmLabel,
  cancelLabel,
  confirmVariant = 'danger',
  isLoading = false,
  confirmLoadingLabel,
  hideConfirm = false,
  onConfirm,
  container,
  returnFocus = false,
  returnFocusFallback,
  width = 'sm',
}: ConfirmationDialogProps) {
  const { t } = useTranslation();
  const resolvedCancelLabel = cancelLabel ?? t('common.cancel');
  const resolvedConfirmLoadingLabel = confirmLoadingLabel ?? t('common.confirm');
  const focusReturn = useFocusReturn({ fallback: returnFocusFallback });
  return (
    <AlertDialog.Root open={open} onOpenChange={(v) => !isLoading && onOpenChange(v)}>
      <AlertDialog.Content
        container={container ?? undefined}
        {...(returnFocus ? focusReturn : {})}
        maxWidth={DIALOG_WIDTHS[width]}
        className="app-dialog"
      >
        <div className="app-dialog-body">
          <AlertDialog.Title className="app-dialog-title" size="4" weight="medium" mb="1">
            {title}
          </AlertDialog.Title>
          {/* The primitive's Description, so markup can sit in a div (a paragraph cannot hold block content) and
              still describe the dialog to a screen reader. */}
          <AlertDialogPrimitive.Description asChild>
            <Text as={typeof message === 'string' ? 'p' : 'div'} size="2" className="app-dialog-description">
              {message}
            </Text>
          </AlertDialogPrimitive.Description>
        </div>
        <div className="app-dialog-footer">
          <AlertDialog.Cancel>
            <Button
              intent="secondary"
              type="button"
              disabled={isLoading}
            >
              {hideConfirm ? t('common.close') : resolvedCancelLabel}
            </Button>
          </AlertDialog.Cancel>
          {!hideConfirm && (
            <Button
              intent={confirmVariant === 'danger' ? 'danger' : 'primary'}
              type="button"
              onClick={(e) => {
                e.preventDefault();
                onConfirm();
              }}
              loading={isLoading}
              loadingLabel={resolvedConfirmLoadingLabel}
            >
              {confirmLabel}
            </Button>
          )}
        </div>
      </AlertDialog.Content>
    </AlertDialog.Root>
  );
}
