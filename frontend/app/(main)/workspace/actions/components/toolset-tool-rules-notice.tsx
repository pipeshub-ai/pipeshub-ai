'use client';

import { useTranslation } from 'react-i18next';
import { AppDialog } from '@/app/components/ui/app-dialog';
import { Button } from '@/app/components/ui/button';
import { EnterpriseFeatureNotice } from '@/config';

interface ToolsetToolRulesNoticeProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  instanceId: string;
  instanceName: string;
  toolsetType: string;
  personal?: boolean;
  /** Portal host, to stack above a workspace drawer (`useWorkspaceDrawerNestedModalHost`). */
  container?: HTMLElement | null;
}

/** "Tool approvals" in this edition: what a toolset's tools do by default, and where organization
 * rules are available. Same props as the rules editor, so either can sit behind the button. */
export function ToolsetToolRulesNotice({ open, onOpenChange, instanceName, container }: ToolsetToolRulesNoticeProps) {
  const { t } = useTranslation();

  return (
    <AppDialog
      open={open}
      onOpenChange={onOpenChange}
      container={container ?? undefined}
      title={t('workspace.actions.toolRules.title', { name: instanceName })}
      description={t('workspace.actions.toolRules.defaults')}
      footer={
        <Button intent="secondary" onClick={() => onOpenChange(false)}>
          {t('common.close')}
        </Button>
      }
    >
      <EnterpriseFeatureNotice
        availableIn="enterprise"
        title={t('workspace.actions.toolRules.enterpriseTitle')}
        description={t('workspace.actions.toolRules.enterpriseDescription')}
      />
    </AppDialog>
  );
}
