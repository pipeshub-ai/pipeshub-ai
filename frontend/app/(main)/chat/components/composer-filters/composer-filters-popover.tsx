'use client';

import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Badge, Box, Button, Checkbox, Flex, IconButton, Popover, Text, TextField, Tooltip } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { PersonMark } from '@/app/components/ui/person-mark';
import { Spinner } from '@/app/components/ui/spinner';
import { useComposerFilterGroups, type ComposerFilterChosen } from '@/config';
import type { ChatKnowledgeFilters } from '@/chat/types';
import { ChatApi } from '@/chat/api';
import {
  MAX_PEOPLE_PER_CLAUSE,
  composerValueCount,
  useComposerFiltersStore,
  type PersonChip,
} from '@/chat/stores/composer-filters-store';
import { PEOPLE_LOOKUP_LIMIT, type PersonOption } from '@/chat/types';
import { toast } from '@/lib/store/toast-store';
import { COMPOSER_PANEL_WIDTH } from './constants';
import { holdUndoToast, releaseUndoToast, useComposerFilters } from './use-composer-filters';

/** The lookup needs two letters; an empty one lists the caller and recent authors. */
const MIN_QUERY = 2;
/** How long typing pauses before the people lookup runs. */
const SEARCH_DEBOUNCE_MS = 250;
const LIST_MAX_HEIGHT = 'calc(var(--space-9) * 5 + var(--space-7))';

type PeopleStatus = 'loading' | 'ready' | 'error' | 'short';
const EMPTY_PEOPLE: PersonOption[] = [];

/**
 * The People group's rows, from the people lookup. A reply that arrives after a newer query started is dropped, so
 * the list always matches what is typed.
 */
function usePeopleOptions(agentKey: string | null | undefined, query: string) {
  // `forQuery` is the query the rows answer: rows of an older query are never offered for the one now typed.
  const [result, setResult] = useState<{ rows: PersonOption[]; forQuery: string }>({ rows: [], forQuery: '' });
  const [status, setStatus] = useState<PeopleStatus>('loading');

  useEffect(() => {
    const q = query.trim();
    if (q.length > 0 && q.length < MIN_QUERY) {
      setResult({ rows: [], forQuery: q });
      setStatus('short');
      return undefined;
    }
    const controller = new AbortController();
    setStatus('loading');
    const run = () => {
      ChatApi.searchPeople({ q, agentKey }, controller.signal)
        .then((rows) => {
          if (controller.signal.aborted) return;
          setResult({ rows, forQuery: q });
          setStatus('ready');
        })
        .catch(() => {
          if (controller.signal.aborted) return;
          setResult({ rows: [], forQuery: q });
          setStatus('error');
        });
    };
    // The first list (an empty field) is asked for at once; typing waits for a pause.
    const timer = q === '' ? null : setTimeout(run, SEARCH_DEBOUNCE_MS);
    if (q === '') run();
    return () => {
      if (timer) clearTimeout(timer);
      controller.abort();
    };
  }, [agentKey, query]);

  const people = result.forQuery === query.trim() ? result.rows : EMPTY_PEOPLE;
  return { people, status };
}

/** One row the keys can reach, from either group. */
interface NavOption {
  id: string;
  groupKey: string;
  rowId: string;
  toggle: () => void;
}

export interface ComposerFiltersPanelProps {
  /** The agent whose knowledge the lookup stays inside; none in the assistant. */
  agentKey?: string | null;
  /** What the composer has picked from the apps panel, for groups that depend on it. */
  selection?: ChatKnowledgeFilters;
  /**
   * The panel sits in a box that bounds its height (the popover): the list is then the one thing that scrolls. Left
   * off, the panel takes the height it needs and its host scrolls (the phone sheet), with the field pinned.
   */
  bounded?: boolean;
  /** The host already shows the title (the phone sheet), so the panel leaves its own out. */
  hideTitle?: boolean;
}

interface OptionRowProps {
  id: string;
  label: string;
  description?: string;
  icon?: React.ReactNode;
  checked: boolean;
  disabled?: boolean;
  active: boolean;
  onToggle: () => void;
  onHover: () => void;
}

function OptionRow({ id, label, description, icon, checked, disabled, active, onToggle, onHover }: OptionRowProps) {
  return (
    <Flex
      id={id}
      role="option"
      aria-selected={checked}
      aria-disabled={disabled || undefined}
      align="center"
      gap="2"
      className="touch-hit"
      data-active={active || undefined}
      // The field keeps focus: a click ticks the row without taking it.
      onMouseDown={(e) => e.preventDefault()}
      onClick={disabled ? undefined : onToggle}
      onMouseMove={disabled ? undefined : onHover}
      style={{
        padding: 'var(--space-1) var(--space-2)',
        borderRadius: 'var(--radius-2)',
        cursor: disabled ? 'default' : 'pointer',
        backgroundColor: active ? 'var(--gray-a3)' : undefined,
        minWidth: 0,
      }}
    >
      <Checkbox checked={checked} disabled={disabled} tabIndex={-1} aria-hidden style={{ pointerEvents: 'none' }} />
      {icon}
      <Text size="2" truncate style={{ minWidth: 0 }}>
        {label}
      </Text>
      {description ? (
        <Text size="1" color="gray" truncate style={{ marginInlineStart: 'auto', minWidth: 0 }}>
          {description}
        </Text>
      ) : null}
    </Flex>
  );
}

/** "Answer only from": one search field over the people (and, where a build adds them, other groups) the next questions are answered from. */
export function ComposerFiltersPanel({ agentKey, selection, bounded = false, hideTitle = false }: ComposerFiltersPanelProps) {
  const { t } = useTranslation();
  const { key, filters } = useComposerFilters();
  const store = useComposerFiltersStore.getState;
  const [query, setQuery] = useState('');
  const [activeId, setActiveId] = useState<string | null>(null);
  const { people, status } = usePeopleOptions(agentKey, query);
  const extras = useComposerFilterGroups({ query, open: true, selection });

  const nameOf = useCallback(
    (p: { name: string; isCurrentUser?: boolean }) => {
      const name = p.name || t('chat.composerFilters.unnamedPerson');
      return p.isCurrentUser ? t('chat.composerFilters.you', { name }) : name;
    },
    [t],
  );
  const chosenPeople = filters.people;
  const atPeopleLimit = chosenPeople.length >= MAX_PEOPLE_PER_CLAUSE;
  const chosenIds = useMemo(() => new Set(chosenPeople.map((p) => p.id)), [chosenPeople]);

  // You first, then the others in the order the server sent them. Members with nothing you can read here go last,
  // in their own group.
  const peopleRows = useMemo(
    () => [...people].sort((a, b) => Number(Boolean(b.isCurrentUser)) - Number(Boolean(a.isCurrentUser))),
    [people],
  );
  const linkedRows = useMemo(() => peopleRows.filter((p) => p.linked !== false), [peopleRows]);
  const memberRows = useMemo(() => peopleRows.filter((p) => p.linked === false), [peopleRows]);

  const togglePerson = (p: PersonOption) => {
    const current = store().get(key).people;
    if (current.some((c) => c.id === p.id)) {
      store().setPeople(key, current.filter((c) => c.id !== p.id));
      return;
    }
    // The server takes at most 20 people per clause; the note below says so, nothing is dropped silently.
    if (current.length >= MAX_PEOPLE_PER_CLAUSE) return;
    const chip: PersonChip = { id: p.id, name: p.name, ...(p.isCurrentUser ? { isCurrentUser: true } : {}) };
    store().setPeople(key, [...current, chip]);
  };

  const personRow = (p: PersonOption) => {
    const optionId = `composer-filter-opt-people-${p.id}`;
    return (
      <OptionRow
        key={p.id}
        id={optionId}
        label={nameOf(p)}
        icon={<PersonMark name={p.name || t('chat.composerFilters.unnamedPerson')} size={20} />}
        checked={chosenIds.has(p.id)}
        disabled={!chosenIds.has(p.id) && atPeopleLimit}
        active={active?.id === optionId}
        onToggle={() => togglePerson(p)}
        onHover={() => setActiveId(optionId)}
      />
    );
  };

  const options: NavOption[] = useMemo(() => {
    const out: NavOption[] = [...linkedRows, ...memberRows].map((p) => ({
      id: `composer-filter-opt-people-${p.id}`,
      groupKey: p.linked === false ? 'members' : 'people',
      rowId: p.id,
      toggle: () => togglePerson(p),
    }));
    for (const g of extras.groups) {
      if (g.disabled) continue;
      for (const r of g.rows) {
        out.push({ id: `composer-filter-opt-${g.key}-${r.id}`, groupKey: g.key, rowId: r.id, toggle: () => g.onToggle(r.id) });
      }
    }
    return out;
  }, [linkedRows, memberRows, extras.groups, key]);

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

  const chips: ComposerFilterChosen[] = [
    ...chosenPeople.map((p) => ({
      key: `person:${p.id}`,
      label: nameOf(p),
      icon: p.name ? <PersonMark name={p.name} /> : null,
      remove: () => store().setPeople(key, store().get(key).people.filter((c) => c.id !== p.id)),
    })),
    ...extras.chosen,
  ];
  const total = composerValueCount(filters) + extras.chosen.length;

  const onKeyDown = (e: React.KeyboardEvent<HTMLInputElement>) => {
    // The Enter that confirms an IME composition belongs to the input method (some browsers report it as keyCode 229).
    if (e.nativeEvent.isComposing || e.keyCode === 229) return;
    let handled = true;
    if (e.key === 'ArrowDown') move(1);
    else if (e.key === 'ArrowUp') move(-1);
    else if (e.key === 'Enter') active?.toggle();
    else if (e.key === ' ' && query === '' && active) {
      // With nothing typed a space cannot be part of a name, so it ticks the row; once you type, it is a space.
      active.toggle();
    } else if (e.key === 'Backspace' && query === '' && chips.length > 0) chips[chips.length - 1].remove();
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
          if (before.others?.length) store().setOthers(key, before.others);
          undoExtras();
        },
      },
    });
    if (toastId) holdUndoToast(toastId);
  };

  const peopleMessage =
    status === 'short'
      ? t('chat.composerFilters.peopleMinChars')
      : status === 'error'
        ? t('chat.composerFilters.peopleError')
        : status === 'ready' && linkedRows.length === 0 && memberRows.length === 0
          ? t('chat.composerFilters.peopleNone')
          : undefined;
  // A full page from the lookup: there may be more people than are listed.
  const moreNote = status === 'ready' && people.length >= PEOPLE_LOOKUP_LIMIT && (
    <Text as="p" size="1" color="gray" data-testid="composer-filter-people-more" style={{ padding: 'var(--space-1) var(--space-2)' }}>
      {t('chat.composerFilters.peopleMore', { count: PEOPLE_LOOKUP_LIMIT })}
    </Text>
  );

  const searchLabel = extras.searchLabel ?? t('chat.composerFilters.searchPeople');

  return (
    <Flex
      direction="column"
      gap="3"
      data-testid="composer-filters-panel"
      style={bounded ? { minHeight: 0, maxHeight: 'calc(var(--radix-popover-content-available-height) - var(--space-6))' } : undefined}
    >
      {!hideTitle && (
        <Flex direction="column" gap="1">
          <Text as="p" size="2" weight="medium" style={{ color: 'var(--gray-12)' }}>
            {t('chat.composerFilters.title')}
          </Text>
          <Text as="p" size="1" style={{ color: 'var(--gray-11)' }}>
            {t('chat.composerFilters.helper')}
          </Text>
        </Flex>
      )}
      <Flex
        direction="column"
        gap="2"
        style={{ position: 'sticky', top: 0, zIndex: 1, backgroundColor: 'var(--color-panel-solid)' }}
      >
        <TextField.Root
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
        {chips.length > 0 && (
          <Flex gap="2" wrap="wrap" align="center" data-testid="composer-filters-chips">
            {chips.map((chip) => (
              <Flex key={chip.key} align="center" style={{ minWidth: 0, maxWidth: '100%' }}>
                {chip.chip ?? <ValuePill label={chip.label} icon={chip.icon} />}
                <IconButton
                  type="button"
                  size="1"
                  variant="soft"
                  color="gray"
                  className="touch-hit"
                  aria-label={t('chat.composerFilters.removeChip', { name: chip.label })}
                  onMouseDown={(e) => e.preventDefault()}
                  onClick={chip.remove}
                  style={{ margin: 0, marginLeft: 1, cursor: 'pointer', borderTopLeftRadius: 0, borderBottomLeftRadius: 0 }}
                >
                  <MaterialIcon name="close" size={14} color="currentColor" />
                </IconButton>
              </Flex>
            ))}
          </Flex>
        )}
      </Flex>
      <Flex
        id="composer-filter-list"
        role="listbox"
        aria-multiselectable
        aria-label={t('chat.composerFilters.title')}
        direction="column"
        gap="2"
        // One scroller: in the popover this list (the box around it does not); in the sheet, the sheet. About five
        // rows high, as the composer's other menus, so a large org does not fill the screen.
        style={bounded ? { flex: '1 1 auto', minHeight: 0, maxHeight: LIST_MAX_HEIGHT, overflowY: 'auto' } : undefined}
      >
        {(linkedRows.length > 0 || memberRows.length === 0) && (
          <Group label={t('chat.composerFilters.groupPeople')} id="composer-filter-group-people">
            {status === 'loading' && peopleRows.length === 0 && <Loading />}
            {linkedRows.map(personRow)}
            {peopleMessage && (
              <Text as="p" size="2" color="gray" aria-live="polite" style={{ padding: 'var(--space-1) var(--space-2)' }}>
                {peopleMessage}
              </Text>
            )}
            {memberRows.length === 0 && moreNote}
          </Group>
        )}
        {memberRows.length > 0 && (
          <Group
            label={t('chat.composerFilters.groupOtherMembers')}
            id="composer-filter-group-members"
            describedBy="composer-filter-group-members-note"
          >
            <Text id="composer-filter-group-members-note" as="p" size="1" color="gray" style={{ padding: '0 var(--space-2) var(--space-1)' }}>
              {t('chat.composerFilters.otherMembersNote')}
            </Text>
            {memberRows.map(personRow)}
            {moreNote}
          </Group>
        )}
        {extras.groups.map((g) => (
          <Group key={g.key} label={g.label} id={`composer-filter-group-${g.key}`}>
            {g.status === 'loading' && g.rows.length === 0 && <Loading />}
            {g.rows.map((r) => {
              const optionId = `composer-filter-opt-${g.key}-${r.id}`;
              return (
                <OptionRow
                  key={r.id}
                  id={optionId}
                  label={r.label}
                  description={r.description}
                  icon={r.icon}
                  checked={r.checked}
                  disabled={g.disabled}
                  active={active?.id === optionId}
                  onToggle={() => g.onToggle(r.id)}
                  onHover={() => setActiveId(optionId)}
                />
              );
            })}
            {g.message && (
              <Text as="p" size="2" color="gray" aria-live="polite" style={{ padding: 'var(--space-1) var(--space-2)' }}>
                {g.message}
              </Text>
            )}
          </Group>
        ))}
      </Flex>
      {atPeopleLimit && (
        <Text as="p" size="1" role="status" style={{ color: 'var(--gray-11)' }}>
          {t('chat.composerFilters.peopleLimit', { count: MAX_PEOPLE_PER_CLAUSE })}
        </Text>
      )}
      {chosenPeople.length > 0 && (
        <Text as="p" size="1" style={{ color: 'var(--gray-11)' }}>
          {t('chat.composerFilters.noAuthorNote')}
        </Text>
      )}
      {total > 0 && (
        <Flex align="center" justify="between" gap="2" data-testid="composer-filters-footer">
          <Text size="1" color="gray">
            {t('chat.composerFilters.selectedCount', { count: total })}
          </Text>
          <Button type="button" size="1" variant="ghost" color="gray" onClick={clearAll} style={{ cursor: 'pointer' }}>
            {t('common.clearAll')}
          </Button>
        </Flex>
      )}
    </Flex>
  );
}

/** A chosen value with no chip of its own: the pill the sent question's clauses use. */
function ValuePill({ label, icon }: { label: string; icon?: React.ReactNode }) {
  return (
    <Badge variant="soft" color="gray" radius="full" size="2" style={{ minWidth: 0, maxWidth: '100%', borderTopRightRadius: 0, borderBottomRightRadius: 0 }}>
      {icon}
      <Text size="1" weight="medium" truncate style={{ minWidth: 0 }}>
        {label}
      </Text>
    </Badge>
  );
}

function Group({
  label,
  id,
  describedBy,
  children,
}: {
  label: string;
  id: string;
  describedBy?: string;
  children: React.ReactNode;
}) {
  return (
    <Box role="group" aria-labelledby={id} aria-describedby={describedBy}>
      <Text id={id} as="p" size="1" weight="medium" color="gray" style={{ padding: 'var(--space-1) var(--space-2)' }}>
        {label}
      </Text>
      {children}
    </Box>
  );
}

function Loading() {
  const { t } = useTranslation();
  return (
    <Flex align="center" gap="2" style={{ padding: 'var(--space-1) var(--space-2)' }}>
      <span aria-hidden style={{ display: 'inline-flex' }}>
        <Spinner size={14} />
      </span>
      <Text size="2" color="gray" aria-live="polite">
        {t('common.loading')}
      </Text>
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
        style={{
          width: COMPOSER_PANEL_WIDTH,
          maxWidth: 'calc(100vw - var(--space-6))',
          maxHeight: 'var(--radix-popover-content-available-height)',
          // The panel's list is the one scroller.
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
