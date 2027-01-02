'use client';

import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Button, Flex, IconButton, Popover, SegmentedControl, Text, TextField, Tooltip } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { DateRangePicker, type DateFilterType } from '@/app/components/ui';
import { PersonMark } from '@/app/components/ui/person-mark';
import { useComposerFilterGroups, type ComposerFilterGroup } from '@/config';
import type { ChatKnowledgeFilters } from '@/chat/types';
import {
  MAX_PEOPLE_PER_CLAUSE,
  composerValueCount,
  hasDate,
  type ComposerDateField,
  useComposerFiltersStore,
  type PersonChip,
} from '@/chat/stores/composer-filters-store';
import { PEOPLE_LOOKUP_LIMIT, type PersonOption } from '@/chat/types';
import { toast } from '@/lib/store/toast-store';
import { COMPOSER_PANEL_WIDTH } from './constants';
import { holdUndoToast, releaseUndoToast, useComposerFilters } from './use-composer-filters';
import { useToolsOutsideFilters } from './use-tools-outside-filters';
import { takeFiltersViewRequest, useFiltersNav } from './composer-filters-nav';
import { HIT_LIMIT, MIN_QUERY, combineStatus, rankPeople, usePeopleOptions, type PeopleRole } from './use-people-options';
import { andMore, dateMode, dateWords, peopleWords, personName } from './filter-words';
import { Group, Loading, Message, OptionRow, ShowAllRow } from './option-row';
import { KindRows, type KindRow } from './kind-rows';


/**
 * Today's date in UTC: the server reads a date bound as a UTC day and refuses an After bound later than now, so a
 * person east of UTC who picks their own "today" early in the day would otherwise send tomorrow's date.
 */
export const todayUtc = (now: Date = new Date()): string => now.toISOString().slice(0, 10);

const HOME = 'home';
const GROUP_PREFIX = 'group:';
const kindId = (view: string) => `composer-filter-kind-${view.replace(':', '-')}`;

/** One row the keys can reach: a tick, or a step into another view. */
interface NavOption {
  id: string;
  activate: () => void;
}

export interface ComposerFiltersPanelProps {
  /** The agent whose knowledge the lookup stays inside; none in the assistant. */
  agentKey?: string | null;
  /** What the composer has picked from the apps panel, for kinds that depend on it. */
  selection?: ChatKnowledgeFilters;
  /**
   * The panel sits in a box that bounds its height (the popover): the box is one height for every view and the list
   * is the one thing that scrolls. Left off, the panel takes the height it needs and its host scrolls (the phone sheet).
   */
  bounded?: boolean;
  /** The host already shows the title (the phone sheet), so the home view leaves its own out. */
  hideTitle?: boolean;
}

/**
 * "Answer only from": a home view with one row per kind of filter (Author, Last modified by, Date, and any kind a build
 * adds), and a view of its own for each. Typing on home searches people and the extra kinds at once and groups the hits
 * by kind, so every tick says which kind it sets.
 */
export function ComposerFiltersPanel({ agentKey, selection, bounded = false, hideTitle = false }: ComposerFiltersPanelProps) {
  const { t, i18n } = useTranslation();
  const { key, filters } = useComposerFilters();
  const toolsOutside = useToolsOutsideFilters(agentKey);
  const store = useComposerFiltersStore.getState;
  // A chip opens the filters on its own kind: the ask is left in the nav store and read here.
  const [view, setView] = useState<string>(() => useFiltersNav.getState().request ?? HOME);
  const [query, setQuery] = useState('');
  const [activeId, setActiveId] = useState<string | null>(null);
  const [dateFieldChoice, setDateFieldChoice] = useState<ComposerDateField>('created');
  const dateField = filters.date?.field ?? dateFieldChoice;
  const comeFrom = useRef<string | null>(null);
  const groupLabel = useRef('');
  const dateRef = useRef<HTMLDivElement>(null);

  const onHome = view === HOME;
  const typedHome = onHome && query.trim() !== '';
  const peopleRole: PeopleRole = view === 'editor' ? 'editor' : 'author';
  const peopleView = view === 'author' || view === 'editor';
  // Typing on home asks for both fields: a person who only edited records is no author, so one answer cannot serve both.
  const authorLookup = usePeopleOptions({ agentKey, query, role: 'author', enabled: view === 'author' || typedHome });
  const editorLookup = usePeopleOptions({ agentKey, query, role: 'editor', enabled: view === 'editor' || typedHome });
  const lookup = peopleRole === 'editor' ? editorLookup : authorLookup;
  const { people } = lookup;
  const homeStatus = combineStatus(authorLookup.status, editorLookup.status);
  const status = typedHome ? homeStatus : lookup.status;
  const retry = () => {
    authorLookup.retry();
    editorLookup.retry();
  };
  const extras = useComposerFilterGroups({ query, open: true, selection });

  const openView = useCallback((next: string, carryQuery = false) => {
    comeFrom.current = next;
    setView(next);
    if (!carryQuery) setQuery('');
    setActiveId(null);
  }, []);
  const goHome = () => {
    setView(HOME);
    setQuery('');
    // The row you came from is the highlighted one.
    setActiveId(comeFrom.current ? kindId(comeFrom.current) : null);
  };
  const goHomeRef = useRef(goHome);
  goHomeRef.current = goHome;

  const request = useFiltersNav((s) => s.request);
  useEffect(() => {
    if (request === null) return;
    const next = takeFiltersViewRequest();
    if (next) openView(next);
  }, [request, openView]);

  // Escape steps back one view; the popover asks before it closes.
  useEffect(() => {
    if (onHome) return undefined;
    useFiltersNav.setState({
      stepBack: () => {
        goHomeRef.current();
        return true;
      },
    });
    return () => useFiltersNav.setState({ stepBack: null });
  }, [onHome]);

  // The date view has no field: focus lands on its segmented control.
  useEffect(() => {
    if (view !== 'date') return;
    dateRef.current?.querySelector<HTMLElement>('[role="radio"][aria-checked="true"]')?.focus();
  }, [view]);

  const nameOf = useCallback((p: { name: string; isCurrentUser?: boolean }) => personName(p, t), [t]);

  const chosenFor = (role: PeopleRole) => (role === 'editor' ? filters.modifiers : filters.people);
  const readChosen = (role: PeopleRole) => (role === 'editor' ? store().get(key).modifiers : store().get(key).people);
  const setChosen = (role: PeopleRole, next: PersonChip[]) =>
    role === 'editor' ? store().setModifiers(key, next) : store().setPeople(key, next);
  const chosen = chosenFor(peopleRole);
  const atPeopleLimit = chosen.length >= MAX_PEOPLE_PER_CLAUSE;
  const chosenIds = useMemo(() => new Set(chosen.map((p) => p.id)), [chosen]);

  // You first, then the others in the order the server sent them. Members with nothing you can read here go last.
  const authorRanked = useMemo(() => rankPeople(authorLookup.people), [authorLookup.people]);
  const editorRanked = useMemo(() => rankPeople(editorLookup.people), [editorLookup.people]);
  const { peopleRows, linkedRows, memberRows } = peopleRole === 'editor' ? editorRanked : authorRanked;
  const hitsOf = (role: PeopleRole) => (role === 'editor' ? editorRanked.hits : authorRanked.hits);

  const togglePerson = (role: PeopleRole, p: PersonOption) => {
    const current = readChosen(role);
    if (current.some((c) => c.id === p.id)) {
      setChosen(role, current.filter((c) => c.id !== p.id));
      return;
    }
    // The server takes at most 20 people per clause; the line below the list says so, nothing is dropped silently.
    if (current.length >= MAX_PEOPLE_PER_CLAUSE) return;
    setChosen(role, [...current, { id: p.id, name: p.name, ...(p.isCurrentUser ? { isCurrentUser: true } : {}) }]);
  };

  const optionId = (role: PeopleRole, p: PersonOption) => `composer-filter-opt-${role}-${p.id}`;
  const personRow = (role: PeopleRole, p: PersonOption) => {
    const ticked = readChosenSnapshot(role).has(p.id);
    const id = optionId(role, p);
    return (
      <OptionRow
        key={p.id}
        id={id}
        label={nameOf(p)}
        icon={<PersonMark name={p.name || t('chat.composerFilters.unnamedPerson')} size={20} />}
        checked={ticked}
        disabled={!ticked && chosenFor(role).length >= MAX_PEOPLE_PER_CLAUSE}
        active={active?.id === id}
        onToggle={() => togglePerson(role, p)}
        onHover={() => setActiveId(id)}
      />
    );
  };
  const readChosenSnapshot = (role: PeopleRole) => new Set(chosenFor(role).map((c) => c.id));

  const activeGroup: ComposerFilterGroup | undefined = view.startsWith(GROUP_PREFIX)
    ? extras.groups.find((g) => `${GROUP_PREFIX}${g.key}` === view)
    : undefined;
  if (activeGroup) groupLabel.current = activeGroup.label;

  const groupOptions = (g: ComposerFilterGroup): NavOption[] =>
    g.disabled
      ? []
      : g.rows.map((r) => ({ id: `composer-filter-opt-${g.key}-${r.id}`, activate: () => g.onToggle(r.id) }));

  const groupChosen = (g: ComposerFilterGroup): string[] => g.chosenLabels ?? g.rows.filter((r) => r.checked).map((r) => r.label);
  const clearGroup = (g: ComposerFilterGroup) => {
    if (g.clear) g.clear();
    else g.rows.filter((r) => r.checked).forEach((r) => g.onToggle(r.id));
  };

  const kindRows: KindRow[] = [
    {
      view: 'author',
      id: kindId('author'),
      icon: 'person',
      label: t('chat.composerFilters.author'),
      value: peopleWords(filters.people, t),
      any: t('chat.composerFilters.anyone'),
      clear: () => store().setPeople(key, []),
    },
    {
      view: 'editor',
      id: kindId('editor'),
      icon: 'edit',
      label: t('chat.composerFilters.lastModifiedBy'),
      value: peopleWords(filters.modifiers, t),
      any: t('chat.composerFilters.anyone'),
      clear: () => store().setModifiers(key, []),
    },
    {
      view: 'date',
      id: kindId('date'),
      icon: 'calendar_today',
      label: t('chat.composerFilters.dateGroup'),
      value: hasDate(filters.date) ? dateWords(filters.date, t, i18n.language).text : null,
      any: t('chat.composerFilters.anyDate'),
      clear: () => store().setDate(key, undefined),
    },
    ...extras.groups.map((g) => {
      const names = groupChosen(g);
      return {
        view: `${GROUP_PREFIX}${g.key}`,
        id: kindId(`${GROUP_PREFIX}${g.key}`),
        icon: g.icon ?? 'filter_list',
        label: g.label,
        value: names.length > 0 ? andMore(names[0], names.length, t) : null,
        any: g.status === 'loading' ? t('common.loading') : (g.anyLabel ?? t('chat.composerFilters.anyValue')),
        clear: () => clearGroup(g),
      };
    }),
  ];

  const options: NavOption[] = useMemo(() => {
    if (onHome && !typedHome) return kindRows.map((r) => ({ id: r.id, activate: () => openView(r.view) }));
    if (typedHome) {
      const out: NavOption[] = [];
      if (status === 'ready') {
        for (const role of ['author', 'editor'] as const) {
          const roleHits = hitsOf(role);
          for (const p of roleHits) out.push({ id: optionId(role, p), activate: () => togglePerson(role, p) });
          if (roleHits.length > 0) out.push({ id: `composer-filter-showall-${role}`, activate: () => openView(role, true) });
        }
      }
      for (const g of extras.groups) out.push(...groupOptions(g));
      return out;
    }
    if (peopleView) {
      return [...linkedRows, ...memberRows].map((p) => ({ id: optionId(peopleRole, p), activate: () => togglePerson(peopleRole, p) }));
    }
    return activeGroup ? groupOptions(activeGroup) : [];
    // `kindRows` is rebuilt each render from the values below.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [onHome, typedHome, view, status, authorRanked, editorRanked, linkedRows, memberRows, extras.groups, filters, key, peopleRole, activeGroup, t]);

  const active = options.find((o) => o.id === activeId) ?? options[0] ?? null;
  // The field keeps focus, so the list does not follow the highlight by itself: after a key move, bring the row in.
  const scrollToActive = useRef(false);
  useEffect(() => {
    if (!scrollToActive.current || !activeId) return;
    scrollToActive.current = false;
    document.getElementById(activeId)?.scrollIntoView?.({ block: 'nearest' });
  }, [activeId]);
  const move = (delta: 1 | -1) => {
    if (options.length === 0) return;
    const at = active ? options.indexOf(active) : -1;
    scrollToActive.current = true;
    setActiveId(options[(at + delta + options.length) % options.length].id);
  };

  const total = composerValueCount(filters) + extras.chosen.length;

  /** Backspace on an empty field takes off the last value of the kind you are in. */
  const removeLast = (): boolean => {
    if (peopleView) {
      const current = readChosen(peopleRole);
      if (current.length === 0) return false;
      setChosen(peopleRole, current.slice(0, -1));
      return true;
    }
    if (activeGroup && !activeGroup.disabled) {
      const ticked = activeGroup.rows.filter((r) => r.checked);
      if (ticked.length === 0) return false;
      activeGroup.onToggle(ticked[ticked.length - 1].id);
      return true;
    }
    return false;
  };

  const onKeyDown = (e: React.KeyboardEvent<HTMLInputElement>) => {
    // The Enter that confirms an IME composition belongs to the input method (some browsers report it as keyCode 229).
    if (e.nativeEvent.isComposing || e.keyCode === 229) return;
    const empty = query === '';
    let handled = true;
    if (e.key === 'ArrowDown') move(1);
    else if (e.key === 'ArrowUp') move(-1);
    else if (e.key === 'Enter') active?.activate();
    else if (e.key === 'ArrowRight' && empty && onHome && active) active.activate();
    else if (e.key === 'ArrowLeft' && empty && !onHome) goHome();
    // With nothing typed a space cannot be part of a name, so it acts on the row; once you type, it is a space.
    else if (e.key === ' ' && empty && active) active.activate();
    else if (e.key === 'Backspace' && empty && removeLast()) handled = true;
    else handled = false;
    // A key the field handled is the field's alone: the composer's own key handlers never see it, and Enter never sends.
    if (handled) {
      e.preventDefault();
      e.stopPropagation();
    }
  };

  const clearAll = () => {
    const before = store().get(key);
    const undoExtras = extras.clearAll();
    store().clear(key);
    setActiveId(null);
    const toastId = toast.success(t('chat.composerFilters.cleared'), {
      description: extras.clearedDescription ?? t('chat.composerFilters.clearedDescription'),
      action: {
        label: t('common.undo'),
        onClick: () => {
          releaseUndoToast();
          store().setPeople(key, before.people);
          store().setModifiers(key, before.modifiers);
          store().setDate(key, before.date);
          if (before.others?.length) store().setOthers(key, before.others);
          undoExtras();
        },
      },
    });
    if (toastId) holdUndoToast(toastId);
  };

  const peopleMessage = (() => {
    if (status === 'short') return t('chat.composerFilters.peopleMinChars');
    if (status === 'error') return t('chat.composerFilters.peopleError');
    const none = typedHome
      ? authorRanked.hits.length === 0 && editorRanked.hits.length === 0
      : linkedRows.length === 0 && memberRows.length === 0;
    if (status === 'ready' && none) {
      return t(query.trim().length === MIN_QUERY ? 'chat.composerFilters.peopleTypeMore' : 'chat.composerFilters.peopleNone');
    }
    return undefined;
  })();
  // A full page from the lookup: there may be more people than are listed.
  const moreNote = status === 'ready' && people.length >= PEOPLE_LOOKUP_LIMIT && (
    <Text as="p" size="1" color="gray" data-testid="composer-filter-people-more" style={{ padding: 'var(--space-1) var(--space-2)' }}>
      {t('chat.composerFilters.peopleMore', { count: PEOPLE_LOOKUP_LIMIT })}
    </Text>
  );

  // Someone may be missing from the list, and a member shown as having nothing here may have something.
  const leftOutNote = status === 'ready' && (peopleView ? people.leftOut : authorLookup.people.leftOut || editorLookup.people.leftOut) && (
    <Text as="p" size="1" color="gray" data-testid="composer-filter-people-left-out" style={{ padding: 'var(--space-1) var(--space-2)' }}>
      {t('filter.sourcesLeftOut')}
    </Text>
  );

  // The picker's modes become bounds the way the collections page maps them: On is one day on both sides.
  const applyDate = (start: string, end: string | undefined, type: DateFilterType) => {
    const today = todayUtc();
    const upTo = (day: string) => (day > today ? today : day);
    store().setDate(key, {
      field: dateField,
      ...(type === 'before' ? {} : { after: upTo(start) }),
      ...(type === 'after' ? {} : { before: type === 'on' ? upTo(start) : upTo(end || start) }),
    });
  };
  const dateRefused = useComposerFiltersStore((s) => s.dateRefused[key]);
  const chooseDateField = (field: ComposerDateField) => {
    setDateFieldChoice(field);
    const d = store().get(key).date;
    // Changing the field is a new choice: the bounds a replayed turn carried on the other field go.
    if (d) store().setDate(key, { field, ...(d.after ? { after: d.after } : {}), ...(d.before ? { before: d.before } : {}) });
  };
  const pickerMode = filters.date ? dateMode(filters.date) : undefined;

  const viewLabel =
    view === 'author'
      ? t('chat.composerFilters.author')
      : view === 'editor'
        ? t('chat.composerFilters.lastModifiedBy')
        : view === 'date'
          ? t('chat.composerFilters.dateGroup')
          : groupLabel.current;
  const searchLabel = peopleView
    ? t('chat.composerFilters.searchPeople')
    : activeGroup || view.startsWith(GROUP_PREFIX)
      ? (activeGroup?.searchLabel ?? t('chat.composerFilters.searchIn', { kind: viewLabel }))
      : (extras.searchLabel ?? t('chat.composerFilters.searchPeople'));

  const renderGroup = (g: ComposerFilterGroup) => (
    <Group key={g.key} label={g.label} id={`composer-filter-group-${g.key}`}>
      {g.status === 'loading' && g.rows.length === 0 && <Loading />}
      {g.rows.map((r) => {
        const id = `composer-filter-opt-${g.key}-${r.id}`;
        return (
          <OptionRow
            key={r.id}
            id={id}
            label={r.label}
            description={r.description}
            icon={r.icon}
            checked={r.checked}
            disabled={g.disabled}
            active={active?.id === id}
            onToggle={() => g.onToggle(r.id)}
            onHover={() => setActiveId(id)}
          />
        );
      })}
      {g.message && <Message>{g.message}</Message>}
    </Group>
  );

  const peopleListBody = (
    <>
      {(linkedRows.length > 0 || memberRows.length === 0) && (
        <Group label={t('chat.composerFilters.groupPeople')} id="composer-filter-group-people">
          {status === 'loading' && peopleRows.length === 0 && <Loading />}
          {linkedRows.map((p) => personRow(peopleRole, p))}
          {peopleMessage && <Message onRetry={status === 'error' ? retry : undefined}>{peopleMessage}</Message>}
          {memberRows.length === 0 && moreNote}
        </Group>
      )}
      {memberRows.length > 0 && (
        <Group label={t('chat.composerFilters.groupOtherMembers')} id="composer-filter-group-members" describedBy="composer-filter-group-members-note">
          <Text id="composer-filter-group-members-note" as="p" size="1" color="gray" style={{ padding: '0 var(--space-2) var(--space-1)' }}>
            {t('chat.composerFilters.otherMembersNote')}
          </Text>
          {memberRows.map((p) => personRow(peopleRole, p))}
          {moreNote}
        </Group>
      )}
      {leftOutNote}
    </>
  );

  const hitsBody = (
    <>
      {status === 'ready' && (authorRanked.hits.length > 0 || editorRanked.hits.length > 0) ? (
        (['author', 'editor'] as const).filter((role) => hitsOf(role).length > 0).map((role) => (
          <Group
            key={role}
            label={role === 'author' ? t('chat.composerFilters.author') : t('chat.composerFilters.lastModifiedBy')}
            id={`composer-filter-group-${role}`}
          >
            {hitsOf(role).map((p) => personRow(role, p))}
            <ShowAllRow
              id={`composer-filter-showall-${role}`}
              label={t('chat.composerFilters.showAll', {
                kind: role === 'author' ? t('chat.composerFilters.author') : t('chat.composerFilters.lastModifiedBy'),
              })}
              active={active?.id === `composer-filter-showall-${role}`}
              onOpen={() => openView(role, true)}
              onHover={() => setActiveId(`composer-filter-showall-${role}`)}
            />
          </Group>
        ))
      ) : (
        <Group label={t('chat.composerFilters.groupPeople')} id="composer-filter-group-people">
          {status === 'loading' && <Loading />}
          {peopleMessage && <Message onRetry={status === 'error' ? retry : undefined}>{peopleMessage}</Message>}
        </Group>
      )}
      {leftOutNote}
      {extras.groups.map(renderGroup)}
    </>
  );

  const listbox = (children: React.ReactNode) => (
    <Flex
      id="composer-filter-list"
      role="listbox"
      aria-multiselectable
      aria-label={viewLabel || t('chat.composerFilters.title')}
      direction="column"
      gap="2"
      style={bounded ? { flex: '1 1 auto', minHeight: 0, overflowY: 'auto' } : undefined}
    >
      {children}
    </Flex>
  );

  const body = onHome ? (
    typedHome ? (
      listbox(hitsBody)
    ) : (
      <Flex direction="column" style={bounded ? { flex: '1 1 auto', minHeight: 0, overflowY: 'auto' } : undefined}>
        <KindRows rows={kindRows} activeId={active?.id ?? null} onOpen={(v) => openView(v)} onHover={setActiveId} />
      </Flex>
    )
  ) : peopleView ? (
    listbox(peopleListBody)
  ) : view === 'date' ? (
    <Flex direction="column" gap="2" data-testid="composer-filters-date" style={bounded ? { flex: '1 1 auto', minHeight: 0, overflowY: 'auto' } : undefined}>
      <SegmentedControl.Root
        ref={dateRef}
        size="1"
        value={dateField}
        onValueChange={(v) => chooseDateField(v as ComposerDateField)}
        aria-label={t('chat.composerFilters.dateGroup')}
        data-testid="composer-filters-date-field"
        style={{ width: '100%' }}
      >
        <SegmentedControl.Item value="created">{t('chat.composerFilters.dateCreated')}</SegmentedControl.Item>
        <SegmentedControl.Item value="modified">{t('chat.composerFilters.dateModified')}</SegmentedControl.Item>
      </SegmentedControl.Root>
      <DateRangePicker
        inline
        label={t('chat.composerFilters.dateGroup')}
        startDate={filters.date?.after?.slice(0, 10)}
        endDate={filters.date?.before?.slice(0, 10)}
        dateType={pickerMode}
        onApply={applyDate}
        onClear={() => store().setDate(key, undefined)}
        defaultDateType="between"
        maxDate={todayUtc()}
      />
      {dateRefused && (
        // The row under the composer owns the live region (it is always mounted); this copy sits next to the picker for the reader looking at it.
        <Text as="p" size="1" data-testid="composer-filters-date-refused-inline" style={{ color: 'var(--red-11)', padding: '0 var(--space-2)' }}>
          {dateRefused}
        </Text>
      )}
    </Flex>
  ) : (
    listbox(activeGroup ? renderGroup(activeGroup) : null)
  );

  return (
    <Flex
      direction="column"
      gap="3"
      data-testid="composer-filters-panel"
      data-view={view}
      style={bounded ? { flex: '1 1 auto', minHeight: 0 } : undefined}
    >
      {onHome ? (
        !hideTitle && (
          <Flex direction="column" gap="1">
            <Text as="p" size="2" weight="medium" style={{ color: 'var(--gray-12)' }}>
              {t('chat.composerFilters.title')}
            </Text>
            <Text as="p" size="1" style={{ color: 'var(--gray-11)' }}>
              {t('chat.composerFilters.helper')}
            </Text>
          </Flex>
        )
      ) : (
        <Flex align="center" gap="2">
          <IconButton
            type="button"
            size="1"
            variant="ghost"
            color="gray"
            className="touch-hit"
            aria-label={t('chat.composerFilters.backToFilters')}
            onClick={goHome}
            style={{ cursor: 'pointer', margin: 0 }}
          >
            <MaterialIcon name="arrow_back" size={16} color="currentColor" />
          </IconButton>
          <Text id="composer-filter-view-title" as="p" size="2" weight="medium" style={{ color: 'var(--gray-12)' }}>
            {viewLabel}
          </Text>
        </Flex>
      )}
      {onHome && toolsOutside && (
        <Text as="p" size="1" data-testid="composer-filters-tools-note" style={{ color: 'var(--gray-11)' }}>
          {t('chat.composerFilterToolsNote')}
        </Text>
      )}
      {view !== 'date' && (
        <TextField.Root
          // A new view starts with a new, focused field.
          key={view}
          size="2"
          value={query}
          maxLength={60}
          autoFocus
          placeholder={searchLabel}
          aria-label={searchLabel}
          role="combobox"
          aria-expanded
          aria-controls="composer-filter-list"
          aria-activedescendant={active?.id}
          onChange={(e) => {
            setQuery(e.target.value);
            // The highlight starts again at the first row of the new results.
            setActiveId(null);
          }}
          onKeyDown={onKeyDown}
          data-testid="composer-filters-search"
        >
          <TextField.Slot>
            <MaterialIcon name="search" size={16} color="var(--gray-11)" />
          </TextField.Slot>
        </TextField.Root>
      )}
      <Flex
        direction="column"
        role={onHome ? undefined : 'region'}
        aria-labelledby={onHome ? undefined : 'composer-filter-view-title'}
        style={bounded ? { flex: '1 1 auto', minHeight: 0 } : undefined}
      >
        {body}
      </Flex>
      {peopleView && atPeopleLimit && (
        <Text as="p" size="1" role="status" style={{ color: 'var(--gray-11)' }}>
          {t('chat.composerFilters.peopleLimit', { count: MAX_PEOPLE_PER_CLAUSE })}
        </Text>
      )}
      {peopleView && chosen.length > 0 && (
        <Text as="p" size="1" style={{ color: 'var(--gray-11)' }}>
          {t(view === 'author' ? 'chat.composerFilters.noAuthorNote' : 'chat.composerFilters.noEditorNote')}
        </Text>
      )}
      {view === 'date' ? (
        <Flex align="center" justify="between" gap="2" data-testid="composer-filters-footer">
          {filters.date ? (
            <Button type="button" size="1" variant="ghost" color="gray" onClick={() => store().setDate(key, undefined)} style={{ cursor: 'pointer' }}>
              {t('chat.composerFilters.clearDate')}
            </Button>
          ) : (
            <span />
          )}
          {total > 0 && (
            <Text size="1" color="gray">
              {t('chat.composerFilters.selectedCount', { count: total })}
            </Text>
          )}
        </Flex>
      ) : (
        total > 0 && (
          <Flex align="center" justify="between" gap="2" data-testid="composer-filters-footer">
            <Text size="1" color="gray">
              {t('chat.composerFilters.selectedCount', { count: total })}
            </Text>
            <Button type="button" size="1" variant="ghost" color="gray" onClick={clearAll} style={{ cursor: 'pointer' }}>
              {t('common.clearAll')}
            </Button>
          </Flex>
        )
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

export function ComposerFiltersPopover({ open, onOpenChange, agentKey, selection, children }: ComposerFiltersPopoverProps) {
  const { t } = useTranslation();
  const extras = useComposerFilterGroups({ query: '', open: false, selection });
  return (
    <Popover.Root open={open} onOpenChange={onOpenChange}>
      <Tooltip content={extras.tooltip ?? t('chat.composerFilters.tooltip')} side="top">
        <Popover.Trigger>{children}</Popover.Trigger>
      </Tooltip>
      <Popover.Content
        side="top"
        align="end"
        // Escape steps back out of a kind's view first, and closes the popover only from home.
        onEscapeKeyDown={(e) => {
          const back = useFiltersNav.getState().stepBack;
          if (back?.()) e.preventDefault();
        }}
        style={{
          width: COMPOSER_PANEL_WIDTH,
          maxWidth: 'calc(100vw - var(--space-6))',
          // One height for every view, so the back arrow and the footer never move between them. Tall enough for the Date view: segmented control, the mode tabs and a six-week calendar.
          height: 'calc(var(--space-9) * 8)',
          maxHeight: 'var(--radix-popover-content-available-height)',
          overflow: 'hidden',
          display: 'flex',
          flexDirection: 'column',
          padding: 'var(--space-3)',
        }}
      >
        <ComposerFiltersPanel agentKey={agentKey} selection={selection} bounded />
      </Popover.Content>
    </Popover.Root>
  );
}
