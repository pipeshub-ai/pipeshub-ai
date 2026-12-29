'use client';

import React, { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Flex, Popover, Separator, Text } from '@radix-ui/themes';
import { IconButton } from '@/app/components/ui/icon-button';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { FLOW_NODE_WELL } from '../flow-theme';

export interface FlowNodeTool {
  key: string;
  name: string;
  description?: string;
  /** Beside the name, such as "Not on the server". */
  mark?: React.ReactNode;
}

const toolTitle = (name: string): string => name.replace(/_/g, ' ');

const stop = (e: React.SyntheticEvent) => e.stopPropagation();

const ONE_LINE: React.CSSProperties = { overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' };

/** The "+" of a toolset or MCP server card: the tools it has that the agent does not use yet. */
export function AddToolsPopover({ tools, onAdd }: { tools: FlowNodeTool[]; onAdd: (key: string) => void }) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  useEffect(() => {
    if (tools.length === 0) setOpen(false);
  }, [tools.length]);
  if (tools.length === 0) return null;

  return (
    <Popover.Root open={open} onOpenChange={setOpen}>
      <Popover.Trigger>
        <IconButton
          intent="secondary"
          icon="add"
          type="button"
          aria-label={t('agentBuilder.addToolsAriaLabel')}
          aria-expanded={open}
          onClick={stop}
        />
      </Popover.Trigger>
      <Popover.Content
        side="bottom"
        align="end"
        sideOffset={4}
        collisionPadding={12}
        onClick={stop}
        style={{ padding: 0, width: 'min(260px, calc(100vw - 20px))', overflow: 'hidden' }}
      >
        <Text
          as="div"
          size="1"
          weight="medium"
          style={{ padding: 'var(--space-2) var(--space-3)', borderBottom: '1px solid var(--border-subtle)' }}
        >
          {t('agentBuilder.addToolsPopoverTitle')}
        </Text>
        <Box
          className="nowheel nodrag keep-scrollbar"
          onWheel={stop}
          style={{ maxHeight: 216, overflowY: 'auto', padding: 'var(--space-1)' }}
        >
          {tools.map((tool) => (
            <button
              key={tool.key}
              type="button"
              className="title-link hover-row"
              title={tool.description || toolTitle(tool.name)}
              onClick={(e) => {
                e.stopPropagation();
                onAdd(tool.key);
              }}
              onMouseDown={stop}
              style={{ display: 'block', width: '100%', padding: 'var(--space-1) var(--space-2)', borderRadius: 'var(--radius-2)' }}
            >
              <Text as="div" size="1" weight="medium" style={{ ...ONE_LINE, color: 'var(--text-primary)' }}>
                {toolTitle(tool.name)}
              </Text>
              {tool.description ? (
                <Text as="div" size="1" style={{ ...ONE_LINE, color: 'var(--text-secondary)' }}>
                  {tool.description}
                </Text>
              ) : null}
            </button>
          ))}
        </Box>
      </Popover.Content>
    </Popover.Root>
  );
}

/** The tools of a toolset or MCP server card; scrolls inside the card, so the canvas does not zoom under it. */
export function FlowNodeToolList({
  tools,
  readOnly,
  onRemove,
}: {
  tools: FlowNodeTool[];
  readOnly?: boolean;
  onRemove: (name: string) => void;
}) {
  const { t } = useTranslation();
  return (
    <Box
      className="nowheel nodrag keep-scrollbar"
      onWheel={stop}
      onPointerDown={stop}
      style={{
        maxHeight: 280,
        overflowY: 'auto',
        borderRadius: FLOW_NODE_WELL.radius,
        border: FLOW_NODE_WELL.border,
        background: FLOW_NODE_WELL.background,
      }}
    >
      {tools.map((tool, index) => (
        <Box key={tool.key}>
          {index > 0 ? <Separator size="4" /> : null}
          <Flex align="center" justify="between" gap="2" px="3" py="2">
            <Box style={{ minWidth: 0, flex: 1 }}>
              <Flex align="center" gap="2" wrap="wrap">
                <Text size="2" weight="medium" style={{ color: 'var(--agent-flow-text)', overflowWrap: 'anywhere' }}>
                  {toolTitle(tool.name)}
                </Text>
                {tool.mark}
              </Flex>
              {tool.description ? (
                <Text
                  size="1"
                  title={tool.description}
                  style={{
                    color: 'var(--agent-flow-text-muted)',
                    marginTop: 'var(--space-1)',
                    display: '-webkit-box',
                    WebkitLineClamp: 2,
                    WebkitBoxOrient: 'vertical',
                    overflow: 'hidden',
                  }}
                >
                  {tool.description}
                </Text>
              ) : null}
            </Box>
            {!readOnly ? (
              <IconButton
                intent="dangerGhost"
                icon="remove"
                type="button"
                aria-label={t('agentBuilder.removeToolAriaLabel', { name: tool.name })}
                onClick={(e) => {
                  e.stopPropagation();
                  onRemove(tool.name);
                }}
              />
            ) : null}
          </Flex>
        </Box>
      ))}
    </Box>
  );
}

/** What the tool list shows while the agent uses none of the tools. */
export function FlowNodeNoTools({ title, hint, problem }: { title: string; hint?: string; problem?: boolean }) {
  return (
    <Flex
      direction="column"
      align="center"
      gap="1"
      py="4"
      px="2"
      style={{
        textAlign: 'center',
        borderRadius: FLOW_NODE_WELL.radius,
        border: `1px dashed ${problem ? 'var(--red-8)' : 'var(--border-strong)'}`,
        background: FLOW_NODE_WELL.background,
      }}
    >
      <MaterialIcon name="handyman" size={24} color="var(--agent-flow-text-muted)" />
      <Text size="1" style={{ color: 'var(--agent-flow-text)' }}>
        {title}
      </Text>
      {hint ? (
        <Text size="1" style={{ color: 'var(--agent-flow-text-muted)' }}>
          {hint}
        </Text>
      ) : null}
    </Flex>
  );
}
