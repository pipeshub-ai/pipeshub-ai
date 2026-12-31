import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import enUS from '@/lib/i18n/locales/en-US.json';

// The real en-US words, so the tests read what a person sees.
vi.mock('react-i18next', () => {
  const lookup = (key: string): unknown =>
    key.split('.').reduce<unknown>((node, part) => (node as Record<string, unknown> | undefined)?.[part], enUS);
  const t = (key: string, opts?: Record<string, unknown>) => {
    let template = lookup(key);
    if (opts && typeof opts.count === 'number') {
      const plural = lookup(`${key}_${opts.count === 1 ? 'one' : 'other'}`);
      if (typeof plural === 'string') template = plural;
    }
    if (typeof template !== 'string') return key;
    return template.replace(/\{\{(\w+)\}\}/g, (_m, name: string) => String(opts?.[name] ?? ''));
  };
  return {
    useTranslation: () => ({ t, i18n: { language: 'en-US' } }),
    initReactI18next: { type: '3rdParty', init: () => undefined },
    Trans: ({ children }: { children?: React.ReactNode }) => children,
  };
});

// A build's extra kind through the extension point: a fake "Tags" kind with the same shape a build plugs in.
vi.mock('@/config', async (importOriginal) => {
  const { create } = await import('zustand');
  const React = await import('react');
  const fakeTags = create(() => ({ chosen: [] as string[], status: 'ready' as 'ready' | 'loading' | 'error', locked: false, none: false }));
  const ALL = ['roadmap', 'incident', 'q4-planning'];
  const useComposerFilterGroups = ({ query }: { query: string }) => {
    const s = fakeTags();
    const groups = React.useMemo(() => {
      if (s.none) return [];
      const needle = query.trim().toLowerCase();
      const shown = s.locked || s.status !== 'ready' ? [] : ALL.filter((n) => !needle || n.includes(needle));
      return [
        {
          key: 'tags',
          label: 'Tags',
          icon: 'sell',
          anyLabel: 'Any tag',
          searchLabel: 'Search tags',
          chosenLabels: s.chosen,
          clear: () => fakeTags.setState({ chosen: [] }),
          status: s.status,
          disabled: s.locked,
          onRetry: () => fakeTags.setState({ status: 'ready' }),
          message: s.status === 'error' ? "Couldn't load tags." : s.locked ? 'Clear the files you picked to filter by tag.' : shown.length === 0 && s.status === 'ready' ? 'No tags match your search' : undefined,
          rows: shown.map((n) => ({ id: n, label: n, checked: s.chosen.includes(n) })),
          onToggle: (id: string) => fakeTags.setState((st) => ({ chosen: st.chosen.includes(id) ? st.chosen.filter((x) => x !== id) : [...st.chosen, id] })),
        },
      ];
    }, [s, query]);
    return {
      groups,
      chosen: s.chosen.map((n) => ({ key: `tag:${n}`, label: n, remove: () => undefined })),
      clauses: s.chosen.length
        ? [{ key: 'tags', icon: 'sell', label: 'Tag', op: 'is', value: s.chosen[0], text: `Tag is ${s.chosen[0]}`, clear: () => fakeTags.setState({ chosen: [] }) }]
        : [],
      searchLabel: 'Search people and tags',
      tooltip: 'Filters: tags',
      clearAll: () => {
        const before = fakeTags.getState().chosen;
        fakeTags.setState({ chosen: [] });
        return () => fakeTags.setState({ chosen: before });
      },
    };
  };
  return { ...(await importOriginal<typeof import('@/config')>()), useComposerFilterGroups, fakeTags };
});

const searchPeople = vi.fn();
vi.mock('@/chat/api', () => ({ ChatApi: { searchPeople: (...args: unknown[]) => searchPeople(...args) } }));

const { useChatStore } = await import('@/chat/store');
const { NEW_CHAT_KEY, useComposerFiltersStore } = await import('@/chat/stores/composer-filters-store');
const { ComposerFiltersPanel, ComposerFiltersPopover, todayUtc } = await import('../composer-filters-popover');
const { ComposerFiltersRow } = await import('../composer-filters-row');
const { useFiltersNav } = await import('../composer-filters-nav');
const { fakeTags } = (await import('@/config')) as unknown as { fakeTags: { setState: (s: object) => void; getState: () => { chosen: string[] } } };
const { ComposerFiltersButton } = await import('../composer-filters-button');
const { useComposerFilters, useNewChatStartsEmpty } = await import('../use-composer-filters');

class NoopObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}
globalThis.ResizeObserver ??= NoopObserver as unknown as typeof ResizeObserver;
Element.prototype.scrollIntoView ??= () => undefined;
Element.prototype.hasPointerCapture ??= () => false;

const wrap = (node: React.ReactNode) => render(<Theme>{node}</Theme>);
const filters = () => useComposerFiltersStore.getState();

beforeEach(() => {
  useChatStore.setState({ activeSlotId: null });
  useFiltersNav.setState({ request: null, stepBack: null });
  fakeTags.setState({ chosen: [], status: 'ready', locked: false, none: false });
  useComposerFiltersStore.getState().reset();
  searchPeople.mockReset();
  searchPeople.mockResolvedValue([]);
  toastSuccess.mockReset().mockReturnValue('toast-1');
  toastDismiss.mockReset();
});
afterEach(() => cleanup());

const toastSuccess = vi.fn(() => 'toast-1');
const toastDismiss = vi.fn();
vi.mock('@/lib/store/toast-store', () => ({
  toast: { success: (...args: unknown[]) => (toastSuccess as (...a: unknown[]) => string)(...args), dismiss: (id: string) => toastDismiss(id) },
}));

const ME = { id: 'u-me', name: 'Alex Kim', isCurrentUser: true };
const PRIYA = { id: 'p-priya', name: 'Priya Shah', isCurrentUser: false };
const SAM = { id: 'p-sam', name: 'Sam Lee', isCurrentUser: false };
const search = () => screen.getByRole('combobox');


const kindRow = (kind: string) => screen.getByRole('option', { name: new RegExp(`^${kind}:`) });
const kindRowIds = () => screen.getAllByRole('option').map((r) => r.closest('[data-testid]')?.getAttribute('data-testid'));
const openKind = (kind: string) => fireEvent.click(kindRow(kind));
const type = (value: string) => fireEvent.change(search(), { target: { value } });

describe('An extra kind from the extension point (Tags)', () => {
  it('adds one row to home, after Date, in its own words, and the field says what it searches', () => {
    wrap(<ComposerFiltersPanel />);
    expect(kindRowIds()).toHaveLength(4);
    expect(kindRowIds()).toEqual([
      'composer-filter-kind-author', 'composer-filter-kind-editor', 'composer-filter-kind-date', 'composer-filter-kind-group-tags']);
    expect(kindRow('Tags').getAttribute('aria-label')).toBe('Tags: Any tag');
    expect(search().getAttribute('placeholder')).toBe('Search people and tags');
  });

  it('opens its own view with its own field and rows; a tick shows in the home row in words', () => {
    wrap(<ComposerFiltersPanel />);
    openKind('Tags');
    expect(screen.getByRole('region', { name: 'Tags' })).toBeTruthy();
    expect(search().getAttribute('placeholder')).toBe('Search tags');
    expect(screen.getAllByRole('option').map((o) => o.textContent)).toEqual(['roadmap', 'incident', 'q4-planning']);
    expect(searchPeople).not.toHaveBeenCalled();
    fireEvent.click(screen.getByText('roadmap'));
    fireEvent.click(screen.getByText('incident'));
    fireEvent.click(screen.getByRole('button', { name: 'Back to filters' }));
    expect(kindRow('Tags').getAttribute('aria-label')).toBe('Tags: roadmap and 1 more');
    expect(screen.getByText('2 selected')).toBeTruthy();
    expect(filters().get(NEW_CHAT_KEY).people).toEqual([]);
  });

  it('filters its rows from the first letter, says when none match, and Backspace on an empty field removes the last tag', () => {
    wrap(<ComposerFiltersPanel />);
    openKind('Tags');
    type('q');
    expect(screen.getAllByRole('option').map((o) => o.textContent)).toEqual(['q4-planning']);
    type('zz');
    expect(screen.getByText('No tags match your search')).toBeTruthy();
    type('');
    fireEvent.keyDown(search(), { key: 'Enter' });
    fireEvent.keyDown(search(), { key: 'ArrowDown' });
    fireEvent.keyDown(search(), { key: ' ' });
    expect(fakeTags.getState().chosen).toEqual(['roadmap', 'incident']);
    fireEvent.keyDown(search(), { key: 'Backspace' });
    expect(fakeTags.getState().chosen).toEqual(['roadmap']);
  });

  it('typing on home lists tag hits under their own label, and a tick sets tags only', async () => {
    searchPeople.mockResolvedValue([{ id: 'p-r', name: 'Rob Roy', isCurrentUser: false }]);
    wrap(<ComposerFiltersPanel />);
    type('ro');
    const tags = await screen.findByRole('group', { name: 'Tags' });
    expect(within(tags).getAllByRole('option').map((o) => o.textContent)).toEqual(['roadmap']);
    fireEvent.click(within(tags).getByText('roadmap'));
    expect(fakeTags.getState().chosen).toEqual(['roadmap']);
    expect(filters().get(NEW_CHAT_KEY).people).toEqual([]);
    expect(filters().get(NEW_CHAT_KEY).modifiers).toEqual([]);
    // Tag hits show from the first letter, while people need two.
    type('r');
    expect(await screen.findByText('Type at least 3 letters to find people.')).toBeTruthy();
    expect(screen.getByRole('group', { name: 'Tags' })).toBeTruthy();
  });

  it('the row\'s clear button clears only the tags', () => {
    fakeTags.setState({ chosen: ['roadmap'] });
    filters().setPeople(NEW_CHAT_KEY, [{ id: 'u1', name: 'Priya Shah' }]);
    wrap(<ComposerFiltersPanel />);
    fireEvent.click(screen.getByRole('button', { name: 'Clear Tags filter' }));
    expect(fakeTags.getState().chosen).toEqual([]);
    expect(filters().get(NEW_CHAT_KEY).people).toHaveLength(1);
  });

  it('while files lock the kind, its rows are off and the line says why; a tag already chosen still shows on home', () => {
    fakeTags.setState({ chosen: ['roadmap'], locked: true });
    wrap(<ComposerFiltersPanel />);
    expect(kindRow('Tags').getAttribute('aria-label')).toBe('Tags: roadmap');
    openKind('Tags');
    expect(screen.getByText('Clear the files you picked to filter by tag.')).toBeTruthy();
    expect(screen.queryAllByRole('option')).toHaveLength(0);
    fireEvent.keyDown(search(), { key: 'Enter' });
    fireEvent.keyDown(search(), { key: 'Backspace' });
    expect(fakeTags.getState().chosen).toEqual(['roadmap']);
  });

  it('shows Loading on its row and in its view while the list is on its way', () => {
    fakeTags.setState({ status: 'loading' });
    wrap(<ComposerFiltersPanel />);
    expect(kindRow('Tags').getAttribute('aria-label')).toBe('Tags: Loading...');
    openKind('Tags');
    expect(screen.getByText('Loading...')).toBeTruthy();
  });

  it('a list that failed is said on home in place of its row, and Try again asks for it', () => {
    fakeTags.setState({ status: 'error' });
    wrap(<ComposerFiltersPanel />);
    expect(kindRowIds()).toHaveLength(3);
    expect(screen.getByText("Couldn't load tags.")).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    expect(screen.queryByText("Couldn't load tags.")).toBeNull();
    expect(kindRow('Tags')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
  });

  it('a list that failed is said among the hits too, and a kind with a value chosen keeps its row', () => {
    fakeTags.setState({ status: 'error', chosen: ['roadmap'] });
    wrap(<ComposerFiltersPanel />);
    expect(kindRow('Tags').getAttribute('aria-label')).toBe('Tags: roadmap');
    type('r');
    const tags = screen.getByRole('group', { name: 'Tags' });
    expect(within(tags).getByText("Couldn't load tags.")).toBeTruthy();
    expect(within(tags).getByRole('button', { name: 'Try again' })).toBeTruthy();
  });

  it('fail closed: with no usable tag the kind has no row at all', () => {
    fakeTags.setState({ none: true });
    wrap(<ComposerFiltersPanel />);
    expect(kindRowIds()).toHaveLength(3);
    expect(screen.queryByRole('option', { name: /^Tags:/ })).toBeNull();
  });

  it('a kind that disappears while its view is open leaves an empty view you can leave, not a crash', () => {
    wrap(<ComposerFiltersPanel />);
    openKind('Tags');
    act(() => fakeTags.setState({ none: true }));
    expect(screen.getByRole('region', { name: 'Tags' })).toBeTruthy();
    expect(screen.queryAllByRole('option')).toHaveLength(0);
    fireEvent.click(screen.getByRole('button', { name: 'Back to filters' }));
    expect(screen.getByTestId('composer-filters-panel').getAttribute('data-view')).toBe('home');
  });

  it('Clear all counts the extra kind and Undo brings it back with the people', () => {
    fakeTags.setState({ chosen: ['roadmap', 'incident'] });
    filters().setPeople(NEW_CHAT_KEY, [{ id: 'u1', name: 'Priya Shah' }]);
    wrap(<ComposerFiltersPanel />);
    expect(screen.getByText('3 selected')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Clear all' }));
    expect(fakeTags.getState().chosen).toEqual([]);
    const [, options] = toastSuccess.mock.calls[0] as unknown as [string, { action: { onClick: () => void } }];
    act(() => options.action.onClick());
    expect(fakeTags.getState().chosen).toEqual(['roadmap', 'incident']);
    expect(filters().get(NEW_CHAT_KEY).people).toHaveLength(1);
  });

  it('its chip above the message box opens the filters on its own view', () => {
    fakeTags.setState({ chosen: ['roadmap'] });
    const { unmount } = wrap(<ComposerFiltersRow onOpenFilters={() => undefined} />);
    fireEvent.click(screen.getByRole('button', { name: 'Tag is roadmap' }));
    unmount();
    wrap(<ComposerFiltersPanel />);
    expect(screen.getByTestId('composer-filters-panel').getAttribute('data-view')).toBe('group:tags');
    expect(screen.getByRole('region', { name: 'Tags' })).toBeTruthy();
  });

  it('Escape steps back out of the extra view, then closes', () => {
    const onOpenChange = vi.fn();
    wrap(
      <ComposerFiltersPopover open onOpenChange={onOpenChange}>
        <ComposerFiltersButton iconColor="var(--gray-11)" />
      </ComposerFiltersPopover>,
    );
    openKind('Tags');
    fireEvent.keyDown(search(), { key: 'Escape' });
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(search().getAttribute('aria-activedescendant')).toBe('composer-filter-kind-group-tags');
  });

  it('adding a kind does not disturb the three shared ones', async () => {
    searchPeople.mockResolvedValue([PRIYA]);
    wrap(<ComposerFiltersPanel />);
    openKind('Author');
    fireEvent.click(await screen.findByText('Priya Shah'));
    fireEvent.click(screen.getByRole('button', { name: 'Back to filters' }));
    expect(kindRow('Author').getAttribute('aria-label')).toBe('Author: Priya Shah');
    expect(kindRow('Tags').getAttribute('aria-label')).toBe('Tags: Any tag');
  });
});
