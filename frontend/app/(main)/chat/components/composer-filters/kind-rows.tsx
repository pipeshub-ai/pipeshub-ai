'use client';

import React from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, IconButton, Text } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';

/** One kind of filter on the home view: what it is, what it holds in words, and how to clear it. */
export interface KindRow {
  /** The view it opens ("author", "editor", "date", "group:tags"). */
  view: string;
  /** The button's element id, which the field's `aria-activedescendant` points at. */
  id: string;
  icon: string;
  label: string;
  /** The chosen values in words; none while nothing is chosen. */
  value: string | null;
  /** Said in place of the value while nothing is chosen ("Anyone", "Any time"). */
  any: string;
  clear: () => void;
}

/** The label column is one width, so the values line up. */
const LABEL_WIDTH = 'calc(var(--space-9) + var(--space-7))';

/**
 * The home view: one row per kind, each with its value in words. A row is a button over the whole line (a hit layer)
 * and its clear button is a sibling above it, so one never sits inside the other (a button inside a button is not valid).
 */
export function KindRows({ rows, activeId, onOpen, onHover }: {
  rows: KindRow[];
  activeId: string | null;
  onOpen: (view: string) => void;
  onHover: (id: string) => void;
}) {
  const { t } = useTranslation();
  return (
    <Flex
      id="composer-filter-list"
      role="listbox"
      // The field is a combobox over this list, so the list is a listbox and the row's hit layer is its option.
      aria-label={t('chat.composerFilters.title')}
      direction="column"
      data-testid="composer-filter-kinds"
      style={{ border: '1px solid var(--gray-a4)', borderRadius: 'var(--radius-3)', flexShrink: 0 }}
    >
      {rows.map((row, i) => {
        const active = activeId === row.id;
        return (
          <Flex
            key={row.view}
            role="presentation"
            align="center"
            gap="2"
            data-active={active || undefined}
            data-testid={`composer-filter-kind-${row.view.replace(':', '-')}`}
            onMouseMove={() => onHover(row.id)}
            style={{
              position: 'relative',
              minHeight: 'var(--space-7)',
              padding: '0 var(--space-2)',
              borderTop: i === 0 ? undefined : '1px solid var(--gray-a4)',
              backgroundColor: active ? 'var(--gray-a3)' : undefined,
            }}
          >
            <button
              id={row.id}
              type="button"
              role="option"
              aria-selected={active}
              className="touch-hit"
              aria-label={t('chat.composerFilters.rowLabel', { kind: row.label, value: row.value ?? row.any })}
              // The field keeps focus while you move over the rows.
              tabIndex={-1}
              onMouseDown={(e) => e.preventDefault()}
              onClick={() => onOpen(row.view)}
              style={{ position: 'absolute', inset: 0, border: 0, padding: 0, background: 'none', cursor: 'pointer', borderRadius: 'var(--radius-3)' }}
            />
            <Flex align="center" gap="2" aria-hidden style={{ flex: 1, minWidth: 0, pointerEvents: 'none' }}>
              <MaterialIcon name={row.icon} size={16} color="var(--gray-11)" />
              <Text size="2" truncate style={{ width: LABEL_WIDTH, flexShrink: 0, color: 'var(--gray-11)' }}>
                {row.label}
              </Text>
              <Text size="2" truncate style={{ minWidth: 0, flex: 1, color: row.value ? 'var(--gray-12)' : 'var(--gray-11)' }}>
                {row.value ?? row.any}
              </Text>
            </Flex>
            {row.value ? (
              <IconButton
                type="button"
                size="1"
                variant="ghost"
                color="gray"
                className="touch-hit"
                aria-label={t('filterDropdown.clear', { label: row.label })}
                onMouseDown={(e) => e.preventDefault()}
                onClick={row.clear}
                style={{ position: 'relative', zIndex: 1, margin: 0, cursor: 'pointer' }}
              >
                <MaterialIcon name="close" size={16} color="currentColor" />
              </IconButton>
            ) : null}
            <span aria-hidden style={{ display: 'inline-flex', pointerEvents: 'none' }}>
              <MaterialIcon name="chevron_right" size={16} color="var(--gray-11)" />
            </span>
          </Flex>
        );
      })}
    </Flex>
  );
}
