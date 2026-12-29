'use client';

import { useState } from 'react';
import useSWR from 'swr';
import { Box } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { Notice } from '@/app/components/ui/notice';
import { useTranslation } from 'react-i18next';
import { ToolsetsApi } from '@/app/(main)/toolsets/api';
import { toastApiFailure } from '@/lib/api';
import { revalidateSwrKey } from '@/lib/api/swr-cache';
import { toast } from '@/lib/store/toast-store';
import { agentsAwaitingConfirmationKey, agentToolConfirmationKey } from '../../api';

/**
 * A service account agent whose tools no org admin has confirmed: its tools that list people (members, groups,
 * access requests) are held until an admin does. An admin confirms here; anyone else is told it is waiting.
 * Shows nothing while the state is unknown or the agent is confirmed, so it is mounted on its own, not only
 * when another alert shows.
 */
export function AgentToolConfirmationBanner({ agentKey, isAdmin }: { agentKey: string; isAdmin: boolean | null }) {
  const { t } = useTranslation();
  const [saving, setSaving] = useState(false);
  const { data, mutate } = useSWR(agentToolConfirmationKey(agentKey), ([, key]) =>
    ToolsetsApi.getAgentToolConfirmation(key)
  );

  if (!data || !data.serviceAccount || data.confirmed) return null;

  const confirm = async () => {
    setSaving(true);
    try {
      const answer = await ToolsetsApi.confirmAgentTools(agentKey);
      await mutate(answer, { revalidate: false });
      revalidateSwrKey(agentsAwaitingConfirmationKey);
      toast.success(t('agentBuilder.agentToolsConfirmed'));
    } catch (err) {
      toastApiFailure(err, t('agentBuilder.agentToolsConfirmFailed'));
    } finally {
      setSaving(false);
    }
  };

  return (
    <Box px="4" py="3" style={{ flexShrink: 0, borderBottom: '1px solid var(--border-subtle)', background: 'var(--surface-raised)' }}>
      <Notice
        tone="warning"
        icon="group"
        action={
          isAdmin === true ? (
            <Button intent="secondary" size="sm" loading={saving} onClick={() => void confirm()}>
              {t('agentBuilder.agentToolsConfirmButton')}
            </Button>
          ) : null
        }
      >
        {isAdmin === true
          ? t('agentBuilder.agentToolsConfirmWaitingAdmin')
          : t('agentBuilder.agentToolsConfirmWaitingMember')}
      </Notice>
    </Box>
  );
}
