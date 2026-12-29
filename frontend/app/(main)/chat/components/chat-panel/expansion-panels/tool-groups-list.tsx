'use client';

import React from 'react';
import { Link } from '@/lib/navigation';
import { Checkbox, Flex, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { Badge } from '@/app/components/ui/badge';
import { Fold } from '@/app/components/ui/fold';
import { IconButton } from '@/app/components/ui/icon-button';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { bareToolFullName } from '@/chat/tool-groups';
import { RESOURCE_ROW } from './connect-row';

/** A toolset or MCP server with the tools a chat may use from it. */
export interface ToolGroupRow {
  label: string;
  fullNames: string[];
  toolDescriptions?: Record<string, string>;
  /** Display name per `fullNames` entry, where the full name doesn't read as one (MCP, API actions). */
  toolLabels?: Record<string, string>;
  toolsetSlug: string;
  instanceId?: string;
  iconPath?: string;
  /** An MCP server's catalog type, which picks its logo. */
  typeId?: string;
}

/** Centers Radix checkbox with row icons/text (checkbox defaults sit high on the line box). */
const CHECKBOX_ALIGN: React.CSSProperties = {
  display: 'flex',
  alignItems: 'center',
  justifyContent: 'center',
  flexShrink: 0,
  lineHeight: 0,
};

export function humanizeUnderscores(value: string): string {
  return value.replace(/_/g, ' ');
}

/** The integration's name, from the tools' own prefix ("google_drive.list_files"). */
function groupSubtitle(group: ToolGroupRow): string {
  const fn = bareToolFullName(group.fullNames[0] ?? '');
  return fn.includes('.') ? humanizeUnderscores(fn.slice(0, fn.indexOf('.'))).trim() : '';
}

interface BrowseMoreRowProps {
  href: string;
  label: string;
  ariaLabel: string;
}

/** The link under the list to the settings page where more can be added. */
export function BrowseMoreRow({ href, label, ariaLabel }: BrowseMoreRowProps) {
  return (
    <Flex
      align="center"
      justify="between"
      gap="2"
      style={{ ...RESOURCE_ROW, padding: 'var(--space-2) var(--space-2) var(--space-2) var(--space-3)' }}
    >
      <Flex align="center" gap="2" style={{ minWidth: 0 }}>
        <MaterialIcon name="apps" size={18} color="var(--text-secondary)" />
        <Text size="2" weight="medium" style={{ color: 'var(--text-secondary)' }} truncate>
          {label}
        </Text>
      </Flex>
      <IconButton intent="secondary" asChild aria-label={ariaLabel}>
        <Link href={href}>
          <MaterialIcon name="open_in_new" size={16} />
        </Link>
      </IconButton>
    </Flex>
  );
}

interface ToolGroupsListProps<G extends ToolGroupRow> {
  groups: G[];
  /** Keeps the Actions and the MCP tab's open groups apart. */
  keyPrefix: string;
  expandedGroups: Record<string, boolean>;
  onToggleExpanded: (groupKey: string) => void;
  isToolOn: (fullName: string) => boolean;
  onToggleTool: (fullName: string) => void;
  onSetGroup: (fullNames: string[], enabled: boolean) => void;
  renderGroupIcon: (group: G) => React.ReactNode;
  /** `name` is the tool's full name without the instance prefix. */
  renderToolIcon: (name: string, group: G) => React.ReactNode;
  /** Small caption above the link row ("Configure more actions"). */
  footerCaption: string;
  browseMore: BrowseMoreRowProps;
  /** Rows after the groups: the ones still to connect, "Load more". */
  children?: React.ReactNode;
}

/** The Actions and MCP tabs' list: each group switches all its tools, and opens to switch them one by one. */
export function ToolGroupsList<G extends ToolGroupRow>({
  groups,
  keyPrefix,
  expandedGroups,
  onToggleExpanded,
  isToolOn,
  onToggleTool,
  onSetGroup,
  renderGroupIcon,
  renderToolIcon,
  footerCaption,
  browseMore,
  children,
}: ToolGroupsListProps<G>) {
  const { t } = useTranslation();
  return (
    <>
      {groups.map((group) => {
        const groupKey = `${keyPrefix}:${
          group.instanceId || `${group.toolsetSlug || 'toolset'}:${group.label}:${group.fullNames[0] ?? ''}`
        }`;
        const subtitle = groupSubtitle(group);
        const expanded = Boolean(expandedGroups[groupKey]);
        const on = group.fullNames.filter(isToolOn).length;

        return (
          <Flex key={groupKey} direction="column" gap="1">
            <Flex
              className="hover-fill"
              align="center"
              justify="between"
              gap="2"
              style={{ ...RESOURCE_ROW, padding: 'var(--space-2)', cursor: 'pointer' }}
              onClick={() => onToggleExpanded(groupKey)}
            >
              <Flex align="center" gap="2" style={{ flex: 1, minWidth: 0 }}>
                <div
                  onClick={(e) => e.stopPropagation()}
                  onKeyDown={(e) => e.stopPropagation()}
                  role="presentation"
                  style={CHECKBOX_ALIGN}
                >
                  <Checkbox
                    size="1"
                    aria-label={subtitle ? `${group.label}, ${subtitle}` : group.label}
                    checked={on === 0 ? false : on === group.fullNames.length || 'indeterminate'}
                    onCheckedChange={(v) => onSetGroup(group.fullNames, v === true)}
                  />
                </div>
                {renderGroupIcon(group)}
                <Flex align="center" gap="1" style={{ flex: 1, minWidth: 0, flexWrap: 'wrap' }}>
                  <Text size="2" weight="medium" style={{ color: 'var(--text-secondary)' }} truncate>
                    {group.label}
                  </Text>
                  {subtitle ? (
                    <>
                      <Text size="2" weight="medium" style={{ color: 'var(--text-secondary)' }}>
                        ·
                      </Text>
                      <Text size="2" weight="medium" style={{ color: 'var(--text-secondary)' }} truncate>
                        {subtitle}
                      </Text>
                    </>
                  ) : null}
                </Flex>
              </Flex>
              <Flex align="center" gap="1" style={{ flexShrink: 0 }}>
                <Badge>{t('chat.agentResources.actionsCount', { count: group.fullNames.length })}</Badge>
                <IconButton
                  type="button"
                  aria-expanded={expanded}
                  aria-label={expanded ? t('common.collapse') : t('common.expand')}
                  onClick={(e) => {
                    e.stopPropagation();
                    onToggleExpanded(groupKey);
                  }}
                >
                  <MaterialIcon
                    name="chevron_right"
                    size={18}
                    style={{
                      transform: expanded ? 'rotate(90deg)' : undefined,
                      transition: 'transform var(--motion-micro) var(--motion-ease)',
                    }}
                  />
                </IconButton>
              </Flex>
            </Flex>

            <Fold open={expanded}>
              <Flex direction="column" gap="1">
                {group.fullNames.map((fullName) => {
                  const name = bareToolFullName(fullName);
                  const label =
                    group.toolLabels?.[fullName] ?? (name.includes('.') ? name.slice(name.indexOf('.') + 1) : name);
                  return (
                    <Flex
                      key={fullName}
                      className="hover-fill"
                      align="center"
                      gap="2"
                      onClick={() => onToggleTool(fullName)}
                      style={{
                        ...RESOURCE_ROW,
                        marginLeft: 'var(--space-3)',
                        padding: 'var(--space-2) var(--space-3)',
                        cursor: 'pointer',
                      }}
                    >
                      <span style={CHECKBOX_ALIGN}>
                        <Checkbox
                          size="1"
                          aria-label={humanizeUnderscores(label)}
                          checked={isToolOn(fullName)}
                          onCheckedChange={() => onToggleTool(fullName)}
                          onClick={(e) => e.stopPropagation()}
                        />
                      </span>
                      {renderToolIcon(name, group)}
                      <Flex direction="column" gap="0" style={{ flex: 1, minWidth: 0 }}>
                        <Text size="2" weight="medium" style={{ color: 'var(--text-secondary)' }} truncate>
                          {humanizeUnderscores(label)}
                        </Text>
                        <Text size="1" style={{ color: 'var(--text-secondary)' }} truncate>
                          {name}
                        </Text>
                      </Flex>
                    </Flex>
                  );
                })}
              </Flex>
            </Fold>
          </Flex>
        );
      })}

      {children}

      <Flex direction="column" gap="2" style={{ marginTop: 'var(--space-1)' }}>
        <Text size="1" style={{ color: 'var(--text-secondary)' }}>
          {footerCaption}
        </Text>
        <BrowseMoreRow {...browseMore} />
      </Flex>
    </>
  );
}
