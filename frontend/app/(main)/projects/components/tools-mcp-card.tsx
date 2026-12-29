'use client';

import React, { useCallback, useMemo, useState } from 'react';
import { Checkbox, Flex, Text, Tooltip } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { IconButton } from '@/app/components/ui/icon-button';
import { Badge } from '@/app/components/ui/badge';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { Fold } from '@/app/components/ui/fold';
import { ConnectorIcon, resolveConnectorType } from '@/app/components/ui/ConnectorIcon';
import { McpServerIcon } from '@/app/(main)/workspace/mcp-servers/components';
import { useToolCatalog } from '@/chat/hooks/use-project-scope-hydration';
import { isHiddenTool } from '@/chat/project-types';
import { bareToolFullName, type CatalogToolGroupRow } from '@/chat/tool-groups';
import { toolDisplayName } from '@/app/(main)/workspace/mcp-servers/tool-rules';
import { useFeatureFlagsStore, selectMcpEnabled } from '@/lib/store/feature-flags-store';
import { ListSkeleton } from '@/app/components/ui/list-skeleton';
import { Notice } from '@/app/components/ui/notice';

type ToolKind = 'read' | 'write' | 'destructive';

interface ToolGroupRow {
  key: string;
  label: string;
  /** Bare `fullName`s — the wire format `applyProjectScope` intersects against. */
  fullNames: string[];
  /** Display name per bare `fullName`. */
  toolLabels: Record<string, string>;
  toolDescriptions: Record<string, string>;
  toolKinds: Record<string, ToolKind>;
  icon: React.ReactNode;
}

/** "slack.send_message" → "Send message"; an MCP tool's own name when the catalog has one. */
export function toolLabel(bareFullName: string, fromCatalog: string | undefined): string {
  const raw = fromCatalog ?? (bareFullName.includes('.') ? bareFullName.slice(bareFullName.indexOf('.') + 1) : bareFullName);
  return toolDisplayName(raw);
}

function byBareName<T>(record: Record<string, T> | undefined): Record<string, T> {
  return Object.fromEntries(Object.entries(record ?? {}).map(([key, value]) => [bareToolFullName(key), value]));
}

function toCardRows(groups: CatalogToolGroupRow[], kind: 'toolset' | 'mcp'): ToolGroupRow[] {
  return groups.map((g) => ({
    key: `${kind}:${g.instanceId}`,
    label: g.label,
    fullNames: Array.from(new Set(g.fullNames.map(bareToolFullName))),
    toolLabels: Object.fromEntries(
      g.fullNames.map((key) => [bareToolFullName(key), toolLabel(bareToolFullName(key), g.toolLabels?.[key])])
    ),
    toolDescriptions: byBareName(g.toolDescriptions),
    toolKinds: byBareName(g.toolKinds),
    icon:
      kind === 'mcp' ? (
        <McpServerIcon instanceId={g.instanceId} typeId={g.typeId} name={g.label} />
      ) : (
        <ConnectorIcon type={resolveConnectorType(g.toolsetSlug || g.label)} size={16} />
      ),
  }));
}

const KIND_ORDER: Array<ToolKind | 'unknown'> = ['read', 'write', 'destructive', 'unknown'];

/**
 * `previous` with these tools (bare names) on or off. Every other entry stays as it is stored: a tool of the person's
 * own server has the server's id in front, and without it the entry could name somebody else's tool.
 */
function withTools(previous: string[], fullNames: string[], enabled: boolean): string[] {
  if (!enabled) return previous.filter((tool) => !fullNames.includes(bareToolFullName(tool)));
  const on = new Set(previous.map(bareToolFullName));
  return [...previous, ...fullNames.filter((fullName) => !on.has(fullName))];
}

/** A group's tools split by what they do to data — only when some of them are known. */
function toolSections(group: ToolGroupRow): Array<{ kind: ToolKind | 'unknown' | null; fullNames: string[] }> {
  const known = group.fullNames.some((fn) => group.toolKinds[fn] && group.toolKinds[fn] !== 'destructive');
  if (!known) return [{ kind: null, fullNames: group.fullNames }];
  return KIND_ORDER.map((kind) => ({
    kind,
    fullNames: group.fullNames.filter((fn) => (group.toolKinds[fn] ?? 'unknown') === kind),
  })).filter((section) => section.fullNames.length > 0);
}

interface ToolsMcpCardProps {
  selectedTools: string[];
  canEdit: boolean;
  /**
   * Receives an updater, not a list: clicks can outrun re-renders, so each
   * toggle applies to the parent's latest list rather than this render's.
   */
  onChange: (update: (previous: string[]) => string[]) => void;
}

/**
 * Project Tools & MCP picker over the same catalog the composer uses
 * (`useToolCatalog`). A tool ticked here is sent by its bare `fullName`; the
 * server puts the server's id in front when it is of the person's own server,
 * and an entry that came with one is sent back with it.
 */
export function ToolsMcpCard({ selectedTools, canEdit, onChange }: ToolsMcpCardProps) {
  const { t } = useTranslation();
  const mcpEnabled = useFeatureFlagsStore(selectMcpEnabled);
  const { data: catalog, error, isLoading, mutate } = useToolCatalog(mcpEnabled);
  const groups = useMemo<ToolGroupRow[]>(
    () => (catalog ? [...toCardRows(catalog.toolGroups, 'toolset'), ...toCardRows(catalog.mcpGroups, 'mcp')] : []),
    [catalog],
  );
  const loadError = Boolean(error) && !catalog;
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});

  // An entry of the person's own server has the server's id in front.
  const selectedSet = useMemo(() => new Set(selectedTools.map(bareToolFullName)), [selectedTools]);

  // Not the person's own, so nothing here can name them: listed so an editor can see and remove them.
  const hiddenTools = useMemo(() => selectedTools.filter(isHiddenTool), [selectedTools]);

  const groupCheckState = useCallback(
    (fullNames: string[]): boolean | 'indeterminate' => {
      const on = fullNames.filter((fn) => selectedSet.has(fn)).length;
      if (on === 0) return false;
      if (on === fullNames.length) return true;
      return 'indeterminate';
    },
    [selectedSet],
  );

  const toggleTool = useCallback(
    (fullName: string) => {
      onChange((previous) => withTools(previous, [fullName], !previous.some((tool) => bareToolFullName(tool) === fullName)));
    },
    [onChange],
  );

  const toggleGroup = useCallback(
    (fullNames: string[], enabled: boolean) => {
      onChange((previous) => withTools(previous, fullNames, enabled));
    },
    [onChange],
  );

  if (isLoading) return <ListSkeleton variant="menu-row" count={3} />;
  if (loadError) {
    return (
      <Notice
        tone="danger"
        role="alert"
        action={
          <Button intent="secondary" size="sm" onClick={() => void mutate()}>
            {t('common.retry')}
          </Button>
        }
      >
        {t('chat.projects.workspace.failedToLoad')}
      </Notice>
    );
  }
  if (groups.length === 0 && hiddenTools.length === 0) {
    return (
      <Text size="2" style={{ color: 'var(--text-secondary)' }}>
        {t('chat.projects.workspace.noToolsAvailable', {
          defaultValue: 'No authenticated actions or MCP servers to add yet.',
        })}
      </Text>
    );
  }

  return (
    <Flex direction="column" gap="1">
      <Text size="1" style={{ color: 'var(--text-secondary)', marginBottom: 'var(--space-1)' }}>
        {t('chat.projects.workspace.toolsSubtitle')}
      </Text>
      {groups.map((group) => {
        const checkState = groupCheckState(group.fullNames);
        const isExpanded = expanded[group.key] ?? false;
        return (
          <Flex key={group.key} direction="column" gap="1">
            <Flex
              align="center"
              gap="2"
              style={{
                padding: 'var(--space-2)',
                borderRadius: 'var(--radius-2)',
                background: 'var(--surface-raised)',
                cursor: canEdit ? 'pointer' : 'default',
              }}
              onClick={() => canEdit && toggleGroup(group.fullNames, checkState !== true)}
            >
              <span style={{ display: 'flex', alignItems: 'center', flexShrink: 0 }}>
                <Checkbox
                  size="1"
                  checked={checkState}
                  disabled={!canEdit}
                  onCheckedChange={(v) => toggleGroup(group.fullNames, v === true)}
                  onClick={(e) => e.stopPropagation()}
                />
              </span>
              {group.icon}
              <Text
                size="2"
                style={{
                  color: 'var(--text-primary)',
                  flex: 1,
                  minWidth: 0,
                  overflow: 'hidden',
                  textOverflow: 'ellipsis',
                  whiteSpace: 'nowrap',
                }}
                truncate
              >
                {group.label}
              </Text>
              <Text size="1" style={{ color: 'var(--text-secondary)', flexShrink: 0 }}>
                {group.fullNames.filter((fn) => selectedSet.has(fn)).length}/{group.fullNames.length}
              </Text>
              <IconButton
                aria-label={isExpanded ? t('common.collapse') : t('common.expand')}
                aria-expanded={isExpanded}
                onClick={(e) => {
                  e.stopPropagation();
                  setExpanded((prev) => ({ ...prev, [group.key]: !isExpanded }));
                }}
              >
                <MaterialIcon name={isExpanded ? 'expand_less' : 'expand_more'} size={16} color="var(--text-secondary)" />
              </IconButton>
            </Flex>
            <Fold open={isExpanded}>
              <Flex direction="column" gap="1">
                {toolSections(group).map((section) => (
                  <Flex key={section.kind ?? 'all'} direction="column" gap="1">
                    {section.kind && (
                      <Text
                        size="1"
                        weight="medium"
                        style={{ color: 'var(--text-secondary)', marginLeft: 'var(--space-5)', paddingTop: 'var(--space-1)' }}
                      >
                        {t(`chat.projects.workspace.toolKind.${section.kind}`)}
                      </Text>
                    )}
                    {section.fullNames.map((fullName) => {
                      const description = group.toolDescriptions[fullName];
                      const needsApproval = group.toolKinds[fullName] === 'destructive';
                      return (
                        <Flex
                          key={fullName}
                          align="start"
                          gap="2"
                          style={{
                            marginLeft: 'var(--space-5)',
                            padding: 'var(--space-1) var(--space-2)',
                            borderRadius: 'var(--radius-2)',
                            cursor: canEdit ? 'pointer' : 'default',
                          }}
                          onClick={() => canEdit && toggleTool(fullName)}
                        >
                          <span style={{ display: 'flex', alignItems: 'center', flexShrink: 0, paddingTop: 2 }}>
                            <Checkbox
                              size="1"
                              checked={selectedSet.has(fullName)}
                              disabled={!canEdit}
                              aria-label={group.toolLabels[fullName]}
                              onCheckedChange={() => toggleTool(fullName)}
                              onClick={(e) => e.stopPropagation()}
                            />
                          </span>
                          <Flex direction="column" style={{ minWidth: 0, flex: 1 }}>
                            <Flex align="center" gap="2" style={{ minWidth: 0 }}>
                              <Text size="2" title={fullName} style={{ color: 'var(--text-secondary)', minWidth: 0 }} truncate>
                                {group.toolLabels[fullName]}
                              </Text>
                              {needsApproval && (
                                <Tooltip content={t('chat.projects.workspace.toolNeedsApprovalHint')}>
                                  <Badge tone="warning" style={{ flexShrink: 0 }}>
                                    {t('chat.projects.workspace.toolNeedsApproval')}
                                  </Badge>
                                </Tooltip>
                              )}
                            </Flex>
                            {description && (
                              <Text
                                size="1"
                                style={{
                                  color: 'var(--text-secondary)',
                                  overflow: 'hidden',
                                  display: '-webkit-box',
                                  WebkitLineClamp: 2,
                                  WebkitBoxOrient: 'vertical',
                                }}
                              >
                                {description}
                              </Text>
                            )}
                          </Flex>
                        </Flex>
                      );
                    })}
                  </Flex>
                ))}
              </Flex>
            </Fold>
          </Flex>
        );
      })}
      {hiddenTools.map((tool) => (
        <Text key={tool} as="label" size="2" style={{ color: 'var(--text-secondary)', padding: 'var(--space-2)' }}>
          <Flex align="center" gap="2">
            <Checkbox size="1" checked disabled={!canEdit} onCheckedChange={() => toggleTool(tool)} />
            {t('chat.projects.workspace.toolUnavailable')}
          </Flex>
        </Text>
      ))}
    </Flex>
  );
}
