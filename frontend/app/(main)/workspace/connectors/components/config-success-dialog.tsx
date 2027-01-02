'use client';

import React, { useEffect, useRef } from 'react';
import { useTranslation } from 'react-i18next';
import { Button, Callout, Dialog, Flex } from '@radix-ui/themes';
import { useConnectorsStore } from '../store';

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
  const autoStartingId = useConnectorsStore((s) => s.autoStartingId);
  const configuredId = useConnectorsStore((s) => s.newlyConfiguredConnectorId);
  const startsByItself = open && autoStartingId !== null && autoStartingId === configuredId;
  const startedIdRef = useRef<string | null>(null);

  // A connector that was on before its settings were saved goes back on without asking: the dialog
  // shows only when that fails, with the reason and the button to try again.
  useEffect(() => {
    const id = startsByItself ? autoStartingId : null;
    if (id !== null && id !== startedIdRef.current) onStartSyncing();
    startedIdRef.current = id;
  }, [startsByItself, autoStartingId, onStartSyncing]);

  return (
    // Escape or a click outside means the same as "I'll do it later".
    <Dialog.Root open={open && (!startsByItself || Boolean(error))} onOpenChange={(next) => !next && onDoLater()}>
      <Dialog.Content
        maxWidth="420px"
        style={{ padding: 'var(--space-5)' }}
        onCloseAutoFocus={focusPageHeading}
      >
        <Flex direction="column" gap="3">
          <Dialog.Title style={{ color: 'var(--gray-12)', margin: 0 }}>
            {t('workspace.connectors.successDialog.title')}
          </Dialog.Title>

          <Dialog.Description size="2" style={{ color: 'var(--gray-11)' }}>
            {t('workspace.connectors.successDialog.description', { name: connectorName })}{' '}
            {t('workspace.connectors.successDialog.descriptionSuffix')}
          </Dialog.Description>

          {error && (
            <Callout.Root color="red" size="1" role="alert">
              <Callout.Text>{error}</Callout.Text>
            </Callout.Root>
          )}

          {children}

          <Flex align="center" gap="3" style={{ marginTop: 'var(--space-1)' }}>
            <Button variant="outline" color="gray" size="2" onClick={onDoLater} style={{ cursor: 'pointer' }}>
              {t('workspace.connectors.successDialog.later')}
            </Button>
            <Button
              variant="solid"
              size="2"
              loading={isStarting}
              onClick={onStartSyncing}
              style={{ cursor: 'pointer' }}
            >
              {t('workspace.connectors.successDialog.startSync')}
            </Button>
          </Flex>
        </Flex>
      </Dialog.Content>
    </Dialog.Root>
  );
}
