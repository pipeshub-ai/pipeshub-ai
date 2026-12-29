'use client';

import React, { useCallback } from 'react';
import { useRouter } from 'next/navigation';
import { useTranslation } from 'react-i18next';
import { AppDialog } from '@/app/components/ui/app-dialog';
import { Button } from '@/app/components/ui/button';
import type { Connector } from '../types';
import { getPersonalConnectorRedirectType, personalConnectorHref } from '../utils/admin-access-helpers';

export type AdminAccessDialogPhase = 'question' | 'redirect';

export interface AdminAccessRequiredDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  connector: Connector | null;
  phase: AdminAccessDialogPhase;
  onPhaseChange: (phase: AdminAccessDialogPhase) => void;
  onConfirmAdmin: () => void;
}

export function AdminAccessRequiredDialog({
  open,
  onOpenChange,
  connector,
  phase,
  onPhaseChange,
  onConfirmAdmin,
}: AdminAccessRequiredDialogProps) {
  const { t } = useTranslation();
  const router = useRouter();

  const appGroup = connector?.appGroup ?? connector?.name ?? '';
  const connectorName = connector?.name ?? '';
  const personalConnectorType = getPersonalConnectorRedirectType(connector);

  const handleOpenChange = useCallback(
    (nextOpen: boolean) => {
      if (!nextOpen) {
        onPhaseChange('question');
      }
      onOpenChange(nextOpen);
    },
    [onOpenChange, onPhaseChange]
  );

  const handleGoToPersonal = useCallback(() => {
    handleOpenChange(false);
    router.push(personalConnectorHref(personalConnectorType));
  }, [handleOpenChange, personalConnectorType, router]);

  if (!connector) {
    return null;
  }

  const isQuestion = phase === 'question';

  return (
    <AppDialog
      open={open}
      onOpenChange={handleOpenChange}
      width="sm"
      title={
        isQuestion
          ? t('workspace.connectors.adminAccessDialog.title')
          : t('workspace.connectors.adminAccessDialog.redirectTitle')
      }
      description={
        isQuestion
          ? t('workspace.connectors.adminAccessDialog.question', { appGroup })
          : t('workspace.connectors.adminAccessDialog.redirectMessage', { appGroup, connectorName })
      }
      footer={
        isQuestion ? (
          <>
            <Button
              intent="secondary"
              type="button"
              onClick={() => onPhaseChange('redirect')}
            >
              {t('workspace.connectors.adminAccessDialog.noNotAdmin')}
            </Button>
            <Button type="button" onClick={onConfirmAdmin}>
              {t('workspace.connectors.adminAccessDialog.yesContinue')}
            </Button>
          </>
        ) : (
          <>
            <Button
              intent="secondary"
              type="button"
              onClick={() => handleOpenChange(false)}
            >
              {t('workspace.connectors.adminAccessDialog.cancel')}
            </Button>
            <Button type="button" onClick={handleGoToPersonal}>
              {t('workspace.connectors.adminAccessDialog.goToPersonal', { appGroup })}
            </Button>
          </>
        )
      }
    />
  );
}
