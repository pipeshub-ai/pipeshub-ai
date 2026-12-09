'use client';

import { useTranslation } from 'react-i18next';
import { Box, Button } from '@radix-ui/themes';
import { Link } from '@/lib/navigation';
import { useEnterprisePrompt } from '@/lib/hooks/use-enterprise-prompt';
import { ENTERPRISE_OVERVIEW_ROUTE } from '@/lib/constants/enterprise';
import { SettingsRow, SettingsSection } from '@/app/(main)/workspace/components';
import { isPro, planLabelKey, useCurrentPlan } from '@/app/(main)/workspace/license/use-current-plan';

/** Which plan this installation is on, on General settings, with the way to the plans page. */
export function WorkspaceEditionSection() {
  const { t } = useTranslation();
  const show = useEnterprisePrompt();
  // Community until the license status says otherwise: this build without a key is Community.
  const plan = useCurrentPlan() ?? 'community';
  if (!show) return null;

  return (
    <Box style={{ marginBottom: 'var(--space-5)' }}>
      <SettingsSection title={t('workspace.general.edition.title')}>
        <SettingsRow
          label={t(planLabelKey(plan))}
          description={t(isPro(plan) ? 'workspace.general.edition.descriptionPro' : 'workspace.general.edition.description')}
        >
          <Button asChild size="2" variant="soft" className="touch-hit">
            <Link href={`${ENTERPRISE_OVERVIEW_ROUTE}/`}>{t('workspace.enterprise.seePlans')}</Link>
          </Button>
        </SettingsRow>
      </SettingsSection>
    </Box>
  );
}
