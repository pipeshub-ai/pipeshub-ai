import type React from 'react';

/** Marks the search dialog's rows (New chat, chats, search hits), which the arrow keys step through. */
export const CMDK_ROW_CLASS = 'cmdk-row';

/** The rows share one look: 36px for one line, filled on hover, ringed on keyboard focus. */
export const CMDK_ROW_CLASSES = `${CMDK_ROW_CLASS} hover-fill focus-ring-inset`;

export const cmdkRowStyle: React.CSSProperties = {
  margin: 0,
  border: 0,
  backgroundColor: 'transparent',
  color: 'inherit',
  font: 'inherit',
  display: 'flex',
  flexDirection: 'column',
  justifyContent: 'center',
  alignItems: 'stretch',
  gap: 'var(--space-1)',
  width: '100%',
  minWidth: 0,
  minHeight: 'calc(var(--space-6) + var(--space-1))',
  boxSizing: 'border-box',
  padding: 'var(--space-2) var(--space-3)',
  borderRadius: 'var(--radius-2)',
  cursor: 'pointer',
  textAlign: 'left',
  flexShrink: 0,
};

export const cmdkRowTitleStyle: React.CSSProperties = {
  color: 'var(--text-primary)',
  overflow: 'hidden',
  textOverflow: 'ellipsis',
  whiteSpace: 'nowrap',
};

export const cmdkRowSubtitleStyle: React.CSSProperties = {
  color: 'var(--text-secondary)',
  overflow: 'hidden',
  textOverflow: 'ellipsis',
  whiteSpace: 'nowrap',
};
