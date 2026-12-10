'use client';

import React, { useCallback, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, Popover, Text, Tooltip } from '@radix-ui/themes';
import { FilterDropdown, type FilterOption } from '@/app/components/ui/filter-dropdown';
import { PersonMark } from '@/app/components/ui/person-mark';
import { ChatApi } from '@/chat/api';
import {
  MAX_PEOPLE_PER_CLAUSE,
  useComposerFiltersStore,
  type PersonChip,
} from '@/chat/stores/composer-filters-store';
import type { PersonOption } from '@/chat/types';
import { COMPOSER_PANEL_WIDTH } from './constants';
import { useComposerFilters } from './use-composer-filters';

/** The lookup needs two letters; an empty one lists the caller and recent authors. */
const MIN_QUERY = 2;

/**
 * The Author picker's options, from the people lookup. A reply that arrives after a newer query
 * started is dropped, so the list always matches what is typed.
 */
function usePeopleOptions(agentKey: string | null | undefined) {
  const { t } = useTranslation();
  const [people, setPeople] = useState<PersonOption[]>([]);
  const [loading, setLoading] = useState(false);
  const [message, setMessage] = useState<string | undefined>(undefined);
  const latest = useRef<AbortController | null>(null);

  const search = useCallback(
    (raw: string) => {
      const q = raw.trim();
      latest.current?.abort();
      if (q.length > 0 && q.length < MIN_QUERY) {
        latest.current = null;
        setPeople([]);
        setLoading(false);
        setMessage(t('chat.composerFilters.peopleMinChars'));
        return;
      }
      const controller = new AbortController();
      latest.current = controller;
      setLoading(true);
      setMessage(undefined);
      ChatApi.searchPeople({ q, agentKey }, controller.signal)
        .then((rows) => {
          if (latest.current !== controller) return;
          setPeople(rows);
          setMessage(rows.length === 0 ? t('chat.composerFilters.peopleNone') : undefined);
        })
        .catch(() => {
          if (latest.current !== controller || controller.signal.aborted) return;
          setPeople([]);
          setMessage(t('chat.composerFilters.peopleError'));
        })
        .finally(() => {
          if (latest.current === controller) setLoading(false);
        });
    },
    [agentKey, t],
  );

  return { people, loading, message, search };
}

export interface ComposerFiltersPanelProps {
  /** The agent whose knowledge the lookup stays inside; none in the assistant. */
  agentKey?: string | null;
}

/** "Answer only from": the authors the next questions are answered from. */
export function ComposerFiltersPanel({ agentKey }: ComposerFiltersPanelProps) {
  const { t } = useTranslation();
  const { key, filters } = useComposerFilters();
  const store = useComposerFiltersStore.getState;
  const { people, loading, message, search } = usePeopleOptions(agentKey);

  const nameOf = useCallback(
    (p: { name: string; isCurrentUser?: boolean }) => {
      const name = p.name || t('chat.composerFilters.unnamedPerson');
      return p.isCurrentUser ? t('chat.composerFilters.you', { name }) : name;
    },
    [t],
  );
  const atPeopleLimit = filters.people.length >= MAX_PEOPLE_PER_CLAUSE;

  const personOptions: FilterOption[] = useMemo(() => {
    const seen = new Set<string>();
    const out: FilterOption[] = [];
    // Chosen people stay listed (and named) whatever the current lookup returns.
    for (const p of [...filters.people, ...people]) {
      if (seen.has(p.id)) continue;
      seen.add(p.id);
      out.push({ value: p.id, label: nameOf(p), customIcon: <PersonMark name={p.name} size={20} /> });
    }
    return out;
  }, [filters.people, people, nameOf]);

  const onPeopleChange = (ids: string[]) => {
    const known = new Map<string, PersonChip>();
    for (const p of filters.people) known.set(p.id, p);
    for (const p of people) if (!known.has(p.id)) known.set(p.id, { id: p.id, name: p.name, ...(p.isCurrentUser ? { isCurrentUser: true } : {}) });
    // The server takes at most 20 people per clause; the note below says so, nothing is dropped silently.
    store().setPeople(
      key,
      ids.flatMap((id) => (known.has(id) ? [known.get(id) as PersonChip] : [])).slice(0, MAX_PEOPLE_PER_CLAUSE),
    );
  };

  return (
    <Flex direction="column" gap="3" data-testid="composer-filters-panel">
      <Flex direction="column" gap="1">
        <Text as="p" size="2" weight="medium" style={{ color: 'var(--gray-12)' }}>
          {t('chat.composerFilters.title')}
        </Text>
        <Text as="p" size="1" style={{ color: 'var(--gray-11)' }}>
          {t('chat.composerFilters.helper')}
        </Text>
      </Flex>
      <Flex gap="2" wrap="wrap">
        <FilterDropdown
          label={t('chat.composerFilters.author')}
          pluralLabel={t('chat.composerFilters.authors')}
          icon="person"
          options={personOptions}
          selectedValues={filters.people.map((p) => p.id)}
          onSelectionChange={onPeopleChange}
          searchable
          onSearch={search}
          onPopoverOpenChange={(open) => {
            if (open) search('');
          }}
          isLoadingOptions={loading}
          emptyMessage={message}
        />
      </Flex>
      {atPeopleLimit && (
        <Text as="p" size="1" role="status" style={{ color: 'var(--gray-11)' }}>
          {t('chat.composerFilters.peopleLimit', { count: MAX_PEOPLE_PER_CLAUSE })}
        </Text>
      )}
      {filters.people.length > 0 && (
        <Text as="p" size="1" style={{ color: 'var(--gray-11)' }}>
          {t('chat.composerFilters.noAuthorNote')}
        </Text>
      )}
    </Flex>
  );
}

export interface ComposerFiltersPopoverProps extends ComposerFiltersPanelProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** The control that opens it (the toolbar's Filters button). */
  children: React.ReactNode;
}

export function ComposerFiltersPopover({ open, onOpenChange, agentKey, children }: ComposerFiltersPopoverProps) {
  const { t } = useTranslation();
  return (
    <Popover.Root open={open} onOpenChange={onOpenChange}>
      <Tooltip content={t('chat.composerFilters.tooltip')} side="top">
        <Popover.Trigger>{children}</Popover.Trigger>
      </Tooltip>
      <Popover.Content
        side="top"
        align="end"
        style={{
          width: COMPOSER_PANEL_WIDTH,
          maxWidth: 'calc(100vw - var(--space-6))',
          maxHeight: 'var(--radix-popover-content-available-height)',
          overflowY: 'auto',
          padding: 'var(--space-3)',
        }}
      >
        <ComposerFiltersPanel agentKey={agentKey} />
      </Popover.Content>
    </Popover.Root>
  );
}
