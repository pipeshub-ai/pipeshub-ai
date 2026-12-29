'use client';

import { useTranslation } from 'react-i18next';
import { Box, Flex } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { Link } from '@/lib/navigation';
import { useEnterprisePrompt } from '@/lib/hooks/use-enterprise-prompt';
import { ENTERPRISE_OVERVIEW_ROUTE } from '@/lib/constants/enterprise';
import { SettingsRow, SettingsSection } from '@/app/(main)/workspace/components';
import { isPro, planLabelKey, useCurrentPlan } from '@/app/(main)/workspace/license/use-current-plan';

/** Which plan this installation is on, on General settings, with the way to the plans page. */
export function WorkspaceEditionSection() {
  const { t } = useTranslation();
  const show = useEnterprisePrompt();
  // Nothing until the license status is read: the section names a plan only once it is known.
  const plan = useCurrentPlan();
  if (!show || !plan) return null;

  return (
    <Box style={{ marginBottom: 'var(--space-5)' }}>
      <SettingsSection title={t('workspace.general.edition.title')}>
        <SettingsRow
          label={t(planLabelKey(plan))}
          description={
            isPro(plan)
              ? t('workspace.general.edition.descriptionPro', { license: t('workspace.license.title') })
              : t('workspace.general.edition.description')
          }
        >
          <Flex justify="end">
            <Button intent="accent" asChild>
              <Link href={`${ENTERPRISE_OVERVIEW_ROUTE}/`}>{t('workspace.enterprise.seePlans')}</Link>
            </Button>
          </Flex>
        </SettingsRow>
      </SettingsSection>
    </Box>
  );
}
