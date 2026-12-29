'use client';

import React, { useEffect, useState } from 'react';
import { Checkbox, Flex, Text } from '@radix-ui/themes';
import { AppDialog } from '@/app/components/ui/app-dialog';
import { Button } from '@/app/components/ui/button';
import { useTranslation } from 'react-i18next';
import { useToastStore } from '@/lib/store/toast-store';
import { useUserStore, selectUserEmail } from '@/lib/store/user-store';
import { toastApiFailure } from '@/lib/api/error-toast';
import { useConnectorsStore } from '../../store';
import { useDemoDataStore } from '../store';
import { findSampleAccounts, removeDemoData, type SampleAccount } from '../remove-demo-data';

interface RemoveDemoDataDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** Demo connector instances to delete. */
  connectorIds: string[];
}

/**
 * Confirms removing the Acme Corp demo data: the Demo connector with its
 * records, groups and permissions, and optionally the sample accounts.
 */
export function RemoveDemoDataDialog({ open, onOpenChange, connectorIds }: RemoveDemoDataDialogProps) {
  const { t } = useTranslation();
  const addToast = useToastStore((s) => s.addToast);
  const myEmail = useUserStore(selectUserEmail);
  const [accounts, setAccounts] = useState<SampleAccount[] | null>(null);
  const [deleteAccounts, setDeleteAccounts] = useState(true);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (!open) return;
    let cancelled = false;
    setAccounts(null);
    setDeleteAccounts(true);
    findSampleAccounts(myEmail)
      .then((found) => {
        if (!cancelled) setAccounts(found);
      })
      .catch(() => {
        // Not offering to delete them is safe; they stay under Workspace → Users.
        if (!cancelled) setAccounts([]);
      });
    return () => {
      cancelled = true;
    };
  }, [open, myEmail]);

  const handleConfirm = async () => {
    if (busy) return;
    setBusy(true);
    try {
      const chosen = deleteAccounts && accounts ? accounts : [];
      const { failedAccounts } = await removeDemoData(connectorIds, chosen);
      const connectorsStore = useConnectorsStore.getState();
      connectorIds.forEach((id) => connectorsStore.removeConnectorInstance(id));
      useDemoDataStore.getState().reset();
      onOpenChange(false);
      if (failedAccounts.length > 0) {
        addToast({
          variant: 'warning',
          title: t('demoData.removeDialog.partialTitle'),
          description: t('demoData.removeDialog.partialDescription', {
            // Each account with the server's reason, so the admin knows what to fix before deleting it.
            emails: failedAccounts.map((a) => (a.reason ? `${a.email} (${a.reason})` : a.email)).join(', '),
          }),
        });
      } else {
        addToast({
          variant: 'success',
          title: t('demoData.removeDialog.successTitle'),
          description: chosen.length > 0 ? t('demoData.removeDialog.successAccounts') : undefined,
          duration: 4000,
        });
      }
    } catch (error: unknown) {
      toastApiFailure(error, t('demoData.removeDialog.errorTitle'), t('demoData.removeDialog.errorDescription'));
    } finally {
      setBusy(false);
    }
  };

  const accountNames = (accounts ?? []).map((a) => a.name || a.email).join(', ');

  return (
    <AppDialog
      role="alertdialog"
      open={open}
      onOpenChange={onOpenChange}
      busy={busy}
      width="sm"
      title={t('demoData.removeDialog.title')}
      description={t('demoData.removeDialog.description')}
      footer={
        <>
          <Button intent="secondary" disabled={busy} onClick={() => onOpenChange(false)}>
            {t('demoData.removeDialog.cancel')}
          </Button>
          <Button intent="danger" loading={busy} disabled={accounts === null} onClick={() => void handleConfirm()}>
            {t('demoData.removeDialog.confirm')}
          </Button>
        </>
      }
    >
      {accounts && accounts.length > 0 && (
        <Flex direction="column" gap="1">
          <Text as="label" size="2">
            <Flex gap="2" align="start">
              <Checkbox
                id="remove-demo-data-accounts"
                checked={deleteAccounts}
                disabled={busy}
                onCheckedChange={(v) => setDeleteAccounts(v === true)}
                style={{ marginTop: 2 }}
              />
              {t('demoData.removeDialog.deleteAccounts', { names: accountNames })}
            </Flex>
          </Text>
          <Text size="1" style={{ color: 'var(--text-secondary)', paddingLeft: 'var(--space-5)' }}>
            {t('demoData.removeDialog.deleteAccountsHint')}
          </Text>
        </Flex>
      )}
    </AppDialog>
  );
}
