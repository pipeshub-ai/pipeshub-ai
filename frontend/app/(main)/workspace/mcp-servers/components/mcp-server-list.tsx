'use client';

import { useMemo, useState, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Flex, Text } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { Badge } from '@/app/components/ui/badge';
import { Card } from '@/app/components/ui/card';
import { IconTile } from '@/app/components/ui/icon-tile';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { SegmentedTabs } from '@/app/components/ui/segmented-tabs';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { asArray } from '@/lib/utils/safe';
import { CatalogToolbar } from '@/app/(main)/workspace/components/catalog-card';
import { McpInstanceBadges } from '@/config';
import {
  McpStatusBadge,
  mcpConnectionState,
  mcpFixAction,
  mcpStatusGroup,
  usesSharedCredential,
  type McpStatusGroup,
} from '../connection-state';
import { MCP_AUTH_MODE_LABEL_KEYS, isPersonalMcpInstance, type McpMyServerEntry, type McpServerTemplate } from '../types';
import { McpDisabledBadge, isMcpInstanceDisabled } from './mcp-stdio-policy';
import { McpServerIcon } from './mcp-server-icon';
import { appLocale } from '@/lib/utils/app-locale';

type Filter = 'all' | McpStatusGroup;
const FILTERS: Filter[] = ['all', 'ready', 'action', 'unavailable'];
const FILTER_LABEL_KEYS: Record<Filter, string> = {
  all: 'workspace.mcpServers.personal.tabs.all',
  ready: 'workspace.mcpServers.personal.tabs.connected',
  action: 'workspace.mcpServers.filters.needsAction',
  unavailable: 'workspace.mcpServers.filters.unavailable',
};
const GROUP_ORDER: Record<McpStatusGroup, number> = { action: 0, unavailable: 1, ready: 2 };

interface McpServerListProps {
  /** Shown at the end of the filter row; it stays while its query matches nothing. */
  search: ReactNode;
  instances: McpMyServerEntry[];
  /** The catalog, to name the service a server was made from. */
  templates: McpServerTemplate[];
  /** Status as an administrator sees it: a missing shared credential is theirs to add. */
  isAdmin: boolean;
  busyInstanceId: string | null;
  onOpen: (instance: McpMyServerEntry) => void;
  onConnect: (instance: McpMyServerEntry) => void;
  onReconnect: (instance: McpMyServerEntry) => void;
  /** Absent where this person can't change the server's settings. */
  onEdit?: (instance: McpMyServerEntry) => void;
}

/** Every server, one row each, with how it is doing and the one button that fixes it. Servers
 * that need something come first. */
export function McpServerList({ search, instances, templates, isAdmin, busyInstanceId, onOpen, onConnect, onReconnect, onEdit }: McpServerListProps) {
  const { t } = useTranslation();
  const [filter, setFilter] = useState<Filter>('all');

  const rows = useMemo(
    () =>
      instances
        .map((instance) => {
          const state = isMcpInstanceDisabled(instance) ? ('disabled' as const) : mcpConnectionState(instance, { isAdmin });
          return { instance, state, group: mcpStatusGroup(state) };
        })
        .sort(
          (a, b) =>
            GROUP_ORDER[a.group] - GROUP_ORDER[b.group] ||
            a.instance.name.localeCompare(b.instance.name, undefined, { sensitivity: 'base' })
        ),
    [instances, isAdmin]
  );
  const counts: Record<Filter, number> = { all: rows.length, ready: 0, action: 0, unavailable: 0 };
  rows.forEach((row) => counts[row.group]++);
  const shown = filter === 'all' ? rows : rows.filter((row) => row.group === filter);

  return (
    <Flex direction="column" gap="3" style={{ width: '100%' }}>
      <CatalogToolbar
        tabs={
          <SegmentedTabs
            value={filter}
            onValueChange={(next) => setFilter(next as Filter)}
            aria-label={t('workspace.mcpServers.filters.label')}
            items={FILTERS.map((id) => ({ value: id, label: `${t(FILTER_LABEL_KEYS[id])} (${counts[id]})` }))}
            style={{ minWidth: 'max-content' }}
          />
        }
        search={search}
      />
      <Card padding="none" className="enter-fade" style={{ overflow: 'hidden' }}>
        {shown.length === 0 ? (
          <Text as="p" size="2" align="center" style={{ color: 'var(--text-secondary)', padding: 'var(--space-5)' }}>
            {t(rows.length === 0 ? 'workspace.mcpServers.noResults' : 'workspace.mcpServers.personal.noneInTab')}
          </Text>
        ) : (
          shown.map(({ instance, state }, index) => (
            <McpServerRow
              key={instance._id}
              instance={instance}
              template={templates.find((tpl) => tpl.typeId === instance.typeId) ?? null}
              state={state}
              isBusy={busyInstanceId === instance._id}
              isLast={index === shown.length - 1}
              onOpen={() => onOpen(instance)}
              onConnect={() => onConnect(instance)}
              onReconnect={() => onReconnect(instance)}
              onEdit={onEdit ? () => onEdit(instance) : undefined}
            />
          ))
        )}
      </Card>
    </Flex>
  );
}

function McpServerRow({
  instance,
  template,
  state,
  isBusy,
  isLast,
  onOpen,
  onConnect,
  onReconnect,
  onEdit,
}: {
  instance: McpMyServerEntry;
  template: McpServerTemplate | null;
  state: ReturnType<typeof mcpConnectionState> | 'disabled';
  isBusy: boolean;
  isLast: boolean;
  onOpen: () => void;
  onConnect: () => void;
  onReconnect: () => void;
  onEdit?: () => void;
}) {
  const { t } = useTranslation();
  const isMobile = useIsMobile();

  const toolCount = asArray(instance.tools).length;
  const details = [
    template?.displayName ?? (instance.isCustom ? t('workspace.mcpServers.custom') : null),
    t(MCP_AUTH_MODE_LABEL_KEYS[instance.authMode]),
    usesSharedCredential(instance) ? t('workspace.mcpServers.sharedAuth') : null,
    toolCount > 0 ? t('workspace.mcpServers.toolsCount', { count: toolCount }) : null,
  ].filter(Boolean);

  const fix = mcpFixAction(state);
  const fixButton =
    fix && (fix !== 'edit' || onEdit) ? (
      <Button
        intent="secondary"
        size="sm"
        loading={isBusy}
        onClick={(e) => {
          e.stopPropagation();
          if (fix === 'connect') onConnect();
          else if (fix === 'reconnect') onReconnect();
          else onEdit?.();
        }}
      >
        {t(fix === 'connect' ? 'workspace.mcpServers.cta.connect' : fix === 'reconnect' ? 'workspace.mcpServers.cta.reconnect' : 'workspace.mcpServers.configPanel.editServer')}
      </Button>
    ) : null;

  const status = state === 'disabled' ? <McpDisabledBadge instance={instance} /> : <McpStatusBadge state={state} />;

  return (
    // The whole row opens the server for a pointer; the name is the link a keyboard or screen
    // reader uses, so the fix button is never nested inside another control.
    <Flex
      data-testid="mcp-server-row"
      onClick={onOpen}
      className="hover-row"
      align={isMobile ? 'start' : 'center'}
      gap="3"
      style={{
        padding: 'var(--space-3) var(--space-4)',
        borderBottom: isLast ? 'none' : '1px solid var(--border-subtle)',
      }}
    >
      <IconTile>
        <McpServerIcon instanceId={instance._id} typeId={instance.typeId} name={instance.name} size={18} />
      </IconTile>

      <Flex direction="column" gap="1" style={{ flex: 1, minWidth: 0 }}>
        <Flex align="center" gap="2" style={{ minWidth: 0 }}>
          <button
            type="button"
            role="link"
            onClick={(e) => {
              e.stopPropagation();
              onOpen();
            }}
            className="title-link"
          >
            <Text as="span" size="2" weight="medium" truncate style={{ color: 'var(--text-primary)', display: 'block' }}>
              {instance.name}
            </Text>
          </button>
          {isPersonalMcpInstance(instance) && (
            <Badge style={{ flexShrink: 0 }}>{t('workspace.mcpServers.personal.yours')}</Badge>
          )}
          <McpInstanceBadges instance={instance} />
        </Flex>
        <Text
          size="1"
          truncate
          title={
            instance.toolsCachedAt
              ? t('workspace.mcpServers.toolsCachedAt', { time: new Date(instance.toolsCachedAt).toLocaleString(appLocale()) })
              : undefined
          }
          style={{ color: 'var(--text-secondary)' }}
        >
          {details.join(' · ')}
        </Text>
        {instance.toolsError && (state === 'slow' || mcpStatusGroup(state) === 'unavailable') && (
          // The badge says it failed; the reason beside it is plain text, whole on two lines in most cases.
          <Text
            size="1"
            title={instance.toolsError}
            style={{
              color: 'var(--text-secondary)',
              display: '-webkit-box',
              WebkitLineClamp: 2,
              WebkitBoxOrient: 'vertical',
              overflow: 'hidden',
              overflowWrap: 'anywhere',
              maxWidth: '72ch',
            }}
          >
            {instance.toolsError}
          </Text>
        )}
        {isMobile && (
          <Flex direction="column" align="start" gap="2" style={{ marginTop: 'var(--space-1)' }}>
            {status}
            {fixButton}
          </Flex>
        )}
      </Flex>

      {!isMobile && (
        <>
          <Box style={{ width: 200, flexShrink: 0 }}>{status}</Box>
          <Flex justify="end" style={{ width: 132, flexShrink: 0 }}>
            {fixButton}
          </Flex>
        </>
      )}
      <MaterialIcon name="chevron_right" size={20} color="var(--text-secondary)" style={{ flexShrink: 0, alignSelf: 'center' }} />
    </Flex>
  );
}
