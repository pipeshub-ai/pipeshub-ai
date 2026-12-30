'use client';

import { useState } from 'react';
import useSWR from 'swr';
import { Box, Button, Callout, Flex } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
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
    <Box px="4" py="3" style={{ flexShrink: 0, borderBottom: '1px solid var(--olive-3)', background: 'var(--olive-1)' }}>
      <Callout.Root color="amber" variant="surface" size="1">
        <Callout.Icon>
          <MaterialIcon name="group" size={18} />
        </Callout.Icon>
        <Flex align="start" justify="between" gap="3" wrap="wrap">
          <Callout.Text style={{ flex: 1, minWidth: 0 }}>
            {isAdmin === true
              ? t('agentBuilder.agentToolsConfirmWaitingAdmin')
              : t('agentBuilder.agentToolsConfirmWaitingMember')}
          </Callout.Text>
          {isAdmin === true ? (
            <Button size="1" variant="soft" color="amber" loading={saving} onClick={() => void confirm()}>
              {t('agentBuilder.agentToolsConfirmButton')}
            </Button>
          ) : null}
        </Flex>
      </Callout.Root>
    </Box>
  );
}
