'use client';

import React from 'react';
import { useRouter } from 'next/navigation';
import { useTranslation } from 'react-i18next';
import { AppDialog } from '@/app/components/ui/app-dialog';
import { Notice } from '@/app/components/ui/notice';
import { Button } from '@/app/components/ui/button';
import type { Connector } from '../types';
import { personalConnectorHref } from '../utils/admin-access-helpers';

export interface TeamVisibilityWarningDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  connector: Connector | null;
  hasPersonal: boolean;
  onContinue: () => void;
}

/** Shown before creating a team connector whose data the whole organization will be able to search. */
export function TeamVisibilityWarningDialog({
  open,
  onOpenChange,
  connector,
  hasPersonal,
  onContinue,
}: TeamVisibilityWarningDialogProps) {
  const { t } = useTranslation();
  const router = useRouter();

  if (!connector) return null;
  const name = connector.name;

  return (
    <AppDialog
      open={open}
      onOpenChange={onOpenChange}
      title={t('workspace.connectors.teamVisibilityDialog.title', { name })}
      description={
        hasPersonal
          ? t('workspace.connectors.teamVisibilityDialog.usePersonal')
          : t('workspace.connectors.teamVisibilityDialog.teamOnly', { name })
      }
      footer={
        <>
          <Button intent="secondary" type="button" onClick={() => onOpenChange(false)}>
            {t('workspace.connectors.teamVisibilityDialog.cancel')}
          </Button>
          <Button type="button" intent={hasPersonal ? 'secondary' : 'primary'} onClick={onContinue}>
            {t('workspace.connectors.teamVisibilityDialog.continueTeam')}
          </Button>
          {hasPersonal && (
            <Button
              type="button"
              onClick={() => {
                onOpenChange(false);
                router.push(personalConnectorHref(connector.type));
              }}
            >
              {t('workspace.connectors.teamVisibilityDialog.goToPersonal')}
            </Button>
          )}
        </>
      }
    >
      <Notice tone="warning">{t('workspace.connectors.teamVisibilityDialog.noPermissions', { name })}</Notice>
    </AppDialog>
  );
}
