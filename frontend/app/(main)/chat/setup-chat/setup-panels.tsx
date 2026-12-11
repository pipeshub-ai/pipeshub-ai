'use client';

import React, { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { toast } from '@/lib/store/toast-store';
import { useSetupChatStore } from '@/lib/store/setup-chat-store';
import { WorkspaceRightPanel } from '@/app/(main)/workspace/components/workspace-right-panel';
import { StepStorage } from '@/app/(main)/onboarding/components/step-storage';
import { SmtpConfigurePanel } from '@/app/(main)/workspace/mail/components/smtp-configure-panel';
import { SmtpApi } from '@/app/(main)/workspace/mail/api';
import type { SmtpConfig } from '@/app/(main)/workspace/mail/types';
import { InviteUsersSidebar } from '@/app/(main)/workspace/users/components';

/**
 * The Settings forms the setup chat opens, mounted at the chat page's root so they cover the whole page.
 * Closing one lands back in the chat; saving one moves the chat on.
 */
export function SetupPanels({ mailDone, onSaved }: { mailDone: boolean; onSaved: () => void }) {
  const { t } = useTranslation();
  const panel = useSetupChatStore((s) => s.panel);
  const openPanel = useSetupChatStore((s) => s.openPanel);
  const [smtpConfig, setSmtpConfig] = useState<SmtpConfig | null>(null);
  const close = () => openPanel(null);
  const saved = () => {
    close();
    onSaved();
  };

  useEffect(() => {
    if (panel !== 'mail') return;
    let live = true;
    SmtpApi.getSmtpConfig()
      .then((config) => {
        if (live) setSmtpConfig(config);
      })
      // Nothing stored yet: the form starts empty.
      .catch(() => undefined);
    return () => {
      live = false;
    };
  }, [panel]);

  // Not left open behind the next page.
  useEffect(() => () => openPanel(null), [openPanel]);

  return (
    <>
      <WorkspaceRightPanel
        open={panel === 'storage'}
        onOpenChange={(open) => {
          if (!open) close();
        }}
        title={t('storageSettings.title')}
        hideFooter
      >
        <StepStorage inSettings onSuccess={saved} />
      </WorkspaceRightPanel>
      <SmtpConfigurePanel
        open={panel === 'mail'}
        isConfigured={mailDone}
        initialConfig={smtpConfig}
        onClose={close}
        onSave={(config) => SmtpApi.saveSmtpConfig(config)}
        onSaveSuccess={() => {
          toast.success(t('workspace.mail.toasts.saved'));
          saved();
        }}
      />
      <InviteUsersSidebar onInviteSuccess={onSaved} isSmtpConfigured={mailDone} />
    </>
  );
}
