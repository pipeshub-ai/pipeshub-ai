'use client';

import React, { useState } from 'react';
import { Box, Flex, Text } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { Fold } from '@/app/components/ui/fold';
import { FLOW_NODE_PANEL_BG } from '../flow-theme';

const sectionStyle: React.CSSProperties = {
  display: 'flex',
  flexDirection: 'column',
  width: '100%',
  minWidth: 0,
  boxSizing: 'border-box',
  borderRadius: 'var(--radius-2)',
  border: '1px solid var(--agent-flow-node-border)',
  background: FLOW_NODE_PANEL_BG,
  boxShadow: '0 1px 0 var(--gray-a4)',
  overflow: 'visible',
  position: 'relative',
};

/** A titled section of the agent (core) card. */
export function Section({
  title,
  icon,
  titleId,
  aside,
  collapsible = false,
  children,
}: {
  title: string;
  icon: string;
  titleId?: string;
  /** Shown at the end of the title row, e.g. a compact control the title labels. */
  aside?: React.ReactNode;
  /**
   * Starts closed, its title row a button that opens it: for settings most agents leave alone, so the card stays
   * short. Never for a section holding a connection handle: a hidden handle would leave its edge nowhere.
   */
  collapsible?: boolean;
  children?: React.ReactNode;
}) {
  const [open, setOpen] = useState(!collapsible);
  const titleRowStyle: React.CSSProperties = {
    borderBottom: open ? '1px solid var(--agent-flow-node-border)' : '1px solid transparent',
    background: 'var(--agent-flow-section-header-bg)',
  };
  const iconBox = (
    <Box
      style={{
        width: 24,
        height: 24,
        borderRadius: 'var(--radius-1)',
        background: 'var(--gray-a2)',
        border: '1px solid var(--gray-6)',
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'center',
        flexShrink: 0,
      }}
    >
      <MaterialIcon name={icon} size={14} color="var(--agent-flow-text-muted)" />
    </Box>
  );
  const body = (
    <Box px="2" py="2" style={{ display: 'flex', flexDirection: 'column', gap: 8, position: 'relative' }}>
      {children}
    </Box>
  );
  if (collapsible) {
    return (
      <Box className="core-node-section" style={sectionStyle}>
        {/* `nodrag`: pressing the title opens the section instead of starting to move the card. */}
        <Flex asChild align="center" gap="2" px="2" py="1" className="nodrag core-node-section-toggle" style={titleRowStyle}>
          <button type="button" aria-expanded={open} onClick={() => setOpen((v) => !v)}>
            {iconBox}
            <Text id={titleId} size="1" weight="medium" style={{ color: 'var(--agent-flow-text)', lineHeight: '18px' }}>
              {title}
            </Text>
            <MaterialIcon
              name="expand_more"
              size={16}
              color="var(--agent-flow-text-muted)"
              className="agent-builder-section-chevron"
              style={{ marginLeft: 'auto', flexShrink: 0 }}
            />
          </button>
        </Flex>
        {/* Kept mounted: a closed section keeps its unsaved edits. */}
        <Fold open={open} keepMounted>
          {body}
        </Fold>
      </Box>
    );
  }
  return (
    <Box className="core-node-section" style={sectionStyle}>
      <Flex align="center" gap="2" px="2" py="1" style={titleRowStyle}>
        {iconBox}
        <Text id={titleId} size="1" weight="medium" style={{ color: 'var(--agent-flow-text)', lineHeight: '18px' }}>
          {title}
        </Text>
        {aside ? <Box style={{ marginLeft: 'auto', minWidth: 0 }}>{aside}</Box> : null}
      </Flex>
      {body}
    </Box>
  );
}
