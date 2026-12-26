'use client';

import React, { useEffect } from 'react';
import { Flex } from '@radix-ui/themes';

interface ChatInputExpansionPanelProps {
  /** Whether the panel is open */
  open: boolean;
  /** Called when the panel should close */
  onClose: () => void;
  /** Panel content */
  children: React.ReactNode;
  /** Optional header content (tabs, expand button) rendered above children */
  header?: React.ReactNode;
  /** Override the default panel height. Default: '380px' */
  height?: string;
  /** Override the minimum panel height. Default: none */
  minHeight?: string;
  /** Cap for a content-sized panel (`height="auto"`). Default: none */
  maxHeight?: string;
  /** Id of the panel, for the `aria-controls` of the control that opens it. */
  id?: string;
}

/**
 * Reusable inline expansion area for the chat input container.
 *
 * When open, renders its children inline within the parent flex layout.
 * The parent ChatInput container hides the textarea when this is open,
 * so the panel content replaces the input area while keeping the bottom
 * toolbar visible.
 *
 * Features:
 * - Renders inline (not floating/absolute)
 * - Closes on Escape key
 * - Reusable for different panel types (query mode, KB filter, etc.)
 */
export function ChatInputExpansionPanel({
  open,
  onClose,
  children,
  header,
  height = '380px',
  minHeight,
  maxHeight,
  id,
}: ChatInputExpansionPanelProps) {
  // Close on Escape
  useEffect(() => {
    if (!open) return;

    function handleEscape(e: KeyboardEvent) {
      // A menu or popover open inside the panel takes this Escape first, and Radix marks it handled.
      if (e.key !== 'Escape' || e.defaultPrevented) return;
      e.preventDefault();
      onClose();
    }

    document.addEventListener('keydown', handleEscape);
    return () => document.removeEventListener('keydown', handleEscape);
  }, [open, onClose]);

  if (!open) return null;

  return (
    <Flex
      id={id}
      data-chat-expansion-panel
      direction="column"
      gap="2"
      style={{
        height,
        minHeight,
        // A host page may cap it to the room it has (the embed's frame sets the variable).
        maxHeight: maxHeight ?? 'var(--chat-input-panel-max-height, none)',
        overflow: 'hidden',
      }}
    >
      {header}
      <Flex direction="column" style={{ flex: 1, minHeight: 0, overflow: 'hidden' }}>
        {children}
      </Flex>
    </Flex>
  );
}
