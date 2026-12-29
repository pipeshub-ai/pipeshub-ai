'use client';

import type React from 'react';

interface ResizeHandleProps {
  label: string;
  onPointerDown: (e: React.PointerEvent) => void;
  style?: React.CSSProperties;
}

/** The strip between two columns that is dragged to size them. */
export function ResizeHandle({ label, onPointerDown, style }: ResizeHandleProps) {
  return (
    <div
      role="separator"
      aria-orientation="vertical"
      aria-label={label}
      className="hover-fill"
      onPointerDown={onPointerDown}
      style={{ width: 6, flexShrink: 0, alignSelf: 'stretch', cursor: 'col-resize', touchAction: 'none', ...style }}
    />
  );
}
