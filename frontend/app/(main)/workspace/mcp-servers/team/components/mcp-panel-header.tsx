'use client';

import { Fragment } from 'react';
import { useTranslation } from 'react-i18next';
import { DropdownMenu, Flex, Text } from '@radix-ui/themes';
import { Badge } from '@/app/components/ui/badge';
import { IconButton } from '@/app/components/ui/icon-button';
import { IconTile } from '@/app/components/ui/icon-tile';
import { ConnectorIcon, resolveConnectorType } from '@/app/components/ui/ConnectorIcon';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { McpLogoImage } from '../../components/mcp-logo-image';
import { mcpStatusLook, type McpConnectionState } from '../../connection-state';
import type { McpMyServerEntry } from '../../types';

/** The edit panel's title: the server's icon (its uploaded `logo`, if any) and name, and how it is doing. */
export function McpPanelTitle({
  instance,
  state,
  logo,
}: {
  instance: McpMyServerEntry;
  state: McpConnectionState | 'disabled';
  logo?: string | null;
}) {
  const { t } = useTranslation();
  const look = state === 'disabled' ? { tone: 'neutral' as const, key: 'workspace.mcpServers.status.disabled' } : mcpStatusLook(state);
  return (
    <Flex align="center" gap="3" style={{ minWidth: 0 }}>
      <IconTile>
        {logo ? (
          <McpLogoImage src={logo} size={18} />
        ) : (
          <ConnectorIcon type={resolveConnectorType(instance.typeId || instance.name)} size={18} color="var(--text-secondary)" />
        )}
      </IconTile>
      <Flex direction="column" gap="1" style={{ minWidth: 0 }}>
        <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }} truncate>
          {instance.name}
        </Text>
        <Badge tone={look.tone} dot data-testid="mcp-panel-status" style={{ alignSelf: 'flex-start' }}>
          {t(look.key)}
        </Badge>
      </Flex>
    </Flex>
  );
}

export type McpMenuEntry =
  | {
      kind: 'item';
      id: string;
      icon: string;
      label: string;
      /** A second, quieter line saying what the action does. */
      description?: string;
      danger?: boolean;
      onSelect: () => void;
    }
  | { kind: 'info'; id: string; icon: string; label: string }
  | { kind: 'separator'; id: string };

/** "More actions" for the server. Drawn into `container` so it opens above the drawer. */
export function McpServerActionsMenu({ entries, container }: { entries: McpMenuEntry[]; container: HTMLElement | null }) {
  const { t } = useTranslation();
  if (entries.every((entry) => entry.kind !== 'item')) return null;
  return (
    <DropdownMenu.Root modal={false}>
      <DropdownMenu.Trigger>
        <IconButton size="md" icon="more_horiz" aria-label={t('workspace.mcpServers.configPanel.menu.label')} />
      </DropdownMenu.Trigger>
      {/* The drawer's host ignores the pointer, and a non-modal menu doesn't turn it back on. */}
      <DropdownMenu.Content align="end" container={container ?? undefined} style={{ minWidth: 260, pointerEvents: 'auto' }}>
        {entries.map((entry) => (
          <Fragment key={entry.id}>
            {entry.kind === 'separator' ? (
              <DropdownMenu.Separator />
            ) : entry.kind === 'info' ? (
              <DropdownMenu.Item disabled>
                <Flex align="center" gap="2">
                  <MaterialIcon name={entry.icon} size={16} color="var(--text-secondary)" />
                  <Text size="1" style={{ color: 'var(--text-secondary)' }}>
                    {entry.label}
                  </Text>
                </Flex>
              </DropdownMenu.Item>
            ) : (
              <DropdownMenu.Item
                color={entry.danger ? 'red' : undefined}
                onSelect={entry.onSelect}
                style={entry.description ? { height: 'auto', paddingTop: 6, paddingBottom: 6 } : undefined}
              >
                <Flex align="start" gap="2">
                  <MaterialIcon name={entry.icon} size={16} color={entry.danger ? 'var(--red-11)' : 'var(--text-secondary)'} />
                  <Flex direction="column">
                    <Text size="2">{entry.label}</Text>
                    {entry.description && (
                      <Text size="1" style={{ color: entry.danger ? 'var(--red-11)' : 'var(--text-secondary)' }}>
                        {entry.description}
                      </Text>
                    )}
                  </Flex>
                </Flex>
              </DropdownMenu.Item>
            )}
          </Fragment>
        ))}
      </DropdownMenu.Content>
    </DropdownMenu.Root>
  );
}
