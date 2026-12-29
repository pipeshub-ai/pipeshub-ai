'use client';

import { Flex, Text } from '@radix-ui/themes';
import { Notice } from '@/app/components/ui/notice';
import type { WebSearchProviderAgentUsage } from '../types';

/** Why a provider cannot be deleted: the agents that search with it. */
export function ProviderInUse({ agents }: { agents: WebSearchProviderAgentUsage[] }) {
  return (
    <Notice
      tone="danger"
      title={`This provider is currently used by ${agents.length} ${agents.length === 1 ? 'agent' : 'agents'}:`}
    >
      <Flex direction="column" gap="2">
        <ul style={{ margin: 0, paddingInlineStart: 'var(--space-4)' }}>
          {agents.map((agent) => (
            <li key={agent._key}>
              <Text weight="medium">{agent.name}</Text>
              {agent.creatorName && ` (created by ${agent.creatorName})`}
            </li>
          ))}
        </ul>
        Please remove the web search configuration from these agents before deleting this provider.
      </Flex>
    </Notice>
  );
}
