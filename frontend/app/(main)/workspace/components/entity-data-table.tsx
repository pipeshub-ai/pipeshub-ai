'use client';

import { useTranslation } from 'react-i18next';

import React, { useId, useLayoutEffect, useRef, useState } from 'react';
import { Flex, Box, Text, Checkbox, VisuallyHidden } from '@radix-ui/themes';
import { Card } from '@/app/components/ui/card';
import { useIsBelowDesktop, useIsMobile } from '@/lib/hooks/use-is-mobile';
import { TableSkeleton, type TableSkeletonColumnShape } from '@/app/components/data-display';
import { isPlainRowClick, nextSelection } from '@/app/components/data-display/table-selection';
import { ColumnResizeHandle } from '@/app/(main)/knowledge-base/components/kb-column-widths';

export interface ColumnConfig<T> {
  /** Unique column key */
  key: string;
  /** Column header label */
  label: string;
  /** Column width (CSS value) */
  width?: string;
  /** Minimum width */
  minWidth?: string;
  /** Hide this column on phones (the table also scrolls horizontally). */
  hideOnMobile?: boolean;
  /** Render function for cell content */
  render: (item: T) => React.ReactNode;
}

export interface EntityDataTableProps<T> {
  /** Column configuration array */
  columns: ColumnConfig<T>[];
  /** Data items to render as rows */
  data: T[];
  /** Extract unique ID from an item */
  getItemId: (item: T) => string;
  /** Currently selected item IDs */
  selectedIds?: Set<string>;
  /** Called when selection changes */
  onSelectionChange?: (ids: Set<string>) => void;
  /** Show the checkbox column (default true); a read-only list with no bulk actions turns it off */
  selectable?: boolean;
  /** Optional render function for row action cell (⋯ menu) */
  renderRowActions?: (item: T) => React.ReactNode;
  /** Whether data is currently loading */
  isLoading?: boolean;
  /** Callback when a row is clicked (not checkbox or actions) */
  onRowClick?: (item: T) => void;
  /** Accessible name of the table (or of the row list at phone width), e.g. the page title */
  ariaLabel?: string;
  /** Rows to mark (e.g. those matching a search), with a tinted background and an accent edge */
  isRowHighlighted?: (item: T) => boolean;
}

/** Matches the people-table spec: 44px select column, 12px cell inset */
const CHECKBOX_COL_WIDTH = 44;
const CELL_PADDING = '0 var(--space-3)';
/** Clicks on these, inside a row, never open the row. */
const ROW_CONTROLS = 'button, a, input, select, textarea, label, [role="menuitem"], [role="menu"], [data-table-stop]';

/**
 * EntityDataTable — reusable data table for Users, Groups, Teams.
 *
 * Features:
 * - Checkbox column for selection; shift-click selects a range, Escape clears
 * - Configurable columns via ColumnConfig[]
 * - Hover state on rows; row actions appear on hover with a mouse and always on touch
 * - A refetch keeps the rows on screen, dimmed; the skeleton is for a load with no rows to keep
 * - A row click opens the row, but not when it ends a text selection or a drag
 * - At phone width (≤768 px) a list of cards: first column as the title, the rest as label/value lines
 */
/** A column dragged narrower stops here, or at its own minWidth if wider. */
const RESIZE_FLOOR_PX = 56;
/** Widths a user dragged, saved per table: a table is known by its column keys. */
const widthsStorageKey = (keys: string[]) => `pipeshub.table.columnWidths.${keys.join(',')}`;

function readWidths(key: string): Record<string, number> {
  try {
    const parsed = JSON.parse(window.localStorage.getItem(key) ?? '{}') as Record<string, unknown>;
    return Object.fromEntries(
      Object.entries(parsed).filter((e): e is [string, number] => typeof e[1] === 'number' && Number.isFinite(e[1]))
    );
  } catch {
    return {};
  }
}

/** The box around a table with its filter bar and pager. It fills the page; `fit` makes it only as tall as its rows. */
export function EntityTableFrame({ fit, ...rest }: { fit?: boolean } & React.ComponentProps<typeof Card>) {
  return (
    <Card
      padding="none"
      {...rest}
      style={{ display: 'flex', flexDirection: 'column', flex: fit ? '0 1 auto' : 1, minHeight: 0, overflow: 'hidden' }}
    />
  );
}

const EMPTY_SELECTION: Set<string> = new Set();
const NO_SELECTION_CHANGE = (): void => undefined;

export function EntityDataTable<T>({
  columns: allColumns,
  data,
  getItemId,
  selectedIds = EMPTY_SELECTION,
  onSelectionChange = NO_SELECTION_CHANGE,
  selectable = true,
  renderRowActions,
  isLoading,
  onRowClick,
  ariaLabel,
  isRowHighlighted,
}: EntityDataTableProps<T>) {
  const { t } = useTranslation();
  const isMobile = useIsMobile();
  const isBelowDesktop = useIsBelowDesktop();
  const columns = isMobile ? allColumns.filter((c) => !c.hideOnMobile) : allColumns;
  // checkbox (38) + columns + actions (80); percentage or missing widths fall back to minWidth, then 160
  const px = (v?: string) => (v && !v.endsWith('%') ? parseInt(v, 10) : NaN);
  const tableMinWidth =
    38 + columns.reduce((sum, c) => sum + (px(c.width) || px(c.minWidth) || 160), 0) + 80;
  const [headStuck, setHeadStuck] = useState(false);

  // Column resizing: dragging the edge between two columns moves width from one to the other, so the edge follows
  // the pointer, nothing else moves and the table never grows past its frame. Double-click puts the table back.
  const storageKey = widthsStorageKey(allColumns.map((c) => c.key));
  const [widths, setWidths] = useState<Record<string, number>>({});
  // Read before paint but after hydration, so server and client agree
  useLayoutEffect(() => setWidths(readWidths(storageKey)), [storageKey]);
  const headRef = useRef<HTMLDivElement>(null);
  /**
   * A column's size: the width a user dragged it to, else its configured width; a filling column keeps filling.
   * In a narrower window than the one it was dragged in, a column gives back what it gained, never more, and the
   * header and the cells carry the same minimum, so they stay in line.
   */
  const columnSize = (col: ColumnConfig<T>): { width?: string; minWidth?: string; flex?: string | number } => {
    const w = widths[col.key];
    if (w === undefined) return { width: col.width, minWidth: col.minWidth, flex: col.width ? undefined : 1 };
    return col.width
      ? { width: `${w}px`, minWidth: col.minWidth ?? `${Math.min(w, px(col.width) || w)}px` }
      : { flex: `1 1 ${w}px`, minWidth: col.minWidth ?? `${RESIZE_FLOOR_PX}px` };
  };
  const startResize = (e: React.PointerEvent, index: number) => {
    if (e.button !== 0) return;
    e.preventDefault();
    e.stopPropagation();
    const left = columns[index];
    const right = columns[index + 1];
    // Every column as it is on screen: the first drag fixes them all, so later drags trade exact pixels
    const cells = Array.from(headRef.current?.querySelectorAll<HTMLElement>('[data-col-key]') ?? []);
    const base: Record<string, number> = Object.fromEntries(
      cells.map((c) => [c.dataset.colKey ?? '', c.getBoundingClientRect().width])
    );
    const floor = (c: ColumnConfig<T>) => Math.max(px(c.minWidth) || 0, RESIZE_FLOOR_PX);
    const lo = Math.min(0, floor(left) - (base[left.key] ?? 0));
    const hi = Math.max(0, (base[right.key] ?? 0) - floor(right));
    const handle = e.currentTarget as HTMLElement;
    const startX = e.clientX;
    const before = widths;
    let latest = before;
    let frame = 0;
    const onMove = (ev: PointerEvent) => {
      const d = Math.min(hi, Math.max(lo, ev.clientX - startX));
      latest = {
        ...Object.fromEntries(Object.entries(base).map(([k, v]) => [k, Math.round(v)])),
        [left.key]: Math.round((base[left.key] ?? 0) + d),
        [right.key]: Math.round((base[right.key] ?? 0) - d),
      };
      if (!frame) {
        frame = requestAnimationFrame(() => {
          frame = 0;
          setWidths(latest);
        });
      }
    };
    const onUp = () => {
      window.removeEventListener('pointermove', onMove);
      window.removeEventListener('pointerup', onUp);
      window.removeEventListener('pointercancel', onUp);
      if (frame) cancelAnimationFrame(frame);
      delete handle.dataset.active;
      document.body.style.removeProperty('cursor');
      document.body.style.removeProperty('user-select');
      setWidths(latest);
      if (latest !== before) {
        try {
          window.localStorage.setItem(storageKey, JSON.stringify(latest));
        } catch {
          // Storage full or blocked: the widths still apply for this visit
        }
      }
    };
    handle.dataset.active = '';
    document.body.style.cursor = 'col-resize';
    document.body.style.userSelect = 'none';
    window.addEventListener('pointermove', onMove);
    window.addEventListener('pointerup', onUp);
    window.addEventListener('pointercancel', onUp);
  };
  const resetWidths = () => {
    setWidths({});
    try {
      window.localStorage.removeItem(storageKey);
    } catch {
      // Nothing saved to remove
    }
  };
  const baseId = useId();
  // The last row whose box was clicked: a shift-click selects from it to the clicked row.
  const anchorIdRef = useRef<string | null>(null);
  // Read from the click that toggled a checkbox (Radix hands onCheckedChange no event).
  const shiftKeyRef = useRef(false);
  const pointerDownRef = useRef<{ x: number; y: number } | null>(null);
  // Below desktop the table scrolls sideways; pin the ⋯ menu to the right edge so it stays in view.
  const stickyActions: React.CSSProperties = isBelowDesktop
    ? { position: 'sticky', right: 0, zIndex: 1, backgroundColor: 'inherit', boxShadow: '-1px 0 0 var(--border-subtle)' }
    : {};

  const orderedIds = data.map((item) => getItemId(item));
  const allSelected = data.length > 0 && data.every((item) => selectedIds.has(getItemId(item)));
  const someSelected = data.some((item) => selectedIds.has(getItemId(item))) && !allSelected;

  const handleSelectAll = () => {
    anchorIdRef.current = null;
    if (allSelected) {
      onSelectionChange(new Set());
    } else {
      onSelectionChange(new Set(orderedIds));
    }
  };

  const handleSelectItem = (id: string) => {
    onSelectionChange(nextSelection(selectedIds, orderedIds, anchorIdRef.current, id, shiftKeyRef.current));
    anchorIdRef.current = id;
    shiftKeyRef.current = false;
  };

  // Capture phase: runs before the checkbox's own click handler calls onCheckedChange.
  const selectionEvents = {
    onClickCapture: (e: React.MouseEvent) => {
      shiftKeyRef.current = e.shiftKey;
    },
    // A shift-click on a checkbox must not also select the page's text between the two rows.
    onMouseDownCapture: (e: React.MouseEvent) => {
      if (e.shiftKey && (e.target as HTMLElement).closest('[data-table-select]')) e.preventDefault();
    },
    onKeyDown: (e: React.KeyboardEvent) => {
      // Only keys pressed inside the table: an open row menu is portalled out of it and closes on its own Escape.
      if (e.key !== 'Escape' || selectedIds.size === 0) return;
      if (!e.currentTarget.contains(e.target as Node)) return;
      anchorIdRef.current = null;
      onSelectionChange(new Set());
    },
  };

  const rowClickEvents = (item: T) => ({
    onPointerDown: (e: React.PointerEvent) => {
      pointerDownRef.current = { x: e.clientX, y: e.clientY };
    },
    onClick: (e: React.MouseEvent) => {
      const down = pointerDownRef.current;
      pointerDownRef.current = null;
      // A control inside the row (its menu, a link, a portalled menu item) does its own thing.
      if ((e.target as HTMLElement).closest?.(ROW_CONTROLS) && e.target !== e.currentTarget) return;
      const selection = typeof window === 'undefined' ? '' : window.getSelection()?.toString() ?? '';
      if (isPlainRowClick(down, e, selection)) onRowClick?.(item);
    },
  });

  const showSkeleton = Boolean(isLoading) && data.length === 0;
  // Rows a refetch is about to replace dim, but only once it takes long enough to notice.
  const reloadingStyle: React.CSSProperties = {
    opacity: isLoading ? 0.6 : 1,
    transition: `opacity var(--motion-micro) var(--motion-ease) ${isLoading ? '200ms' : '0ms'}`,
  };

  const bodyStyle: React.CSSProperties = {
    position: 'relative',
    flex: 1,
    overflowY: 'auto',
  };

  const selectionStatus =
    selectable && selectedIds.size > 0 ? t('table.selected', { count: selectedIds.size }) : '';

  if (isMobile) {
    const [titleColumn, ...detailColumns] = columns;
    return (
      <Flex direction="column" data-testid="entity-data-table" style={{ flex: 1, overflow: 'hidden' }} {...selectionEvents}>
        {selectable && (
        <Flex
          align="center"
          style={{
            minHeight: 44,
            borderBottom: '1px solid var(--border-default)',
            backgroundColor: 'var(--surface-subtle)',
            flexShrink: 0,
          }}
        >
          <Text as="label" size="1" weight="medium" style={{ color: 'var(--text-secondary)' }}>
            <Flex as="span" align="center" gap="2" style={{ minHeight: 44, padding: '0 var(--space-3)', cursor: 'pointer' }}>
              <Checkbox
                size="1"
                checked={allSelected ? true : someSelected ? 'indeterminate' : false}
                onCheckedChange={handleSelectAll}
                disabled={isLoading}
                aria-label={t('table.selectAll')}
              />
              {t('table.selectAll')}
            </Flex>
          </Text>
        </Flex>
        )}

        <Box className="no-scrollbar" style={bodyStyle} aria-busy={isLoading || undefined}>
          {showSkeleton ? (
            <Box aria-hidden>
              <TableSkeleton rows={6} hasCheckbox={selectable} columns={[{ barWidth: 0.6 }]} hasRowActions={Boolean(renderRowActions)} />
            </Box>
          ) : null}
          <Box role="list" aria-label={ariaLabel} className={data.length > 0 ? 'enter-fade' : undefined} style={reloadingStyle}>
            {data.map((item, index) => {
              const id = getItemId(item);
              const isSelected = selectedIds.has(id);
              const titleId = `${baseId}-title-${index}`;
              return (
                <Flex
                  key={id}
                  role="listitem"
                  tabIndex={onRowClick ? 0 : undefined}
                  align="start"
                  gap="1"
                  {...rowClickEvents(item)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter' && e.target === e.currentTarget) onRowClick?.(item);
                  }}
                  style={{
                    padding: 'var(--space-2) var(--space-2) var(--space-3) 0',
                    borderBottom: '1px solid var(--border-subtle)',
                    backgroundColor: isSelected ? 'var(--row-selected)' : isRowHighlighted?.(item) ? 'var(--accent-2)' : 'var(--surface-raised)',
                    boxShadow: isRowHighlighted?.(item) ? 'inset 3px 0 0 var(--accent-9)' : undefined,
                    cursor: onRowClick ? 'pointer' : undefined,
                  }}
                >
                  {/* A label so the whole 44 px square toggles the small checkbox */}
                  {selectable ? (
                  <label
                    data-table-select
                    onClick={(e) => e.stopPropagation()}
                    style={{ display: 'flex', alignItems: 'center', justifyContent: 'center', width: 44, height: 44, flexShrink: 0, cursor: 'pointer' }}
                  >
                    <Checkbox
                      size="1"
                      checked={isSelected}
                      onCheckedChange={() => handleSelectItem(id)}
                      aria-labelledby={titleId}
                    />
                  </label>
                  ) : (
                    <Box style={{ width: 'var(--space-4)', flexShrink: 0 }} />
                  )}

                  <Flex direction="column" gap="1" style={{ flex: 1, minWidth: 0, paddingTop: 'var(--space-2)' }}>
                    <Flex id={titleId} align="center" style={{ minWidth: 0, minHeight: 28, overflow: 'hidden' }}>
                      {titleColumn?.render(item)}
                    </Flex>
                    <dl style={{ margin: 0, display: 'flex', flexDirection: 'column', gap: 'var(--space-1)' }}>
                      {detailColumns.map((col) => (
                        <Flex key={col.key} align="center" gap="2" style={{ minWidth: 0, minHeight: 24 }}>
                          <dt style={{ width: 96, flexShrink: 0 }}>
                            <Text size="1" style={{ color: 'var(--text-secondary)' }}>
                              {col.label}
                            </Text>
                          </dt>
                          <dd style={{ margin: 0, minWidth: 0, flex: 1, display: 'flex', alignItems: 'center', overflow: 'hidden' }}>
                            {col.render(item)}
                          </dd>
                        </Flex>
                      ))}
                    </dl>
                  </Flex>

                  {renderRowActions && (
                    <Flex align="center" onClick={(e) => e.stopPropagation()} style={{ minHeight: 44, flexShrink: 0 }}>
                      {renderRowActions(item)}
                    </Flex>
                  )}
                </Flex>
              );
            })}
          </Box>
        </Box>
        <VisuallyHidden role="status">{selectionStatus}</VisuallyHidden>
      </Flex>
    );
  }

  return (
    // One element scrolls both ways, so the header (top) and the actions cell (right) can be sticky.
    <Flex
      direction="column"
      data-testid="entity-data-table"
      // The slim table scrollbar shows where you are in a long list
      data-table-scroll-area="list"
      style={{ flex: 1, minHeight: 0, overflowX: 'auto', overflowY: 'auto' }}
      onScroll={(e) => {
        const stuck = e.currentTarget.scrollTop > 0;
        if (stuck !== headStuck) setHeadStuck(stuck);
      }}
      {...selectionEvents}
    >
    <Flex
      direction="column"
      role="table"
      aria-label={ariaLabel}
      aria-busy={isLoading || undefined}
      style={{ flex: '1 0 auto', minWidth: isBelowDesktop ? tableMinWidth : undefined }}
    >
      {/* Table Header */}
      <Flex
        ref={headRef}
        role="row"
        align="center"
        className="table-head"
        data-stuck={headStuck}
        style={{
          height: 40,
          borderBottom: '1px solid var(--border-subtle)',
          backgroundColor: 'var(--surface-subtle)',
          flexShrink: 0,
          position: 'sticky',
          top: 0,
          zIndex: 2,
        }}
      >
        {/* Checkbox column */}
        {selectable ? (
        <Flex
          role="columnheader"
          align="center"
          style={{ width: CHECKBOX_COL_WIDTH, flexShrink: 0, paddingLeft: 'var(--space-3)', boxSizing: 'border-box' }}
          onClick={(e) => e.stopPropagation()}
        >
          <Checkbox
            size="2"
            checked={allSelected ? true : someSelected ? 'indeterminate' : false}
            onCheckedChange={handleSelectAll}
            disabled={isLoading}
            aria-label={t('table.selectAll')}
            style={{ cursor: 'pointer' }}
          />
        </Flex>
        ) : (
          <Box aria-hidden style={{ width: 'var(--space-2)', flexShrink: 0 }} />
        )}

        {/* Data columns; every edge between two of them can be dragged */}
        {columns.map((col, index) => (
          <React.Fragment key={col.key}>
            <Flex
              role="columnheader"
              data-col-key={col.key}
              align="center"
              style={{ ...columnSize(col), padding: CELL_PADDING }}
            >
              <Text size="1" style={{ color: 'var(--text-secondary)' }}>
                {col.label}
              </Text>
            </Flex>
            {index < columns.length - 1 && (
              <ColumnResizeHandle
                label={t('table.resizeColumn', { column: col.label })}
                onPointerDown={(e) => startResize(e, index)}
                onReset={resetWidths}
              />
            )}
          </React.Fragment>
        ))}

        {/* Actions column header: no visible label, named for screen readers */}
        {renderRowActions && (
          <Box role="columnheader" style={{ width: '80px', flexShrink: 0, alignSelf: 'stretch', ...stickyActions }}>
            <VisuallyHidden>{t('table.actions')}</VisuallyHidden>
          </Box>
        )}
      </Flex>

      {/* Table Body */}
      <Box
        style={{
          position: 'relative',
          flex: '1 0 auto',
        }}
      >

        {/* Loading skeleton (first load, nothing to show yet) */}
        {showSkeleton ? (
          // Without checkboxes, the same inset the rows have
          <Box aria-hidden style={{ paddingLeft: selectable ? undefined : 'var(--space-2)' }}>
            <TableSkeleton
              rows={6}
              hasCheckbox={selectable}
              checkboxWidth={CHECKBOX_COL_WIDTH}
              cellPadding={CELL_PADDING}
              columns={columns.map<TableSkeletonColumnShape>((col, i) => {
                const { width, minWidth, flex } = columnSize(col);
                return { width, minWidth, flex: flex === undefined ? undefined : String(flex), barWidth: i === 0 ? 0.6 : 0.75 };
              })}
              hasRowActions={Boolean(renderRowActions)}
            />
          </Box>
        ) : null}

        <Box role="rowgroup" className={data.length > 0 ? 'enter-fade' : undefined} style={reloadingStyle}>
        {data.map((item, index) => {
          const id = getItemId(item);
          const isSelected = selectedIds.has(id);
          const isHighlighted = isRowHighlighted?.(item) === true;
          const nameId = `${baseId}-name-${index}`;

          return (
            <Flex
              key={id}
              align="center"
              tabIndex={onRowClick ? 0 : undefined}
              role="row"
              aria-selected={selectable ? isSelected : undefined}
              onKeyDown={(e) => {
                if (e.key === 'Enter' && e.target === e.currentTarget) onRowClick?.(item);
              }}
              {...rowClickEvents(item)}
              className="entity-table-row table-row hover-fill"
              style={{
                height: '60px',
                borderBottom: '1px solid var(--border-subtle)',
                // Opaque so the sticky actions cell (backgroundColor: inherit) still covers what scrolls under it
                backgroundColor: isSelected ? 'var(--row-selected)' : isHighlighted ? 'var(--accent-2)' : 'var(--surface-raised)',
                boxShadow: isHighlighted ? 'inset 3px 0 0 var(--accent-9)' : undefined,
                cursor: onRowClick ? 'pointer' : undefined,
              }}
            >
              {/* Checkbox cell */}
              {selectable ? (
              <Flex
                role="cell"
                data-table-select
                align="center"
                style={{ width: CHECKBOX_COL_WIDTH, flexShrink: 0, paddingLeft: 'var(--space-3)', boxSizing: 'border-box', alignSelf: 'stretch' }}
                onClick={(e) => e.stopPropagation()}
              >
                <Checkbox
                  size="2"
                  checked={isSelected}
                  onCheckedChange={() => handleSelectItem(id)}
                  aria-labelledby={nameId}
                  style={{ cursor: 'pointer' }}
                />
              </Flex>
              ) : (
                <Box aria-hidden style={{ width: 'var(--space-2)', flexShrink: 0 }} />
              )}

              {/* Data cells */}
              {columns.map((col, colIndex) => (
                <Flex
                  key={col.key}
                  id={colIndex === 0 ? nameId : undefined}
                  role="cell"
                  align="center"
                  style={{
                    ...columnSize(col),
                    padding: CELL_PADDING,
                    overflow: 'hidden',
                  }}
                >
                  {col.render(item)}
                </Flex>
              ))}

              {/* Actions cell */}
              {renderRowActions && (
                <Flex
                  role="cell"
                  align="center"
                  justify="end"
                  gap="1"
                  style={{ width: '80px', flexShrink: 0, alignSelf: 'stretch', padding: '0 var(--space-3)', ...stickyActions }}
                >
                  {renderRowActions(item)}
                </Flex>
              )}
            </Flex>
          );
        })}
        </Box>
      </Box>
    </Flex>
    <VisuallyHidden role="status">{selectionStatus}</VisuallyHidden>
    </Flex>
  );
}
