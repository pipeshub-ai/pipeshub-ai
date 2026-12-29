'use client';

import React, { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Checkbox, Flex, Text } from '@radix-ui/themes';
import { AppDialog } from '@/app/components/ui/app-dialog';
import { Button } from '@/app/components/ui/button';
import { Card } from '@/app/components/ui/card';
import type { Tone } from '@/app/components/ui/design-config';
import { IconTile } from '@/app/components/ui/icon-tile';
import { Notice } from '@/app/components/ui/notice';

const LIST: React.CSSProperties = {
  display: 'grid',
  gap: 'var(--space-1)',
  margin: 0,
  paddingLeft: '1rem',
  listStyleType: 'disc',
  color: 'var(--text-primary)',
};

/** One thing the choice changes: an icon, a title and what it means. */
function InfoCard({
  icon,
  tone,
  title,
  children,
}: {
  icon: string;
  tone: Tone;
  title: React.ReactNode;
  children: React.ReactNode;
}) {
  return (
    <Card padding="sm" surface="subtle">
      <Flex align="start" gap="3">
        <IconTile icon={icon} tone={tone} />
        <Flex direction="column" gap="1" style={{ flex: 1, minWidth: 0 }}>
          <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
            {title}
          </Text>
          {children}
        </Flex>
      </Flex>
    </Card>
  );
}

function Acknowledgement({
  checked,
  onChange,
  disabled,
  children,
}: {
  checked: boolean;
  onChange: (checked: boolean) => void;
  disabled: boolean;
  children: React.ReactNode;
}) {
  return (
    <label style={{ display: 'flex', alignItems: 'flex-start', gap: 'var(--space-2)', cursor: disabled ? 'default' : 'pointer' }}>
      <Checkbox checked={checked} onCheckedChange={(v) => onChange(v === true)} disabled={disabled} style={{ marginTop: 2 }} />
      <Text size="2" style={{ color: 'var(--text-primary)' }}>
        {children}
      </Text>
    </label>
  );
}

export interface ServiceAccountConfirmDialogProps {
  open: boolean;
  agentName: string;
  creating: boolean;
  error: string | null;
  isConverting?: boolean;
  hideOrgAccess?: boolean;
  onClose: () => void;
  onConfirm: () => void | Promise<void>;
}

export function ServiceAccountConfirmDialog({
  open,
  agentName,
  creating,
  error,
  isConverting = false,
  hideOrgAccess = false,
  onClose,
  onConfirm,
}: ServiceAccountConfirmDialogProps) {
  const { t } = useTranslation();

  const title = isConverting ? t('agentBuilder.svcAcctConvertTitle') : t('agentBuilder.svcAcctCreateTitle');
  const description = isConverting
    ? t(hideOrgAccess ? 'agentBuilder.svcAcctConvertDescNoOrg' : 'agentBuilder.svcAcctConvertDesc')
    : t(hideOrgAccess ? 'agentBuilder.svcAcctCreateDescNoOrg' : 'agentBuilder.svcAcctCreateDesc');
  const confirmLabel = isConverting ? t('agentBuilder.svcAcctConvertLabel') : t('agentBuilder.svcAcctCreateLabel');
  const busyLabel = isConverting ? t('agentBuilder.svcAcctConvertBusy') : t('agentBuilder.svcAcctCreateBusy');

  const [ackKnowledge, setAckKnowledge] = useState(false);
  const [ackToolsets, setAckToolsets] = useState(false);
  const [ackOrg, setAckOrg] = useState(hideOrgAccess);

  useEffect(() => {
    if (!open) return;
    setAckKnowledge(false);
    setAckToolsets(false);
    setAckOrg(hideOrgAccess);

    const main = document.querySelector<HTMLElement>('[data-app-main-scroll]');
    const prevOverflow = main ? main.style.overflow : '';
    if (main) main.style.overflow = 'hidden';
    return () => {
      if (main) main.style.overflow = prevOverflow;
    };
  }, [open]);

  const allAcknowledged = ackKnowledge && ackToolsets && ackOrg;
  const confirmDisabled = creating || !allAcknowledged;

  const handleOpenChange = (next: boolean) => {
    if (!next && !creating) onClose();
  };

  return (
    <AppDialog
      open={open}
      onOpenChange={handleOpenChange}
      width="lg"
      busy={creating}
      title={title}
      description={description}
      footer={
        <>
          <Button intent="secondary" type="button" onClick={onClose} disabled={creating}>
            {t('action.cancel')}
          </Button>
          <Button
            type="button"
            onClick={() => void onConfirm()}
            disabled={confirmDisabled && !creating}
            loading={creating}
            loadingLabel={busyLabel}
          >
            {confirmLabel}
          </Button>
        </>
      }
    >
      <Flex direction="column" gap="3">
        <Text size="2" style={{ color: 'var(--text-secondary)' }}>
          {t('agentBuilder.svcAcctAgentLabel')}{' '}
          <Text weight="medium" style={{ color: 'var(--text-primary)' }}>
            {agentName.trim() || t('agentBuilder.svcAcctUnnamed')}
          </Text>
        </Text>

        <InfoCard icon="shield" tone="danger" title={t('agentBuilder.svcAcctKnowledgeTitle')}>
          <Text as="div" size="2">
            <ul style={LIST}>
              <li>{t('agentBuilder.svcAcctKnowledgeNote1')}</li>
              <li>{t('agentBuilder.svcAcctKnowledgeNote2')}</li>
            </ul>
          </Text>
        </InfoCard>

        <InfoCard icon="vpn_key" tone="accent" title={t('agentBuilder.svcAcctToolsetsTitle')}>
          <Text as="div" size="2">
            <ul style={LIST}>
              <li>{t('agentBuilder.svcAcctToolsetsNote1')}</li>
              {isConverting ? <li>{t('agentBuilder.svcAcctToolsetsNote2Convert')}</li> : null}
            </ul>
          </Text>
        </InfoCard>

        {!hideOrgAccess && (
          <InfoCard icon="groups" tone="danger" title={t('agentBuilder.svcAcctOrgTitle')}>
            <Text size="2">{t('agentBuilder.svcAcctOrgDesc')}</Text>
          </InfoCard>
        )}

        <Card padding="sm">
          <Flex direction="column" gap="2">
            <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
              {t('agentBuilder.svcAcctConfirmTitle')}
            </Text>
            <Acknowledgement checked={ackKnowledge} onChange={setAckKnowledge} disabled={creating}>
              {t('agentBuilder.svcAcctAckKnowledge')}
            </Acknowledgement>
            <Acknowledgement checked={ackToolsets} onChange={setAckToolsets} disabled={creating}>
              {t('agentBuilder.svcAcctAckToolsets')}
            </Acknowledgement>
            {!hideOrgAccess && (
              <Acknowledgement checked={ackOrg} onChange={setAckOrg} disabled={creating}>
                {t('agentBuilder.svcAcctAckOrg')}
              </Acknowledgement>
            )}
            {!allAcknowledged ? (
              <Text size="1" style={{ color: 'var(--text-secondary)' }}>
                {isConverting
                  ? t('agentBuilder.svcAcctCheckboxHintConvert')
                  : t('agentBuilder.svcAcctCheckboxHintCreate')}
              </Text>
            ) : null}
          </Flex>
        </Card>

        {error ? (
          <Notice tone="danger" role="alert">
            {error}
          </Notice>
        ) : null}
      </Flex>
    </AppDialog>
  );
}
