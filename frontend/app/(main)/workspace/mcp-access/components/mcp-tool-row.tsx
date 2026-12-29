'use client';

import React, { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Code, Flex, Grid, Switch, Table, Text } from '@radix-ui/themes';
import { IconButton } from '@/app/components/ui/icon-button';
import { Card } from '@/app/components/ui/card';
import { Button } from '@/app/components/ui/button';
import { Badge } from '@/app/components/ui/badge';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { Fold } from '@/app/components/ui/fold';
import type { McpAccessTool } from '../api';
import { kindOf, type BlockReason } from '../tool-groups';

const KIND_BADGE = {
  read: { key: 'workspace.mcpAccess.tools.kinds.readOnly', tone: 'neutral' },
  write: { key: 'workspace.mcpAccess.tools.writes', tone: 'warning' },
  change: { key: 'workspace.mcpAccess.tools.kinds.changes', tone: 'danger' },
} as const;

function DetailBox({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <Card padding="sm">
      <Flex direction="column" gap="2">
        <Text size="1" weight="medium" style={{ color: 'var(--text-secondary)' }}>
          {title}
        </Text>
        {children}
      </Flex>
    </Card>
  );
}

export interface McpToolRowProps {
  tool: McpAccessTool;
  /** The admin-facing description, when this build has one. */
  summary?: string;
  /** When the server offers the tool. */
  availability: string;
  checked: boolean;
  blocked?: BlockReason;
  disabled: boolean;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onCheckedChange: (on: boolean) => void;
}

/** One tool: what it is and its switch, and when opened what it needs and takes. */
export function McpToolRow({
  tool,
  summary,
  availability,
  checked,
  blocked,
  disabled,
  open,
  onOpenChange,
  onCheckedChange,
}: McpToolRowProps) {
  const { t } = useTranslation();
  const [showModelText, setShowModelText] = useState(false);
  const kind = KIND_BADGE[kindOf(tool)];
  const args = tool.arguments ?? [];
  const scopes = tool.scopes ?? [];
  const detailsId = `mcp-tool-${tool.name}`;
  const hasDetails = tool.description !== undefined;

  return (
    <Box style={{ borderTop: '1px solid var(--border-subtle)' }}>
      <Flex align="center" gap="3" style={{ padding: 'var(--space-2) 0', minHeight: 40 }}>
        {/* Outside the title's wrapping line, so a long title never leaves it on a line of its own. */}
        {hasDetails && (
          <IconButton
            aria-expanded={open}
            aria-controls={detailsId}
            aria-label={t(open ? 'workspace.mcpAccess.tools.hideDetails' : 'workspace.mcpAccess.tools.showDetails', { tool: tool.title })}
            onClick={() => onOpenChange(!open)}
            style={{ alignSelf: 'flex-start' }}
          >
            <MaterialIcon name="chevron_right" size={18} color="var(--text-secondary)" className="disclosure-chevron" />
          </IconButton>
        )}
        <Box style={{ flex: 1, minWidth: 0 }}>
          <Flex align="center" gap="2" wrap="wrap">
            <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
              {tool.title}
            </Text>
            {tool.title !== tool.name && (
              <Code size="1" color="gray" variant="soft" style={{ wordBreak: 'break-all' }}>
                {tool.name}
              </Code>
            )}
            <Badge tone={kind.tone}>{t(kind.key)}</Badge>
            {tool.hints?.openWorld && (
              <Badge tone="info">
                {t('workspace.mcpAccess.tools.kinds.openWorld')}
              </Badge>
            )}
          </Flex>
          {summary && (
            <Text
              size="1"
              style={{
                color: 'var(--text-secondary)',
                display: 'block',
                marginTop: 2,
                wordBreak: 'break-word',
              }}
            >
              {summary}
            </Text>
          )}
          {/* With MCP access off every row would say so; the switch above already does. */}
          {blocked && blocked !== 'mcpOff' && (
            <Text size="1" style={{ color: 'var(--amber-11)', display: 'block', marginTop: 2 }}>
              {t(`workspace.mcpAccess.tools.blocked.${blocked}`)}
            </Text>
          )}
        </Box>
        <Switch
          size="1"
          checked={checked}
          disabled={disabled}
          onCheckedChange={onCheckedChange}
          aria-label={tool.title}
          style={{ flexShrink: 0, cursor: disabled ? 'default' : 'pointer' }}
        />
      </Flex>

      <Fold open={hasDetails && open}>
        <Flex id={detailsId} direction="column" gap="3" pb="4" pl={{ initial: '0', sm: '6' }}>
          <Grid columns={{ initial: '1', sm: '2' }} gap="3">
            <DetailBox title={t('workspace.mcpAccess.tools.details.scopes')}>
              {scopes.length ? (
                <Flex gap="1" wrap="wrap">
                  {scopes.map((scope) => (
                    <Code key={scope} size="1" variant="soft" color="gray">
                      {scope}
                    </Code>
                  ))}
                </Flex>
              ) : (
                <Text size="1" style={{ color: 'var(--text-secondary)' }}>
                  {t('workspace.mcpAccess.tools.details.noScopes')}
                </Text>
              )}
            </DetailBox>
            <DetailBox title={t('workspace.mcpAccess.tools.details.availability')}>
              <Text size="1" style={{ color: 'var(--text-primary)' }}>
                {availability}
              </Text>
            </DetailBox>
          </Grid>

          <Flex direction="column" gap="2">
            <Text size="1" weight="medium" style={{ color: 'var(--text-primary)' }}>
              {t('workspace.mcpAccess.tools.details.arguments', { n: args.length })}
            </Text>
            {args.length === 0 ? (
              <Text size="1" style={{ color: 'var(--text-secondary)' }}>
                {t('workspace.mcpAccess.tools.details.noArguments')}
              </Text>
            ) : (
              <Box style={{ overflowX: 'auto', border: '1px solid var(--border-default)', borderRadius: 'var(--radius-2)' }}>
                <Table.Root size="1" style={{ minWidth: 520 }}>
                  <Table.Header>
                    <Table.Row>
                      <Table.ColumnHeaderCell>{t('workspace.mcpAccess.tools.details.columns.name')}</Table.ColumnHeaderCell>
                      <Table.ColumnHeaderCell>{t('workspace.mcpAccess.tools.details.columns.type')}</Table.ColumnHeaderCell>
                      <Table.ColumnHeaderCell>{t('workspace.mcpAccess.tools.details.columns.description')}</Table.ColumnHeaderCell>
                    </Table.Row>
                  </Table.Header>
                  <Table.Body>
                    {args.map((arg) => (
                      <Table.Row key={arg.name}>
                        <Table.RowHeaderCell style={{ whiteSpace: 'nowrap' }}>
                          <Code size="1" variant="ghost">
                            {arg.name}
                          </Code>
                          {arg.required && (
                            <Text size="1" weight="medium" style={{ color: 'var(--red-11)', marginLeft: 6 }}>
                              {t('workspace.mcpAccess.tools.details.required')}
                            </Text>
                          )}
                        </Table.RowHeaderCell>
                        <Table.Cell style={{ whiteSpace: 'nowrap' }}>
                          <Code size="1" variant="ghost" color="gray">
                            {arg.type}
                          </Code>
                        </Table.Cell>
                        <Table.Cell>
                          <Text size="1" style={{ color: 'var(--text-primary)' }}>
                            {arg.description ?? '—'}
                          </Text>
                          {arg.values?.length ? (
                            <Text size="1" style={{ display: 'block', marginTop: 2, color: 'var(--text-secondary)' }}>
                              {t('workspace.mcpAccess.tools.details.oneOf', { values: arg.values.join(' · ') })}
                            </Text>
                          ) : null}
                        </Table.Cell>
                      </Table.Row>
                    ))}
                  </Table.Body>
                </Table.Root>
              </Box>
            )}
          </Flex>

          <Flex direction="column" gap="2" align="start">
            <Button
              intent="secondary"
              size="sm"
              icon="smart_toy"
              aria-expanded={showModelText}
              onClick={() => setShowModelText((shown) => !shown)}
            >
              {t(showModelText ? 'workspace.mcpAccess.tools.details.hideModelText' : 'workspace.mcpAccess.tools.details.modelText')}
            </Button>
            <Fold open={showModelText} style={{ width: '100%' }}>
              <Flex direction="column" gap="1">
                <Text size="1" style={{ color: 'var(--text-secondary)' }}>
                  {t('workspace.mcpAccess.tools.details.modelTextHint')}
                </Text>
                <Box
                  asChild
                  style={{
                    margin: 0,
                    padding: 'var(--space-3)',
                    borderRadius: 'var(--radius-2)',
                    background: 'var(--surface-subtle)',
                    border: '1px solid var(--border-default)',
                    fontFamily: 'var(--code-font-family)',
                    fontSize: 'var(--font-size-1)',
                    lineHeight: '18px',
                    whiteSpace: 'pre-wrap',
                    wordBreak: 'break-word',
                    color: 'var(--text-primary)',
                    // Some tools tell the model several thousand characters; the row stays readable.
                    maxHeight: 360,
                    overflowY: 'auto',
                  }}
                >
                  <pre tabIndex={0}>{tool.description}</pre>
                </Box>
              </Flex>
            </Fold>
          </Flex>
        </Flex>
      </Fold>
    </Box>
  );
}
