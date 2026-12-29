'use client';

import React from 'react';
import { useTranslation } from 'react-i18next';
import { Flex } from '@radix-ui/themes';
import { AppDialog } from '@/app/components/ui/app-dialog';
import { Notice } from '@/app/components/ui/notice';
import { Button } from '@/app/components/ui/button';

// ========================================
// Props
// ========================================

interface ConfigSuccessDialogProps {
  open: boolean;
  connectorName: string;
  onStartSyncing: () => void;
  onDoLater: () => void;
  /**
   * The sync is being started. The dialog stays closable: closing it does not cancel the
   * request, and the connector's card keeps showing that sync is turning on.
   */
  isStarting?: boolean;
  /** Why the last try to start the sync failed; the dialog stays open so it can be tried again. */
  error?: string;
  /** Shown under the description, before the buttons. */
  children?: React.ReactNode;
}

// The dialog opens after the setup panel has closed, so Radix has no trigger to give
// focus back to; land keyboard users on the page's heading instead of the body.
function focusPageHeading(event: Event) {
  const heading = document.querySelector<HTMLElement>('main h1, h1');
  if (!heading) return;
  event.preventDefault();
  if (!heading.hasAttribute('tabindex')) heading.setAttribute('tabindex', '-1');
  heading.focus({ preventScroll: true });
}

// ========================================
// ConfigSuccessDialog
// ========================================

export function ConfigSuccessDialog({
  open,
  connectorName,
  onStartSyncing,
  onDoLater,
  isStarting = false,
  error,
  children,
}: ConfigSuccessDialogProps) {
  const { t } = useTranslation();

  return (
    // Escape or a click outside means the same as "I'll do it later".
    <AppDialog
      open={open}
      onOpenChange={(next) => !next && onDoLater()}
      onCloseAutoFocus={focusPageHeading}
      width="sm"
      title={t('workspace.connectors.successDialog.title')}
      description={
        <>
          {t('workspace.connectors.successDialog.description', { name: connectorName })}{' '}
          {t('workspace.connectors.successDialog.descriptionSuffix')}
        </>
      }
      footer={
        <>
          <Button intent="secondary" onClick={onDoLater}>
            {t('workspace.connectors.successDialog.later')}
          </Button>
          <Button loading={isStarting} onClick={onStartSyncing}>
            {t('workspace.connectors.successDialog.startSync')}
          </Button>
        </>
      }
    >
      {(error || children) && (
        <Flex direction="column" gap="3">
          {error && (
            <Notice tone="danger" role="alert">
              {error}
            </Notice>
          )}
          {children}
        </Flex>
      )}
    </AppDialog>
  );
}
