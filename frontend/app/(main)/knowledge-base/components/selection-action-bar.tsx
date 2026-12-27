'use client';

import { useEffect, useRef, useState } from 'react';
import { Flex, Button, IconButton, VisuallyHidden } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { PermissionLockIcon } from '@/config';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { touchTarget } from '@/app/components/ui/responsive';
import { KbSelectionActions } from '@/config';
import type { PageViewMode } from '../types';
import type { KbTableItem } from '../utils/kb-table-item-actions';

/** How long the tray takes to leave (`selection-tray-out` in globals.css); it stays drawn until then. */
const EXIT_MS = 160;

interface SelectionActionBarProps {
  selectedCount: number;
  onDeselectAll: () => void;
  onChat: () => void;
  onReindex?: () => void;
  onDelete?: () => void;
  deletePermissionDenied?: boolean;
  pageViewMode?: PageViewMode;
  /** The ticked rows, for edition-provided actions. */
  selectedItems?: KbTableItem[];
  /** Called after an edition-provided action changed the selected items. */
  onChanged?: () => void;
}

/**
 * The tray that floats over the bottom of the list while rows are ticked: "N selected", the bulk actions and a clear
 * button. It slides up with the first tick and away with the last; the number rolls as the count changes. Escape clears.
 */
export function SelectionActionBar({
  selectedCount,
  onDeselectAll,
  onChat,
  onReindex,
  onDelete,
  deletePermissionDenied,
  pageViewMode = 'collections',
  selectedItems = [],
  onChanged,
}: SelectionActionBarProps) {
  const { t } = useTranslation();
  const isMobile = useIsMobile();
  // Drawn from the first tick until the exit has played after the last
  const [present, setPresent] = useState(selectedCount > 0);
  if (selectedCount > 0 && !present) setPresent(true);
  // The count it showed last, so the tray says the same thing while it slides away, and which way the number rolls
  const shownRef = useRef(selectedCount);
  const previous = shownRef.current;
  if (selectedCount > 0) shownRef.current = selectedCount;
  const count = shownRef.current;
  const rollsDown = selectedCount > 0 && selectedCount < previous;

  useEffect(() => {
    if (selectedCount > 0) return undefined;
    const id = window.setTimeout(() => setPresent(false), EXIT_MS);
    return () => window.clearTimeout(id);
  }, [selectedCount]);

  useEffect(() => {
    if (selectedCount === 0) return undefined;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key !== 'Escape' || e.defaultPrevented) return;
      // Escape in a field, dialog or menu belongs to it
      const target = e.target as HTMLElement | null;
      if (target?.closest('input, textarea, select, [contenteditable="true"]')) return;
      if (document.querySelector('[role="dialog"], [role="menu"], [role="listbox"]')) return;
      onDeselectAll();
    };
    document.addEventListener('keydown', onKeyDown);
    return () => document.removeEventListener('keydown', onKeyDown);
  }, [selectedCount, onDeselectAll]);

  if (!present) return null;

  const label = t('table.selected', { count });
  // The number rolls on its own; the words around it stay put (their order differs by language)
  const at = label.indexOf(String(count));
  const action = { className: 'selection-tray-action', size: isMobile ? '3' : '1', variant: 'ghost', style: touchTarget(isMobile) } as const;

  return (
    <Flex justify="center" className="selection-tray-dock">
      <Flex
        align="center"
        className="selection-tray"
        data-state={selectedCount > 0 ? 'open' : 'closed'}
        style={{ flexWrap: isMobile ? 'wrap' : 'nowrap' }}
      >
        <VisuallyHidden role="status">{label}</VisuallyHidden>
        <span aria-hidden="true" className="selection-tray-count">
          {at < 0 ? (
            label
          ) : (
            <>
              {label.slice(0, at)}
              <span className="selection-tray-number">
                <span key={count} data-roll={rollsDown ? 'down' : 'up'}>
                  {count}
                </span>
              </span>
              {label.slice(at + String(count).length)}
            </>
          )}
        </span>

        <span aria-hidden="true" className="selection-tray-divider" />

        <Button {...action} data-tone="accent" onClick={onChat} aria-label={t('kb.chatWithSelection')}>
          <MaterialIcon name="assistant" size={16} />
          {!isMobile && t('kb.chatWithSelection')}
        </Button>

        {onReindex && (
          <Button {...action} color="gray" onClick={onReindex} aria-label={t('menu.reindex')}>
            <MaterialIcon name="refresh" size={16} />
            {!isMobile && t('menu.reindex')}
          </Button>
        )}

        {/* Delete - hidden only in all-records mode */}
        {pageViewMode !== 'all-records' && onDelete && (
          <Button
            {...action}
            color="red"
            data-tone="danger"
            disabled={deletePermissionDenied}
            aria-label={t('action.delete')}
            onClick={() => {
              if (deletePermissionDenied) return;
              onDelete();
            }}
          >
            <MaterialIcon name="delete" size={16} />
            {!isMobile && t('action.delete')}
            {deletePermissionDenied && <PermissionLockIcon />}
          </Button>
        )}

        <KbSelectionActions selectedItems={selectedItems} pageViewMode={pageViewMode} onChanged={onChanged} />

        <span aria-hidden="true" className="selection-tray-divider" />

        <IconButton
          size={isMobile ? '3' : '1'}
          variant="ghost"
          color="gray"
          className="selection-tray-action"
          onClick={onDeselectAll}
          aria-label={t('table.clearSelection')}
          style={touchTarget(isMobile)}
        >
          <MaterialIcon name="close" size={16} />
        </IconButton>
      </Flex>
    </Flex>
  );
}
