'use client';

import useSWR from 'swr';
import { useTranslation } from 'react-i18next';
import { Flex, Grid, Text } from '@radix-ui/themes';
import { Card } from '@/app/components/ui/card';
import { SWR_NS, SWR_POLICY } from '@/lib/api/swr-cache';
import { McpServersApi } from '../api';
import type { McpPopularServer, McpServerTemplate } from '../types';
import { McpServerIcon } from './mcp-server-icon';

interface McpPopularRowProps {
  /** The catalog entries this person may add; a popular server opens its entry. */
  catalog: McpServerTemplate[];
  onOpen: (template: McpServerTemplate) => void;
}

const NO_SERVERS: McpPopularServer[] = [];

/** The organization's servers most people signed in to. Shows nothing until there are some. */
export function McpPopularRow({ catalog, onOpen }: McpPopularRowProps) {
  const { t } = useTranslation();
  // Shared by key, so the row coming back after a search or a category doesn't ask again.
  // Only a hint: when it can't load, the row stays hidden and the catalog below still works.
  const { data: servers = NO_SERVERS } = useSWR(
    [SWR_NS.mcpPopular] as const,
    () => McpServersApi.getPopular(),
    SWR_POLICY.list60s
  );

  const byType = new Map(catalog.map((tpl) => [tpl.typeId, tpl]));
  const shown = servers.filter((s) => s.typeId && byType.has(s.typeId));
  if (shown.length === 0) return null;

  return (
    <Flex direction="column" gap="2" data-testid="mcp-popular">
      <Flex align="baseline" gap="2" wrap="wrap">
        <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
          {t('workspace.mcpServers.discover.popularTitle')}
        </Text>
        <Text size="1" style={{ color: 'var(--text-secondary)' }}>
          {t('workspace.mcpServers.discover.popularHint')}
        </Text>
      </Flex>
      <Grid gap="2" style={{ gridTemplateColumns: 'repeat(auto-fill, minmax(min(200px, 100%), 1fr))' }}>
        {shown.map((s) => (
          <Card
            key={s.instanceId}
            padding="sm"
            onPress={() => onOpen(byType.get(s.typeId!)!)}
            style={{ display: 'flex', alignItems: 'center', gap: 'var(--space-2)' }}
          >
            <McpServerIcon typeId={s.typeId ?? undefined} name={s.name} size={20} color="var(--text-secondary)" />
            <Flex direction="column" style={{ minWidth: 0 }}>
              <Text size="2" weight="medium" truncate style={{ color: 'var(--text-primary)' }}>
                {s.name}
              </Text>
              <Text size="1" style={{ color: 'var(--text-secondary)' }}>
                {t('workspace.mcpServers.discover.peopleUse', { count: s.people })}
              </Text>
            </Flex>
          </Card>
        ))}
      </Grid>
    </Flex>
  );
}
