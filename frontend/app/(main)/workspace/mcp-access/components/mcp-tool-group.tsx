'use client';

import React from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Flex, Switch, Text } from '@radix-ui/themes';
import { Card } from '@/app/components/ui/card';
import { Button } from '@/app/components/ui/button';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { Fold } from '@/app/components/ui/fold';
import type { ToolGroup } from '../tool-groups';

export interface McpToolGroupProps {
  group: ToolGroup;
  /** Tools of the group the policy lets the server offer. */
  offered: number;
  total: number;
  /** Every tool of the group that can be on is on. */
  allOn: boolean;
  /** No tool of the group can be switched (MCP off, or all of them held off by another setting). */
  switchDisabled: boolean;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onAllChange: (on: boolean) => void;
  children: React.ReactNode;
}

/** A section of related tools, with a count and a switch for all of them. */
export function McpToolGroup({
  group,
  offered,
  total,
  allOn,
  switchDisabled,
  open,
  onOpenChange,
  onAllChange,
  children,
}: McpToolGroupProps) {
  const { t } = useTranslation();
  const label = t(`workspace.mcpAccess.tools.groups.${group}.label`);
  const bodyId = `mcp-tool-group-${group}`;

  return (
    <Card surface="subtle" padding="none">
      <Flex align="center" gap="3" px="4" py="2">
        <Button
          intent="quiet"
          aria-expanded={open}
          aria-controls={bodyId}
          onClick={() => onOpenChange(!open)}
          style={{ flex: 1, minWidth: 0, justifyContent: 'flex-start', height: 'auto', padding: 'var(--space-2)', marginLeft: 'calc(-1 * var(--space-2))', textAlign: 'left' }}
        >
          <MaterialIcon name="chevron_right" size={18} color="var(--text-secondary)" className="disclosure-chevron" />
          <Flex direction="column" gap="1" style={{ minWidth: 0 }}>
            <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
              {label}
              <Text weight="regular" style={{ color: 'var(--text-secondary)' }}>
                {' · '}
                {t('workspace.mcpAccess.tools.groupCount', { offered, total })}
              </Text>
            </Text>
            <Text size="1" weight="regular" style={{ color: 'var(--text-secondary)', whiteSpace: 'normal' }}>
              {t(`workspace.mcpAccess.tools.groups.${group}.description`)}
            </Text>
          </Flex>
        </Button>
        <Switch
          size="1"
          checked={allOn}
          disabled={switchDisabled}
          onCheckedChange={onAllChange}
          aria-label={t('workspace.mcpAccess.tools.groupSwitch', { group: label })}
          style={{ flexShrink: 0, cursor: switchDisabled ? 'default' : 'pointer' }}
        />
      </Flex>
      <Fold open={open}>
        <Box id={bodyId} px="4">
          {children}
        </Box>
      </Fold>
    </Card>
  );
}
