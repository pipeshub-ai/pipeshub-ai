'use client';

import React, { useMemo } from 'react';
import { useTranslation } from 'react-i18next';
import { Button, Flex, Text } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { FilterDropdown, type FilterOption } from '@/app/components/ui/filter-dropdown';
import { ConnectorIcon } from '@/app/components/ui/ConnectorIcon';
import { PersonMark } from '@/app/components/ui/person-mark';
import type { SearchResultItem, SearchResultMetadata, RecordPerson } from '@/chat/types';
import { getConnectorConfig } from '../message-area/response-tabs/citations/utils';
import type { SearchFilterRowExtras } from './search-filter-row-extras';
import {
  EMPTY_NARROWING,
  MAX_PEOPLE_PER_CLAUSE,
  narrowingCount,
  peopleOn,
  sourceKeyOf,
  type ResultNarrowing,
} from './narrowing';

interface SearchFilterRowProps {
  /** Everything fetched: options come only from these, so nobody and nothing else is offered. */
  results: SearchResultItem[];
  value: ResultNarrowing;
  onChange: (next: ResultNarrowing) => void;
  /** A build's filters after the three above: counted and cleared with them by "Clear all". */
  extras?: SearchFilterRowExtras;
}

/** Source, Author and Last modified by, over results already on screen. */
export function SearchFilterRow({ results, value, onChange, extras }: SearchFilterRowProps) {
  const { t } = useTranslation();

  const { sourceOptions, authorOptions, modifierOptions } = useMemo(() => {
    const sources = new Map<string, string>();
    for (const r of results) {
      const key = sourceKeyOf(r.metadata);
      if (key && !sources.has(key)) sources.set(key, getConnectorConfig(r.metadata.connector, undefined).label);
    }
    const sourceOptions: FilterOption[] = [...sources.entries()].map(([connector, label]) => ({
      value: connector,
      label,
      customIcon: <ConnectorIcon type={connector} size={16} />,
    }));

    const people = (pick: (m: SearchResultMetadata) => RecordPerson | null | undefined, skip: 'authorIds' | 'modifierIds') =>
      peopleOn(results, pick, value, skip).map(({ person }) => ({
        value: person.id,
        label: person.isCurrentUser ? t('search.filters.you', { name: person.name }) : person.name,
        customIcon: <PersonMark name={person.name} size={16} />,
      }));

    return {
      sourceOptions,
      authorOptions: people((m) => m.author, 'authorIds'),
      modifierOptions: people((m) => m.lastModifiedBy, 'modifierIds'),
    };
  }, [results, value, t]);

  const set = (patch: Partial<ResultNarrowing>) => onChange({ ...value, ...patch });
  const active = narrowingCount(value) + (extras?.active ? 1 : 0);
  // The server takes at most 20 people per clause: the next pick is not taken, and the note says why.
  const atPeopleLimit = value.authorIds.length >= MAX_PEOPLE_PER_CLAUSE || value.modifierIds.length >= MAX_PEOPLE_PER_CLAUSE;
  const capped = (ids: string[]) => ids.slice(0, MAX_PEOPLE_PER_CLAUSE);

  return (
    <Flex
      role="group"
      aria-label={t('search.filters.rowLabel')}
      align="center"
      gap="2"
      wrap="wrap"
      style={{ padding: '0 var(--space-2)', rowGap: 'var(--space-2)' }}
    >
      <MaterialIcon name="filter_list" size={16} color="var(--gray-11)" />
      <FilterDropdown
        label={t('filter.source')}
        icon="hub"
        options={sourceOptions}
        selectedValues={value.sources}
        onSelectionChange={(sources) => set({ sources })}
        pluralLabel={(count) => t('search.filters.sourcesPlural', { count })}
      />
      <FilterDropdown
        label={t('search.filters.author')}
        icon="person"
        options={authorOptions}
        selectedValues={value.authorIds}
        onSelectionChange={(authorIds) => set({ authorIds: capped(authorIds) })}
        searchable
        pluralLabel={(count) => t('search.filters.authorsPlural', { count })}
        emptyMessage={t('search.filters.noAuthors')}
      />
      <FilterDropdown
        label={t('search.filters.lastModifiedBy')}
        icon="edit"
        options={modifierOptions}
        selectedValues={value.modifierIds}
        onSelectionChange={(modifierIds) => set({ modifierIds: capped(modifierIds) })}
        searchable
        pluralLabel={(count) => t('search.filters.peoplePlural', { count })}
        emptyMessage={t('search.filters.noModifiers')}
      />
      {extras?.controls}
      {atPeopleLimit && (
        <Text size="1" role="status" style={{ color: 'var(--gray-11)' }}>
          {t('search.filters.peopleLimit', { count: MAX_PEOPLE_PER_CLAUSE })}
        </Text>
      )}
      {active >= 2 && (
        <Button
          size="1"
          variant="outline"
          color="gray"
          className="touch-hit"
          onClick={() => {
            onChange(EMPTY_NARROWING);
            if (extras?.active) extras.clear();
          }}
          style={{ height: 28, cursor: 'pointer' }}
        >
          {t('search.filters.clearAll')}
        </Button>
      )}
    </Flex>
  );
}
