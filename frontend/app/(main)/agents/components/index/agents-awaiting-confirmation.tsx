'use client';

import useSWR from 'swr';
import { Flex, Text } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { useRouter } from 'next/navigation';
import { useTranslation } from 'react-i18next';
import { ToolsetsApi } from '@/app/(main)/toolsets/api';
import { agentsAwaitingConfirmationKey } from '@/app/(main)/agents/api';
import { selectRefreshedIsAdmin, useUserStore } from '@/lib/store/user-store';

/**
 * For an org admin: the service account agents whose tools no admin has confirmed yet, each a link to the agent,
 * where it is confirmed. Nothing for anyone else, or while none wait.
 */
export function AgentsAwaitingConfirmation() {
  const { t } = useTranslation();
  const router = useRouter();
  const isAdmin = useUserStore(selectRefreshedIsAdmin);
  const { data } = useSWR(isAdmin === true ? agentsAwaitingConfirmationKey : null, () =>
    ToolsetsApi.listAgentsAwaitingConfirmation()
  );
  if (!data || data.length === 0) return null;

  return (
    <Flex
      align="center"
      gap="2"
      wrap="wrap"
      style={{
        padding: 'var(--space-2) var(--space-4)',
        borderBottom: '1px solid var(--border-subtle)',
        background: 'var(--amber-2)',
        flexShrink: 0,
        // The list is not paged: bounded, so many waiting agents never squeeze out the agent list below.
        maxHeight: 'min(30vh, 160px)',
        overflowY: 'auto',
      }}
    >
      <Text size="1" style={{ color: 'var(--amber-11)' }}>
        {t('agents.index.awaitingConfirmation')}
      </Text>
      {data.map((agent) => (
        <Button
          intent="quiet"
          size="sm"
          key={agent.agentKey}
          onClick={() => router.push(`/agents/edit?agentKey=${encodeURIComponent(agent.agentKey)}`)}
        >
          {agent.name || agent.agentKey}
        </Button>
      ))}
    </Flex>
  );
}
