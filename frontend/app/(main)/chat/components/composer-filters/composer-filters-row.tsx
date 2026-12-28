'use client';

import React, { useRef } from 'react';
import type { TFunction } from 'i18next';
import { useTranslation } from 'react-i18next';
import { Button, Flex, IconButton, Text } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { PersonMark } from '@/app/components/ui/person-mark';
import {
  composerFilterCount,
  useComposerFiltersStore,
  hasDate,
  type ComposerDate,
  type ComposerFilters,
  type PersonChip,
} from '@/chat/stores/composer-filters-store';
import { useComposerFilterGroups } from '@/config';
import { useComposerFilters } from './use-composer-filters';
import { requestFiltersView, viewForChipField } from './composer-filters-nav';
import { dateMode, dateWords } from './filter-words';

type FilterField = 'people' | 'modifiers' | 'date' | 'others' | (string & {});

interface ChipModel {
  field: FilterField;
  icon: string;
  label: string;
  op: string;
  value: React.ReactNode;
  /** The whole phrase, for the chip's accessible name and its tooltip. */
  text: string;
}

export { dateMode };

function peopleChip(field: 'people' | 'modifiers', people: PersonChip[], t: TFunction): ChipModel | null {
  if (people.length === 0) return null;
  const label = field === 'people' ? t('chat.composerFilters.author') : t('chat.composerFilters.lastModifiedBy');
  const only = people.length === 1 ? people[0] : null;
  const shown = (p: PersonChip) => p.name || t('chat.composerFilters.unnamedPerson');
  const name = only
    ? only.isCurrentUser
      ? t('chat.composerFilters.you', { name: shown(only) })
      : shown(only)
    : t('chat.composerFilters.people', { count: people.length });
  // "Last modified by Asha Rao" already reads as a sentence, so one person takes no operator there.
  const op = only ? (field === 'modifiers' ? '' : t('filterDropdown.is')) : t('filterDropdown.isAnyOf');
  return {
    field,
    icon: field === 'people' ? 'person' : 'edit',
    label,
    op,
    value: only ? (
      <>
        {only.name ? <PersonMark name={only.name} /> : null}
        {name}
      </>
    ) : (
      name
    ),
    text: [label, op, people.length > 1 ? `${name}: ${people.map(shown).join(', ')}` : name].filter(Boolean).join(' '),
  };
}

export function dateChip(d: ComposerDate, t: TFunction, locale?: string): ChipModel {
  const { label, op, value, text } = dateWords(d, t, locale);
  return { field: 'date', icon: 'calendar_today', label, op, value, text };
}

/** The chips a set of filters shows, in the order of the popover's rows. */
export function composerFilterChips(f: ComposerFilters, t: TFunction, locale?: string): ChipModel[] {
  const chips: ChipModel[] = [];
  const people = peopleChip('people', f.people, t);
  if (people) chips.push(people);
  const modifiers = peopleChip('modifiers', f.modifiers, t);
  if (modifiers) chips.push(modifiers);
  if (hasDate(f.date)) chips.push(dateChip(f.date, t, locale));
  // Clauses kept from a stored turn that the composer has no control for (several roles): one chip, clearable.
  const otherIds = new Set((f.others ?? []).flatMap((c) => c.ids));
  if (otherIds.size > 0) {
    const label = t('chat.composerFilters.otherPeople');
    const value = t('chat.composerFilters.people', { count: otherIds.size });
    chips.push({ field: 'others', icon: 'group', label, op: t('filterDropdown.isAnyOf'), value, text: `${label} ${t('filterDropdown.isAnyOf')} ${value}` });
  }
  return chips;
}

function ChipContent({ chip }: { chip: ChipModel }) {
  return (
    <>
      <MaterialIcon name={chip.icon} size={14} color="var(--gray-11)" />
      <Text size="1" weight="medium" style={{ color: 'var(--gray-12)', whiteSpace: 'nowrap' }}>
        {chip.label}
      </Text>
      {chip.op ? (
        <Text size="1" style={{ color: 'var(--gray-11)', whiteSpace: 'nowrap' }}>
          {chip.op}
        </Text>
      ) : null}
      <Text
        size="1"
        weight="medium"
        style={{
          color: 'var(--gray-12)',
          display: 'inline-flex',
          alignItems: 'center',
          gap: 'var(--space-1)',
          whiteSpace: 'nowrap',
          overflow: 'hidden',
          textOverflow: 'ellipsis',
          maxWidth: 'calc(var(--space-9) * 3)',
        }}
      >
        {chip.value}
      </Text>
    </>
  );
}

export interface ComposerFiltersRowProps {
  /** Opens the filters (the toolbar popover, the overflow menu or the phone's sheet). */
  onOpenFilters: () => void;
  /** Where focus goes once the last chip is cleared: the message box. */
  onEmptied?: () => void;
}

/**
 * "Answer only from" and the set filters, above the message box. Each chip opens the filters;
 * its ✕ clears that one filter. They stay until removed (D5).
 */
export function ComposerFiltersRow({ onOpenFilters, onEmptied }: ComposerFiltersRowProps) {
  const { t, i18n } = useTranslation();
  const { key, filters } = useComposerFilters();
  const extras = useComposerFilterGroups({ query: '', open: false });
  const rowRef = useRef<HTMLDivElement>(null);
  const dateRefused = useComposerFiltersStore((s) => s.dateRefused[key]);
  if (composerFilterCount(filters) === 0 && extras.clauses.length === 0) return null;
  const chips: ChipModel[] = [
    ...composerFilterChips(filters, t, i18n.language),
    ...extras.clauses.map((c) => ({ field: c.key, icon: c.icon, label: c.label, op: c.op, value: c.value, text: c.text })),
  ];

  const clear = (field: FilterField) => {
    const s = useComposerFiltersStore.getState();
    const clause = extras.clauses.find((c) => c.key === field);
    if (clause) clause.clear();
    else if (field === 'people') s.setPeople(key, []);
    else if (field === 'modifiers') s.setModifiers(key, []);
    else if (field === 'date') s.setDate(key, undefined);
    else s.setOthers(key, []);
    // Focus stays in the row: the next chip's ✕, or the message box once none is left.
    setTimeout(() => {
      const next = rowRef.current?.querySelector<HTMLButtonElement>('[data-composer-filter-clear]');
      if (next) next.focus();
      else onEmptied?.();
    }, 0);
  };

  return (
    <Flex
      ref={rowRef}
      align="center"
      gap="2"
      wrap="wrap"
      data-testid="composer-filters-row"
      role="group"
      aria-label={t('chat.composerFilters.title')}
      style={{ width: '100%', boxSizing: 'border-box', padding: 'var(--space-2) var(--space-3) 0' }}
    >
      <Text size="1" style={{ color: 'var(--gray-11)' }}>
        {t('chat.composerFilters.title')}
      </Text>
      {chips.map((chip) => (
        <Flex key={chip.field} align="center" style={{ flexShrink: 0, maxWidth: '100%' }}>
          <Button
            type="button"
            className="touch-hit"
            size="1"
            variant="soft"
            color="gray"
            title={chip.text}
            aria-label={chip.text}
            {...(chip.field === 'date' && dateRefused ? { color: 'red' as const, 'aria-invalid': true, 'aria-describedby': 'composer-filter-date-refused' } : {})}
            // The chip opens the filters on its own kind, so editing a filter is one press.
            onClick={() => {
              requestFiltersView(viewForChipField(chip.field));
              onOpenFilters();
            }}
            style={{
              cursor: 'pointer',
              gap: 'var(--space-1)',
              borderTopRightRadius: 0,
              borderBottomRightRadius: 0,
              minWidth: 0,
            }}
          >
            <ChipContent chip={chip} />
          </Button>
          <IconButton
            type="button"
            className="touch-hit"
            size="1"
            variant="soft"
            color="gray"
            data-composer-filter-clear=""
            aria-label={t('filterDropdown.clear', { label: chip.label })}
            onClick={() => clear(chip.field)}
            style={{
              cursor: 'pointer',
              borderTopLeftRadius: 0,
              borderBottomLeftRadius: 0,
              marginLeft: 'calc(var(--space-1) / 4)',      // the seam between the chip and its clear button: a quarter of space-1
            }}
          >
            <MaterialIcon name="close" size={14} color="currentColor" />
          </IconButton>
        </Flex>
      ))}
      {dateRefused && (
        // Not a live region: the failed answer's card announces the same sentence, and this line is what the date chip points at (aria-describedby).
        <Text id="composer-filter-date-refused" as="p" size="1" data-testid="composer-filters-date-refused" style={{ color: 'var(--red-11)', flexBasis: '100%' }}>
          {dateRefused}
        </Text>
      )}
    </Flex>
  );
}

/** A sent question's filters, read-only, as the composer showed them. */
export function SentComposerFilters({ filters }: { filters: ComposerFilters }) {
  const { t, i18n } = useTranslation();
  const chips = composerFilterChips(filters, t, i18n.language);
  if (chips.length === 0) return null;
  return (
    <>
      {chips.map((chip) => (
        <Flex
          key={chip.field}
          align="center"
          gap="1"
          title={chip.text}
          data-testid="sent-composer-filter"
          style={{
            backgroundColor: 'var(--olive-a2)',
            border: 'calc(var(--space-1) / 4) solid var(--slate-4)',      // a hairline: a quarter of space-1
            borderRadius: 'var(--radius-full)',
            padding: 'calc(var(--space-1) / 2) var(--space-2)',
            maxWidth: '100%',
            flexShrink: 0,
          }}
        >
          <ChipContent chip={chip} />
        </Flex>
      ))}
    </>
  );
}
