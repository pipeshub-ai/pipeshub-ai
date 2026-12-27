'use client';

import React, { createContext, useContext } from 'react';
import { useTranslation } from 'react-i18next';
import { Box, IconButton } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { useCanHover } from '@/lib/hooks/use-can-hover';
import { ICON_SIZE_DEFAULT } from '@/app/components/sidebar';
import { normalizePaletteLabel } from '../display-utils';

export function applyDragData(event: React.DragEvent, entries: Record<string, string>) {
  event.dataTransfer.effectAllowed = 'move';
  Object.entries(entries).forEach(([k, v]) => {
    if (v != null) event.dataTransfer.setData(k, v);
  });
}

/** Adds a palette row's drag payload to the canvas; set by the builder so rows work without drag. */
export const PaletteTapAddContext = createContext<((data: Record<string, string>) => void) | null>(null);

/** Tap handler for a row with this drag payload, or undefined when the row cannot be added. */
export function usePaletteTapAdd(data: Record<string, string> | undefined, disabled = false): (() => void) | undefined {
  const add = useContext(PaletteTapAddContext);
  return add && data && !disabled ? () => add(data) : undefined;
}

/**
 * "+" that adds the row to the canvas. Always shown on touch screens and phones, where HTML5 drag does not start;
 * with a mouse it shows on the row's hover and on keyboard focus, so a person who never thinks to drag still finds
 * a way to add, and a keyboard user has one at all.
 */
export function TapAddButton({ onTap }: { onTap?: () => void }) {
  return onTap ? <TapAddIconButton onTap={onTap} /> : null;
}

function TapAddIconButton({ onTap }: { onTap: () => void }) {
  const { t } = useTranslation();
  const canHover = useCanHover();
  const isMobile = useIsMobile();
  const revealOnHover = canHover && !isMobile;
  return (
    <IconButton
      type="button"
      size="1"
      variant="soft"
      className={revealOnHover ? 'touch-hit palette-add-hover' : 'touch-hit'}
      title={revealOnHover ? t('agentBuilder.addToCanvas') : undefined}
      aria-label={t('agentBuilder.addToCanvas')}
      onPointerDown={(e) => e.stopPropagation()}
      onClick={(e) => {
        e.stopPropagation();
        onTap();
      }}
      style={{ flexShrink: 0 }}
    >
      <MaterialIcon name="add" size={18} />
    </IconButton>
  );
}

/**
 * How far a palette row that can't be added fades. Its name still says what it is, so it stays readable: at 0.55
 * the name fell to 3.7:1 in light, under WCAG AA's 4.5:1 (axe on the UX captures, QAFINAL-FU-AXE); 0.7 keeps it
 * above 5.5:1 in both themes and still reads as unavailable beside the not-allowed cursor.
 */
export const PALETTE_ROW_DISABLED_OPACITY = 0.7;

export function DraggableRow({
  children,
  disabled,
  data,
  onBlocked,
  comfortable = false,
  title,
  mb,
  attrs,
  onTap,
}: {
  children: React.ReactNode;
  disabled?: boolean;
  data: Record<string, string>;
  onBlocked?: () => void;
  /** Main palette items (models, knowledge, connectors): a little less side padding, for their larger icons. */
  comfortable?: boolean;
  title?: string;
  mb?: React.ComponentProps<typeof Box>['mb'];
  attrs?: Record<`data-${string}`, string>;
  /** Adds the row without dragging; defaults to the palette's tap-to-add. */
  onTap?: () => void;
}) {
  const paletteTap = usePaletteTapAdd(data, disabled);
  return (
    <Box
      {...attrs}
      aria-disabled={disabled || undefined}
      draggable={!disabled}
      // Browsers send no dragstart for a row that can't be dragged, so pressing it is what says why.
      onPointerDown={disabled ? () => onBlocked?.() : undefined}
      onDragStart={(e) => {
        if (disabled) {
          e.preventDefault();
          onBlocked?.();
          return;
        }
        applyDragData(e, data);
      }}
      title={title}
      mb={mb}
      style={{
        display: 'flex',
        alignItems: 'center',
        width: '100%',
        minWidth: 0,
        // `.agent-builder-draggable-row` sets the height: 36px, and a 44px touch target on mobile. Every row in
        // the palette is the same flat row; a card behind some of them made one list look like two.
        // 5px + the 1px border on the right: the 24px "+" sits 6px from the right, as from the top and bottom.
        padding: comfortable ? '0 5px 0 10px' : '0 5px 0 12px',
        boxSizing: 'border-box',
        gap: 8,
        cursor: disabled ? 'not-allowed' : 'grab',
        opacity: disabled ? PALETTE_ROW_DISABLED_OPACITY : 1,
        borderRadius: 'var(--radius-2)',
        border: '1px solid transparent',
        backgroundColor: 'transparent',
      }}
      className={
        disabled
          ? 'agent-builder-draggable-row agent-builder-draggable-row--disabled'
          : 'agent-builder-draggable-row'
      }
    >
      {children}
      <TapAddButton onTap={disabled ? undefined : (onTap ?? paletteTap)} />
    </Box>
  );
}

/** One tool under a toolset or MCP server in the palette. */
export function SidebarToolDragRow({
  name,
  description,
  data,
  disabled,
  onBlocked,
  mb,
  note,
  attrs,
}: {
  name: string;
  description?: string;
  data: Record<string, string>;
  disabled?: boolean;
  onBlocked?: () => void;
  mb?: React.ComponentProps<typeof Box>['mb'];
  /** A line under the name, e.g. an MCP tool's approval state. */
  note?: React.ReactNode;
  attrs?: Record<`data-${string}`, string>;
}) {
  return (
    <DraggableRow
      data={data}
      disabled={disabled}
      onBlocked={onBlocked}
      title={description || undefined}
      mb={mb}
      attrs={attrs}
    >
      <MaterialIcon name="build" size={ICON_SIZE_DEFAULT} color="var(--slate-11)" style={{ flexShrink: 0, lineHeight: 0 }} />
      <span
        style={{
          flex: 1,
          minWidth: 0,
          fontSize: 14,
          color: 'var(--slate-11)',
          whiteSpace: 'normal',
          overflowWrap: 'anywhere',
          wordBreak: 'break-word',
          textAlign: 'left',
        }}
      >
        {normalizePaletteLabel(name)}
        {note}
      </span>
    </DraggableRow>
  );
}
