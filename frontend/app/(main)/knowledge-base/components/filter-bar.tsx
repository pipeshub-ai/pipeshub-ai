'use client';

import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Button, Flex, Text } from '@radix-ui/themes';
import { MaterialIcon, FilterDropdown, DateRangePicker, type DateFilterType, type FilterOption } from '@/app/components/ui';
import { pressable } from '@/app/components/ui/pressable';
import { PersonMark } from '@/app/components/ui/person-mark';
import { ConnectorIcon } from '@/app/components/ui/ConnectorIcon';
import { useIsMobile, useIsBelowDesktop } from '@/lib/hooks/use-is-mobile';
import { scrollEdgeFade, useScrollEdges } from '@/lib/hooks/use-scroll-edges';
import { useKnowledgeBaseStore } from '../store';
import { useTranslation } from 'react-i18next';
import { useSearchParams } from 'next/navigation';
import { toast } from '@/lib/store/toast-store';
import type {
  PageViewMode,
  SizeRange,
  IndexingStatus,
  NodeOrigin,
  RecordType,
  KnowledgeBaseFilter,
  AllRecordsFilter,
  KnowledgeHubPerson,
} from '../types';
import { getIndexStatusIcon } from '@/lib/utils/index-status-icon';
import { LapTimerIcon } from '@/app/components/ui/lap-timer-icon';
import { KbSortMenu } from './kb-sort-menu';
import { MAX_AUTHOR_IDS, PARAM_AUTHOR_IDS, PARAM_MODIFIER_IDS, authorIdsOverCap, modifierIdsOverCap } from '../url-params';
import { KnowledgeHubApi } from '../api';
import { useExtraListingChips } from '@/config';
import { extrasKey } from '../listing-extras';
import { authorScopeConnectorIds } from '../utils/author-scope';
import { PEOPLE_LOOKUP_LIMIT } from '@/app/(main)/chat/types';

interface KBFilterBarProps {
  pageViewMode: PageViewMode;
}

type StagedFilter = KnowledgeBaseFilter | AllRecordsFilter;

const NO_EXTRAS: Record<string, string> = {};

function listKey(values?: readonly string[]): string {
  return [...(values ?? [])].sort().join('\u0002');
}

// Empty and omitted values compare equal, and selection order does not.
function managedFilterKey(filter: StagedFilter): string {
  return [
    listKey(filter.recordTypes),
    listKey(filter.indexingStatus),
    listKey(filter.origins),
    listKey(filter.connectorIds),
    listKey(filter.authorIds),
    listKey(filter.modifierIds),
    extrasKey(filter.extra),
    filter.sizeRange ?? '',
    filter.createdAfter ?? '',
    filter.createdBefore ?? '',
    filter.createdDateType ?? '',
    filter.updatedAfter ?? '',
    filter.updatedBefore ?? '',
    filter.updatedDateType ?? '',
  ].join('\u0001');
}

function appliedFilterKey(filter: StagedFilter): string {
  return [
    managedFilterKey(filter),
    listKey(filter.nodeTypes),
    filter.searchQuery ?? '',
  ].join('\u0001');
}

function filterHasValues(filter: StagedFilter): boolean {
  return managedFilterKey(filter).replace(/\u0001/g, '') !== '';
}

/** Two letters find a whole name of two (as in Chinese), three the start of any word; an empty lookup returns only the caller. */
const MIN_AUTHOR_QUERY = 2;

type PersonRole = 'author' | 'editor';

/**
 * A people filter's options (Author, or with `role: 'editor'` Last modified by), from the people lookup, asked only when the filter is opened or typed into. A reply
 * that arrives after a newer query started is dropped, so the list always matches what is typed. People seen in any
 * reply keep their names, so a chosen person stays named after the list moves on.
 */
function usePeopleOptions(role: PersonRole, connectorIds: string[] | undefined) {
  const { t } = useTranslation();
  const noneKey = role === 'editor' ? 'filter.modifiersNone' : 'filter.authorsNone';
  const [people, setPeople] = useState<KnowledgeHubPerson[]>([]);
  // Each row with the scope it was looked up in: a name holds everywhere, `linked` only in that scope.
  const [seen, setSeen] = useState<Record<string, { row: KnowledgeHubPerson; scope: string }>>({});
  const [loading, setLoading] = useState(false);
  const [message, setMessage] = useState<string | undefined>(undefined);
  const [leftOut, setLeftOut] = useState(false);
  const latest = useRef<AbortController | null>(null);
  const scopeKey = (connectorIds ?? []).join(',');

  const search = useCallback(
    (raw: string) => {
      const q = raw.trim();
      latest.current?.abort();
      if (q.length > 0 && q.length < MIN_AUTHOR_QUERY) {
        latest.current = null;
        setPeople([]);
        setLeftOut(false);
        setLoading(false);
        setMessage(t('filter.authorsMinChars'));
        return;
      }
      const controller = new AbortController();
      latest.current = controller;
      setLoading(true);
      setMessage(undefined);
      KnowledgeHubApi.searchAuthors({ q, role, connectorIds: scopeKey ? scopeKey.split(',') : undefined }, controller.signal)
        .then((rows) => {
          if (latest.current !== controller) return;
          setPeople(rows);
          setLeftOut(rows.leftOut === true);
          setSeen((known) => ({ ...known, ...Object.fromEntries(rows.map((row) => [row.id, { row, scope: scopeKey }])) }));
          const none = t(q.length === MIN_AUTHOR_QUERY ? 'chat.composerFilters.peopleTypeMore' : noneKey);
          setMessage(rows.length > 0 ? undefined : rows.leftOut ? `${none} ${t('filter.sourcesLeftOut')}` : none);
        })
        .catch(() => {
          if (latest.current !== controller || controller.signal.aborted) return;
          setPeople([]);
          setLeftOut(false);
          setMessage(t('filter.authorsError'));
        })
        .finally(() => {
          if (latest.current === controller) setLoading(false);
        });
    },
    [scopeKey, role, noneKey, t],
  );

  useEffect(() => () => latest.current?.abort(), []);

  const named = useMemo(
    () => Object.fromEntries(Object.entries(seen).map(([id, { row, scope }]) =>
      [id, scope === scopeKey ? row : { ...row, linked: undefined }])) as Record<string, KnowledgeHubPerson>,
    [seen, scopeKey],
  );

  // Under the names: that there may be more of them, and that someone may be missing.
  const note = [
    people.length >= PEOPLE_LOOKUP_LIMIT ? t('filter.authorsMore', { count: PEOPLE_LOOKUP_LIMIT }) : '',
    leftOut ? t('filter.sourcesLeftOut') : '',
  ].filter(Boolean).join(' ') || undefined;

  return { people, named, loading, message, note, search };
}

export function FilterBar({ pageViewMode }: KBFilterBarProps) {
  const { t } = useTranslation();
  const isMobile = useIsMobile();
  // Below desktop the chips scroll in one row instead of wrapping a lone chip.
  const scrollRow = useIsBelowDesktop();
  const scrollerRef = useRef<HTMLDivElement>(null);
  const edges = useScrollEdges(scrollerRef);
  const {
    // Collections mode state and actions
    filter,
    setFilter,
    clearFilter,
    // All Records mode state and actions
    allRecordsFilter,
    setAllRecordsFilter,
    clearAllRecordsFilter,
    // Table data for available filters
    tableData,
    allRecordsTableData,
    // Sort (shared with the sortable column headers)
    sort,
    setSort,
    allRecordsSort,
    setAllRecordsSort,
    categorizedNodes,
  } = useKnowledgeBaseStore();
  const searchParams = useSearchParams();
  const rawAuthorIds = searchParams?.get(PARAM_AUTHOR_IDS) ?? null;
  const rawModifierIds = searchParams?.get(PARAM_MODIFIER_IDS) ?? null;

  const isCollectionsMode = pageViewMode === 'collections';

  // Applied filter (what the table is showing). Edits stay in `draft` until Apply.
  const activeFilter = isCollectionsMode ? filter : allRecordsFilter;
  const appliedKey = `${isCollectionsMode ? 'collections' : 'all-records'}:${appliedFilterKey(activeFilter)}`;
  const activeFilterRef = useRef(activeFilter);
  activeFilterRef.current = activeFilter;
  const [draft, setDraft] = useState<StagedFilter>(activeFilter);

  // URL hydration, sidebar selection, mode switch, and Clear replace the draft.
  useEffect(() => {
    setDraft(activeFilterRef.current);
  }, [appliedKey]);

  const updateFilter = (patch: Partial<KnowledgeBaseFilter> | Partial<AllRecordsFilter>) => {
    setDraft((current) => ({ ...current, ...patch }));
  };

  const applyFilters = () => {
    if (isCollectionsMode) setFilter(draft as KnowledgeBaseFilter);
    else setAllRecordsFilter(draft as AllRecordsFilter);
  };

  const resetFilter = () => {
    if (isCollectionsMode) clearFilter();
    else clearAllRecordsFilter();
    setDraft({});
  };

  const isDirty = managedFilterKey(draft) !== managedFilterKey(activeFilter);

  // An edition's own chips (none in this one), after Author. They edit the staged filter's extra parameters.
  const extraChips = useExtraListingChips({
    bag: isCollectionsMode ? NO_EXTRAS : (draft.extra ?? NO_EXTRAS),
    setBag: (next) => updateFilter({ extra: Object.keys(next).length > 0 ? next : undefined }),
    rows: (isCollectionsMode ? tableData : allRecordsTableData)?.items,
  });

  // Get available filters from store (returned by API)
  const availableFilters = isCollectionsMode
    ? tableData?.filters?.available
    : allRecordsTableData?.filters?.available;

  // Helper to get icon for record type
  const getIconForRecordType = (recordType: string): string => {
    const iconMap: Record<string, string> = {
      FILE: 'description',
      DRIVE: 'add_to_drive',
      WEBPAGE: 'language',
      DATABASE: 'storage',
      DATASOURCE: 'dataset',
      MESSAGE: 'chat',
      MAIL: 'mail',
      GROUP_MAIL: 'mark_email_unread',
      TICKET: 'confirmation_number',
      COMMENT: 'comment',
      INLINE_COMMENT: 'mode_comment',
      CONFLUENCE_PAGE: 'article',
      CONFLUENCE_BLOGPOST: 'rss_feed',
      SHAREPOINT_PAGE: 'web',
      SHAREPOINT_LIST: 'list',
      SHAREPOINT_LIST_ITEM: 'list_alt',
      SHAREPOINT_DOCUMENT_LIBRARY: 'library_books',
      LINK: 'link',
      PROJECT: 'work',
      OTHERS: 'more_horiz',
    };
    return iconMap[recordType] || 'description';
  };

  // Helper to get icon color for indexing status
  const getColorForStatus = (status: string): string => {
    const colorMap: Record<string, string> = {
      COMPLETED: 'var(--accent-11)',
      IN_PROGRESS: 'var(--slate-11)',
      FAILED: 'var(--red-11)',
      NOT_STARTED: 'var(--sky-11)',
      QUEUED: 'var(--blue-11)',
      PAUSED: 'var(--slate-11)',
      FILE_TYPE_NOT_SUPPORTED: 'var(--amber-11)',
      AUTO_INDEX_OFF: 'var(--slate-11)',
      EMPTY: 'var(--slate-11)',
      ENABLE_MULTIMODAL_MODELS: 'var(--slate-11)',
      PASSWORD_PROTECTED: 'var(--amber-11)',
      CONNECTOR_DISABLED: 'var(--slate-11)',
    };
    return colorMap[status] || 'var(--slate-11)';
  };

  // Dynamic type options from API
  const typeOptions = useMemo(() => {
    if (!availableFilters?.recordTypes) return [];
    return availableFilters.recordTypes.map((opt) => ({
      value: opt.id,
      label: opt.label,
      icon: getIconForRecordType(opt.id),
    }));
  // Dep: whole `availableFilters` — React Compiler (react-hooks/preserve-manual-memoization)
  // disagrees with optional-chained field deps like [availableFilters?.recordTypes].
  }, [availableFilters]);

  // Dynamic status options from API
  const statusOptions = useMemo(() => {
    if (!availableFilters?.indexingStatus) return [];
    return availableFilters.indexingStatus.map((opt) => ({
      value: opt.id,
      label: opt.label,
      icon: getIndexStatusIcon(opt.id),
      iconColor: getColorForStatus(opt.id),
      ...(opt.id === 'IN_PROGRESS' && {
        customIcon: <LapTimerIcon size={20} color={getColorForStatus(opt.id)}/>,
      }),
    }));
  }, [availableFilters]);

  // Dynamic source options from API (All Records only - origins only)
  const sourceOptions = useMemo(() => {
    if (!availableFilters?.origins) return [];
    return availableFilters.origins.map((opt) => ({
      value: opt.id,
      label: opt.id === 'COLLECTION' ? 'Collections' : opt.label,
      icon: opt.id === 'COLLECTION' ? 'folder' : 'cloud',
    }));
  }, [availableFilters]);

  const connectorOptions = useMemo(() => {
    if (!availableFilters?.connectors) return [];
    return availableFilters.connectors.map((opt) => ({
      value: opt.id,
      label: opt.label,
      customIcon: (
        <span aria-hidden style={{ display: 'inline-flex', flexShrink: 0 }}>
          <ConnectorIcon type={opt.connectorType || 'generic'} size={16} />
        </span>
      ),
    }));
  }, [availableFilters]);

  // The Author options come from the people lookup, kept to the source being viewed, and only once the filter is
  // opened or typed into: a listing never reads them. A selected id no reply has named, such as one from a link,
  // gets a neutral label so the chip never prints the raw id.
  const authorScope = authorScopeConnectorIds({
    isCollectionsMode,
    breadcrumbs: (isCollectionsMode ? tableData : allRecordsTableData)?.breadcrumbs,
    collectionIds: [...(categorizedNodes?.shared ?? []), ...(categorizedNodes?.private ?? [])].map((node) => node.id),
    urlKbId: searchParams?.get('kbId'),
    urlNodeType: searchParams?.get('nodeType'),
    urlNodeId: searchParams?.get('nodeId'),
    connectorIds: activeFilter.connectorIds,
  });
  const authorLookup = usePeopleOptions('author', authorScope);
  const modifierLookup = usePeopleOptions('editor', authorScope);
  const authorPeople = authorLookup.people;
  const modifierPeople = modifierLookup.people;
  // People the listed rows already name: the reader can see them, so a chosen id is named before the lookup runs.
  const listedItems = (isCollectionsMode ? tableData : allRecordsTableData)?.items;
  const listedAuthors = useMemo(() => {
    const byId: Record<string, KnowledgeHubPerson> = {};
    for (const item of listedItems ?? []) {
      for (const person of [item.lastModifiedBy, item.author]) {
        if (person?.id && person.name?.trim()) byId[person.id] = person;
      }
    }
    return byId;
  }, [listedItems]);
  const draftAuthorIds = draft.authorIds;
  const appliedAuthorIds = activeFilter.authorIds;
  const draftModifierIds = draft.modifierIds;
  const appliedModifierIds = activeFilter.modifierIds;
  const buildPeopleOptions = (
    people: KnowledgeHubPerson[],
    named: Record<string, KnowledgeHubPerson>,
    draftIds: string[] | undefined,
    appliedIds: string[] | undefined,
  ): FilterOption[] => {
    const label = (person: KnowledgeHubPerson) =>
      person.isCurrentUser ? t('filter.authorYou', { name: person.name }) : (person.name as string);
    const chosen = [...new Set([...(draftIds ?? []), ...(appliedIds ?? [])])];
    const seen = new Set<string>(chosen);
    const option = (id: string, person: KnowledgeHubPerson | undefined): FilterOption =>
      person?.name?.trim()
        ? {
            value: id,
            label: label(person),
            customIcon: <PersonMark name={person.name} size={16} />,
            ...(person.linked === false
              ? { group: t('filter.otherMembers'), groupNote: t('filter.otherMembersNote') }
              : {}),
          }
        : { value: id, label: t('filter.authorUnlisted') };
    // Chosen people stay listed (and named) whatever the current lookup returns, first in their group.
    const chosenOptions = chosen.map((id) => option(id, named[id] ?? listedAuthors[id]));
    const listed = people
      .filter((person) => !seen.has(person.id) && person.name?.trim())
      .map((person) => option(person.id, person));
    const options = [...chosenOptions, ...listed];
    // Members with nothing you can read here come after the matching people, under their own heading.
    return [...options.filter((o) => !o.group), ...options.filter((o) => o.group)];
  };
  const authorOptions = useMemo(
    () => buildPeopleOptions(authorPeople, authorLookup.named, draftAuthorIds, appliedAuthorIds),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [authorPeople, authorLookup.named, listedAuthors, draftAuthorIds, appliedAuthorIds, t],
  );
  const modifierOptions = useMemo(
    () => buildPeopleOptions(modifierPeople, modifierLookup.named, draftModifierIds, appliedModifierIds),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [modifierPeople, modifierLookup.named, listedAuthors, draftModifierIds, appliedModifierIds, t],
  );

  // A link that names more authors than the filter keeps: say that only the first ones apply.
  useEffect(() => {
    if (!isCollectionsMode && authorIdsOverCap(rawAuthorIds)) toast.info(t('filter.authorsLimit', { max: MAX_AUTHOR_IDS }));
  }, [isCollectionsMode, rawAuthorIds, t]);
  useEffect(() => {
    if (!isCollectionsMode && modifierIdsOverCap(rawModifierIds)) toast.info(t('filter.modifiersLimit', { max: MAX_AUTHOR_IDS }));
  }, [isCollectionsMode, rawModifierIds, t]);

  // Common size options (hardcoded - not from API)
  const SIZE_OPTIONS = [
    { value: 'lt1mb', label: t('filter.lt1mb') },
    { value: '1to10mb', label: t('filter.1to10mb') },
    { value: '10to100mb', label: t('filter.10to100mb') },
  ];

  // Unified handlers — work for both modes via updateFilter
  const handleTypeChange = (values: string[]) => updateFilter({ recordTypes: values as RecordType[] });

  const handleStatusChange = (values: string[]) => updateFilter({ indexingStatus: values as IndexingStatus[] });

  const handleSourceChange = (values: string[]) => updateFilter({ origins: values as NodeOrigin[] });

  const handleConnectorChange = (values: string[]) =>
    updateFilter({ connectorIds: values });

  const handleAuthorChange = (values: string[]) => {
    if (values.length > MAX_AUTHOR_IDS) toast.info(t('filter.authorsLimit', { max: MAX_AUTHOR_IDS }));
    updateFilter({ authorIds: values.slice(0, MAX_AUTHOR_IDS) });
  };

  const handleModifierChange = (values: string[]) => {
    if (values.length > MAX_AUTHOR_IDS) toast.info(t('filter.modifiersLimit', { max: MAX_AUTHOR_IDS }));
    updateFilter({ modifierIds: values.slice(0, MAX_AUTHOR_IDS) });
  };

  const handleSizeChange = (values: string[]) => updateFilter({ sizeRange: values[0] as SizeRange | undefined });

  const handleCreatedDateApply = (
    startDate: string,
    endDate: string | undefined,
    dateType: DateFilterType
  ) => {
    updateFilter({
      createdAfter: dateType === 'before' ? undefined : startDate,
      createdBefore: dateType === 'after' ? undefined
        : dateType === 'on' ? startDate
        : endDate || startDate,
      createdDateType: dateType,
    });
  };

  const handleCreatedDateClear = () => {
    updateFilter({ createdAfter: undefined, createdBefore: undefined, createdDateType: undefined });
  };

  const handleUpdatedDateApply = (
    startDate: string,
    endDate: string | undefined,
    dateType: DateFilterType
  ) => {
    updateFilter({
      updatedAfter: dateType === 'before' ? undefined : startDate,
      updatedBefore: dateType === 'after' ? undefined
        : dateType === 'on' ? startDate
        : endDate || startDate,
      updatedDateType: dateType,
    });
  };

  const handleUpdatedDateClear = () => {
    updateFilter({ updatedAfter: undefined, updatedBefore: undefined, updatedDateType: undefined });
  };

  const hasAnyFilter = filterHasValues(draft) || filterHasValues(activeFilter);

  const actions = (
    <>
      {isDirty && (
        <Button
          type="button"
          size="1"
          variant="solid"
          onClick={applyFilters}
          style={{
            height: '26px',
            minHeight: isMobile ? '44px' : undefined,
            cursor: 'pointer',
          }}
        >
          {t('filter.applyFilters')}
        </Button>
      )}

      {/* Clear Filter */}
      {hasAnyFilter && (
        <Flex
          align="center"
          gap="1"
          {...pressable(resetFilter)}
          style={{
            height: 32,
            padding: '0 8px',
            cursor: 'pointer',
          }}
        >
          <MaterialIcon name="close" size={14} color="var(--neutral-11)" />
          <Text size="2" style={{ color: 'var(--neutral-11)', fontWeight: 400, lineHeight: '20px', whiteSpace: 'nowrap' }}>
            {t('filter.clearFilter')}
          </Text>
        </Flex>
      )}
    </>
  );

  const scroller = (
    <Flex
      ref={scrollerRef}
      align="center"
      gap="2"
      className={scrollRow ? 'kb-filter-bar-mobile no-scrollbar' : undefined}
      data-testid="kb-filter-chips"
      data-more-start={scrollRow && edges.start ? 'true' : undefined}
      data-more-end={scrollRow && edges.end ? 'true' : undefined}
      style={
        scrollRow
          ? { flex: 1, minWidth: 0, overflowX: 'auto', flexWrap: 'nowrap', ...scrollEdgeFade(edges) }
          : {
              minHeight: 0,
              padding: '8px 16px',
              borderBottom: '1px solid var(--olive-3)',
              backgroundColor: 'var(--olive-2)',
              backdropFilter: 'var(--frost-filter-subtle)',
              flexWrap: 'wrap',
            }
      }
    >
      {!isMobile && <MaterialIcon name="filter_list" size={16} color="var(--neutral-11)" />}

      {/* Type Filter */}
      <FilterDropdown
        label={t('filter.type')}
        icon="source"
        options={typeOptions}
        selectedValues={draft.recordTypes || []}
        onSelectionChange={handleTypeChange}
        disabled={typeOptions.length === 0}
        searchable
        pluralLabel={t('filter.types')}
      />

      {/* Status Filter */}
      <FilterDropdown
        label={t('filter.status')}
        icon="contrast"
        options={statusOptions}
        selectedValues={draft.indexingStatus || []}
        onSelectionChange={handleStatusChange}
        disabled={statusOptions.length === 0}
        pluralLabel={t('filter.statuses')}
      />

      {/* Source Filter — All Records mode only */}
      {!isCollectionsMode && (
        <FilterDropdown
          label={t('filter.source')}
          icon="cloud_upload"
          options={sourceOptions}
          selectedValues={draft.origins || []}
          onSelectionChange={handleSourceChange}
          searchable
          disabled={sourceOptions.length === 0}
          pluralLabel={t('filter.sources')}
        />
      )}

      {/* Connector instances — All Records only */}
      {!isCollectionsMode && (
        <FilterDropdown
          label={t('filter.connector')}
          icon="hub"
          options={connectorOptions}
          selectedValues={draft.connectorIds || []}
          onSelectionChange={handleConnectorChange}
          searchable
          disabled={
            connectorOptions.length === 0 && (draft.connectorIds?.length ?? 0) === 0
          }
          pluralLabel={t('filter.connectors', { defaultValue: 'Connectors' })}
        />
      )}

      {/* Author: All records only. An uploaded file carries no author edge (only its uploader as creator), so in
          Collections the filter could only ever list nothing. */}
      {!isCollectionsMode && (
        <FilterDropdown
          label={t('filter.author')}
          icon="person"
          options={authorOptions}
          selectedValues={draft.authorIds || []}
          onSelectionChange={handleAuthorChange}
          searchable
          onSearch={authorLookup.search}
          onPopoverOpenChange={(open) => {
            if (open) authorLookup.search('');
          }}
          isLoadingOptions={authorLookup.loading}
          emptyMessage={authorLookup.message}
          listNote={authorLookup.note}
          pluralLabel={t('filter.authors')}
        />
      )}

      {/* Last modified by: All records only, for the same reason as Author (an upload carries no last-editor edge). */}
      {!isCollectionsMode && (
        <FilterDropdown
          label={t('filter.modifier')}
          icon="edit"
          options={modifierOptions}
          selectedValues={draft.modifierIds || []}
          onSelectionChange={handleModifierChange}
          searchable
          onSearch={modifierLookup.search}
          onPopoverOpenChange={(open) => {
            if (open) modifierLookup.search('');
          }}
          isLoadingOptions={modifierLookup.loading}
          emptyMessage={modifierLookup.message}
          listNote={modifierLookup.note}
          pluralLabel={t('filter.modifiers')}
        />
      )}

      {/* An edition's own chips: All records only, like Author */}
      {!isCollectionsMode && extraChips}

      {/* Size Filter */}
      <FilterDropdown
        label={t('filter.size')}
        icon="layers"
        options={SIZE_OPTIONS}
        selectedValues={draft.sizeRange ? [draft.sizeRange] : []}
        onSelectionChange={handleSizeChange}
        pluralLabel={t('filter.sizes')}
        selectionMode="single"
      />

      {/* Date Created Filter */}
      <DateRangePicker
        label={t('filter.dateCreated')}
        icon="calendar_today"
        startDate={draft.createdAfter}
        endDate={draft.createdBefore}
        dateType={draft.createdDateType}
        onApply={handleCreatedDateApply}
        onClear={handleCreatedDateClear}
        defaultDateType="between"
      />

      {/* Last Updated Filter */}
      <DateRangePicker
        label={t('filter.lastUpdated')}
        icon="calendar_today"
        startDate={draft.updatedAfter}
        endDate={draft.updatedBefore}
        dateType={draft.updatedDateType}
        onApply={handleUpdatedDateApply}
        onClear={handleUpdatedDateClear}
        defaultDateType="between"
      />

      {/* Sort applies at once, like the column headers; it follows the last filter */}
      <KbSortMenu
        value={isCollectionsMode ? sort : allRecordsSort}
        onChange={(next) => (isCollectionsMode ? setSort(next) : setAllRecordsSort(next))}
      />

      {!scrollRow && actions}
    </Flex>
  );

  if (!scrollRow) return scroller;

  // Apply and Clear stay outside the scroller so they never slide off-screen.
  return (
    <Flex
      align="center"
      gap="2"
      style={{
        minHeight: 0,
        padding: isMobile ? 'var(--space-2)' : '8px 16px',
        borderBottom: '1px solid var(--olive-3)',
        backgroundColor: 'var(--olive-2)',
        backdropFilter: 'var(--frost-filter-subtle)',
      }}
    >
      {scroller}
      {(isDirty || hasAnyFilter) && (
        <Flex align="center" gap="2" style={{ flexShrink: 0 }}>
          {actions}
        </Flex>
      )}
    </Flex>
  );
}
