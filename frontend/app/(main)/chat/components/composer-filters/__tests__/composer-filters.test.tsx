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

// This build's own slot: the popover as the default build draws it, whatever a build plugs in through `@/config`.
vi.mock('@/config', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/config')>()),
  useComposerFilterGroups: (await import('../filter-groups')).useComposerFilterGroups,
}));

const searchPeople = vi.fn();
vi.mock('@/chat/api', () => ({ ChatApi: { searchPeople: (...args: unknown[]) => searchPeople(...args) } }));

const { useChatStore } = await import('@/chat/store');
const { NEW_CHAT_KEY, useComposerFiltersStore } = await import('@/chat/stores/composer-filters-store');
const { ComposerFiltersPanel, ComposerFiltersPopover, todayUtc } = await import('../composer-filters-popover');
const { ComposerFiltersRow } = await import('../composer-filters-row');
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

// A kind's row on the home view (the row's own button, not its clear button).
const kindRow = (kind: string) => screen.getByRole('option', { name: new RegExp(`^${kind}:`) });
const kindRowIds = () => screen.getAllByRole('option').map((r) => r.closest('[data-testid]')?.getAttribute('data-testid'));
const openKind = (kind: string) => fireEvent.click(kindRow(kind));
const backButton = () => screen.getByRole('button', { name: 'Back to filters' });
const wrapPopover = (onOpenChange: (o: boolean) => void = () => undefined) =>
  wrap(
    <ComposerFiltersPopover open onOpenChange={onOpenChange}>
      <ComposerFiltersButton iconColor="var(--gray-11)" />
    </ComposerFiltersPopover>,
  );

describe('Home view', () => {
  it('is titled Answer only from, with one focused search field and one row per kind', () => {
    wrapPopover();
    expect(screen.getByText('Answer only from')).toBeTruthy();
    expect(screen.getByText('Applies to your next question and stays until you remove it.')).toBeTruthy();
    expect(search().getAttribute('placeholder')).toBe('Search people');
    expect(document.activeElement).toBe(search());
    expect(screen.getByTestId('composer-filters-panel').getAttribute('data-view')).toBe('home');
    // Three kinds here: the extension point adds none, and no kind has a control that edits it from home.
    expect(kindRowIds()).toHaveLength(3);
    expect(kindRow('Author').getAttribute('aria-label')).toBe('Author: Anyone');
    expect(kindRow('Last modified by').getAttribute('aria-label')).toBe('Last modified by: Anyone');
    expect(kindRow('Date').getAttribute('aria-label')).toBe('Date: Any time');
    expect(screen.queryByRole('radio')).toBeNull();
    expect(screen.queryByTestId('composer-filters-footer')).toBeNull();
    // Nothing is asked of the server until a people view or a typed search needs it.
    expect(searchPeople).not.toHaveBeenCalled();
  });

  it('says that the filters leave apps and MCP servers alone, only where the agent has one, and only on home', () => {
    const note = "Filters don't limit your connected apps and MCP servers. Answers can still use what they return.";
    useChatStore.setState({ agentChatToolGroups: [], agentChatMcpGroups: [] });
    const view = wrap(<ComposerFiltersPanel agentKey="agent-1" />);
    expect(screen.queryByText(note)).toBeNull();
    view.unmount();
    useChatStore.setState({ agentChatMcpGroups: [{ toolsetSlug: 'docs', fullNames: ['mcp.docs.search'] }] as never });
    // The phone sheet hides the title, not this.
    wrap(<ComposerFiltersPanel agentKey="agent-1" hideTitle />);
    expect(screen.getByText(note)).toBeTruthy();
    fireEvent.click(kindRow('Author'));
    expect(screen.queryByText(note)).toBeNull();
    useChatStore.setState({ agentChatMcpGroups: [] });
  });

  it('says each kind in words, with a clear button only on a kind that holds something', () => {
    filters().setPeople(NEW_CHAT_KEY, [{ ...ME }, { id: 'u1', name: 'Priya Shah' }, { id: 'u2', name: 'Sam Lee' }]);
    filters().setModifiers(NEW_CHAT_KEY, [{ id: 'p-arjun', name: 'Arjun Rao' }]);
    filters().setDate(NEW_CHAT_KEY, { field: 'modified', after: '2026-12-01' });
    wrap(<ComposerFiltersPanel />);
    expect(kindRow('Author').getAttribute('aria-label')).toBe('Author: Alex Kim (you) and 2 more');
    expect(kindRow('Last modified by').getAttribute('aria-label')).toBe('Last modified by: Arjun Rao');
    expect(kindRow('Date').getAttribute('aria-label')).toBe('Date: Last updated after Dec 1, 2026');
    expect(screen.getAllByRole('button', { name: /^Clear .* filter$/ })).toHaveLength(3);
    expect(screen.getByText('5 selected')).toBeTruthy();
  });

  it('clears one kind from its row, leaving the others, with no toast', () => {
    filters().setPeople(NEW_CHAT_KEY, [{ id: 'u1', name: 'Priya Shah' }]);
    filters().setModifiers(NEW_CHAT_KEY, [{ id: 'p-arjun', name: 'Arjun Rao' }]);
    filters().setDate(NEW_CHAT_KEY, { field: 'created', before: '2026-12-09' });
    wrap(<ComposerFiltersPanel />);
    fireEvent.click(screen.getByRole('button', { name: 'Clear Author filter' }));
    expect(filters().get(NEW_CHAT_KEY).people).toEqual([]);
    expect(filters().get(NEW_CHAT_KEY).modifiers).toHaveLength(1);
    fireEvent.click(screen.getByRole('button', { name: 'Clear Date filter' }));
    expect(filters().get(NEW_CHAT_KEY).date).toBeUndefined();
    fireEvent.click(screen.getByRole('button', { name: 'Clear Last modified by filter' }));
    expect(filters().get(NEW_CHAT_KEY).modifiers).toEqual([]);
    expect(toastSuccess).not.toHaveBeenCalled();
    expect(kindRow('Author').getAttribute('aria-label')).toBe('Author: Anyone');
    expect(screen.queryByTestId('composer-filters-footer')).toBeNull();
  });

  it('a row opens its own view, with a back arrow and the kind as its name', () => {
    searchPeople.mockResolvedValue([ME]);
    wrap(<ComposerFiltersPanel />);
    openKind('Last modified by');
    expect(screen.getByTestId('composer-filters-panel').getAttribute('data-view')).toBe('editor');
    expect(screen.getByRole('region', { name: 'Last modified by' })).toBeTruthy();
    expect(search().getAttribute('placeholder')).toBe('Search people');
    fireEvent.click(backButton());
    expect(screen.getByTestId('composer-filters-panel').getAttribute('data-view')).toBe('home');
    // The row you came from is the highlighted one, and the field has focus again.
    expect(search().getAttribute('aria-activedescendant')).toBe('composer-filter-kind-editor');
    expect(document.activeElement).toBe(search());
  });

  it('says that someone may be missing when a source was left out, in both views and with nobody found', async () => {
    const NOTE = enUS.filter.sourcesLeftOut;
    expect(NOTE).toBeTruthy();
    const said = () => screen.queryByTestId('composer-filter-people-left-out')?.textContent;
    searchPeople.mockResolvedValue(Object.assign([ME], { leftOut: true }));
    wrap(<ComposerFiltersPanel />);
    openKind('Author');
    await screen.findByText('Alex Kim (you)');
    expect(said()).toBe(NOTE);
    searchPeople.mockResolvedValue(Object.assign([], { leftOut: true }));
    fireEvent.change(search(), { target: { value: 'zoe' } });
    await waitFor(() => expect(searchPeople).toHaveBeenCalledWith(expect.objectContaining({ q: 'zoe' }), expect.anything()));
    await waitFor(() => expect(said()).toBe(NOTE));
    searchPeople.mockResolvedValue([]);
    fireEvent.change(search(), { target: { value: 'zoey' } });
    await waitFor(() => expect(searchPeople).toHaveBeenCalledWith(expect.objectContaining({ q: 'zoey' }), expect.anything()));
    await waitFor(() => expect(said()).toBeUndefined());
    searchPeople.mockResolvedValue(Object.assign([ME], { leftOut: true }));
    fireEvent.click(backButton());
    fireEvent.change(search(), { target: { value: 'alex' } });
    await waitFor(() => expect(said()).toBe(NOTE));
  });

  it('the popover is one height whatever view is showing', async () => {
    searchPeople.mockResolvedValue([ME]);
    wrapPopover();
    const content = () => screen.getByTestId('composer-filters-panel').closest('.rt-PopoverContent') as HTMLElement;
    expect(content().style.height).toBe('calc(var(--space-9) * 8)');
    openKind('Author');
    await screen.findByText('Alex Kim (you)');
    expect(content().style.height).toBe('calc(var(--space-9) * 8)');
    expect(content().style.overflow).toBe('hidden');
    expect(screen.getByRole('listbox').style.overflowY).toBe('auto');
  });

  it('C11: the phone sheet shows its own title, so the home view leaves its own out', () => {
    wrap(<ComposerFiltersPanel hideTitle />);
    expect(screen.queryByText('Answer only from')).toBeNull();
    expect(screen.queryByText('Applies to your next question and stays until you remove it.')).toBeNull();
    expect(kindRowIds()).toHaveLength(3);
  });
});

describe('Filters button badge', () => {
  it('shows nothing when no value is chosen, and never moves the button', () => {
    wrap(<ComposerFiltersButton iconColor="var(--gray-11)" />);
    expect(screen.queryByTestId('composer-filters-badge')).toBeNull();
    expect(screen.getByRole('button', { name: 'Filters' })).toBeTruthy();
  });

  it('counts the chosen values, not the controls that hold them', () => {
    filters().setPeople(NEW_CHAT_KEY, [
      { id: 'u1', name: 'Priya Shah' },
      { id: 'u2', name: 'Sam Lee' },
    ]);
    filters().setModifiers(NEW_CHAT_KEY, [{ id: 'p-arjun', name: 'Arjun Rao' }]);
    wrap(<ComposerFiltersButton iconColor="var(--gray-11)" />);
    expect(screen.getByTestId('composer-filters-badge').textContent).toBe('3');
    expect(screen.getByRole('button', { name: 'Filters, 3 set' })).toBeTruthy();
  });
});

describe('People view (Author)', () => {
  const authorView = async (rows: unknown[]) => {
    searchPeople.mockResolvedValue(rows);
    const view = wrap(<ComposerFiltersPanel agentKey="agent-1" />);
    openKind('Author');
    return view;
  };

  it('lists you first, then the others, for an empty field, asking for authors', async () => {
    await authorView([PRIYA, ME, SAM]);
    await screen.findByText('Alex Kim (you)');
    expect(searchPeople.mock.calls[0][0]).toEqual({ q: '', agentKey: 'agent-1' });
    expect(screen.getAllByRole('option').map((o) => o.textContent)).toEqual(['AKAlex Kim (you)', 'PSPriya Shah', 'SLSam Lee']);
  });

  it('lists members with nothing you can read under Other members, after the authors, and keys through both', async () => {
    const BO = { id: 'u-bo', name: 'Bo Chen', isCurrentUser: false, linked: false };
    await authorView([ME, BO, PRIYA]);
    await screen.findByText('Bo Chen');
    const people = screen.getByRole('group', { name: 'People' });
    const members = screen.getByRole('group', { name: 'Other members' });
    expect(Array.from(people.querySelectorAll('[role="option"]')).map((o) => o.textContent)).toEqual(['AKAlex Kim (you)', 'PSPriya Shah']);
    expect(Array.from(members.querySelectorAll('[role="option"]')).map((o) => o.textContent)).toEqual(['BCBo Chen']);
    expect(members.textContent).toContain('Nothing recent by them is in what you can access here.');
    fireEvent.keyDown(search(), { key: 'ArrowDown' });
    fireEvent.keyDown(search(), { key: 'ArrowDown' });
    fireEvent.keyDown(search(), { key: 'Enter' });
    expect(filters().get(NEW_CHAT_KEY).people.map((p) => p.id)).toEqual(['u-bo']);
  });

  it('a name only members match shows them alone, with no "No people match" above them', async () => {
    await authorView([{ id: 'u-bo', name: 'Bo Chen', isCurrentUser: false, linked: false }]);
    fireEvent.change(search(), { target: { value: 'bo' } });
    const members = await screen.findByRole('group', { name: 'Other members' });
    expect(within(members).getByText('Bo Chen')).toBeTruthy();
    expect(screen.queryByText('No people match. Type more of the name.')).toBeNull();
    expect(screen.queryByRole('group', { name: 'People' })).toBeNull();
  });

  it('a name nobody matches says No people match', async () => {
    await authorView([]);
    fireEvent.change(search(), { target: { value: 'zzz' } });
    expect(await screen.findByText('No people match. Type more of the name.')).toBeTruthy();
  });

  it('two letters that match nobody ask for a third, since a part of a name is matched from three', async () => {
    await authorView([]);
    fireEvent.change(search(), { target: { value: 'zz' } });
    expect(await screen.findByText('No people match. Type at least 3 letters to search part of a name.')).toBeTruthy();
  });

  it('shows no Other members group when every person is linked', async () => {
    await authorView([ME, PRIYA]);
    await screen.findByText('Priya Shah');
    expect(screen.queryByRole('group', { name: 'Other members' })).toBeNull();
  });

  it('asks nothing for one letter, then looks up two, and ticks a person', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      await authorView([]);
      await waitFor(() => expect(searchPeople).toHaveBeenCalledTimes(1));
      searchPeople.mockResolvedValue([{ id: 'p-arjun', name: 'Arjun Rao', isCurrentUser: false }]);
      fireEvent.change(search(), { target: { value: 'a' } });
      await act(async () => {
        vi.advanceTimersByTime(400);
      });
      expect(searchPeople).toHaveBeenCalledTimes(1);
      expect(screen.getByText('Type at least 3 letters to find people.')).toBeTruthy();
      fireEvent.change(search(), { target: { value: 'ar' } });
      await act(async () => {
        vi.advanceTimersByTime(400);
      });
      await waitFor(() => expect(searchPeople).toHaveBeenCalledTimes(2));
      expect(searchPeople.mock.calls[1][0]).toEqual({ q: 'ar', agentKey: 'agent-1' });
      fireEvent.click(await screen.findByText('Arjun Rao'));
      expect(filters().get(NEW_CHAT_KEY).people).toEqual([{ id: 'p-arjun', name: 'Arjun Rao' }]);
      expect(screen.getByRole('option', { name: /Arjun Rao/ }).getAttribute('aria-selected')).toBe('true');
    } finally {
      vi.useRealTimers();
    }
  });

  it('says so when nobody matches, and when the lookup fails, keeping the chosen filters (TS-FAIL-04)', async () => {
    filters().setModifiers(NEW_CHAT_KEY, [{ id: 'p-arjun', name: 'Arjun Rao' }]);
    const first = await authorView([]);
    expect(await screen.findByText('No people match. Type more of the name.')).toBeTruthy();
    first.unmount();
    searchPeople.mockRejectedValue(new Error('503'));
    wrap(<ComposerFiltersPanel />);
    openKind('Author');
    expect(await screen.findByText("Couldn't load people.")).toBeTruthy();
    expect(filters().get(NEW_CHAT_KEY).modifiers).toEqual([{ id: 'p-arjun', name: 'Arjun Rao' }]);
  });

  it('a failed lookup has a Try again button that asks once more, and the lookup is never asked again by itself', async () => {
    searchPeople.mockRejectedValue(new Error('503'));
    wrap(<ComposerFiltersPanel />);
    openKind('Author');
    await screen.findByText("Couldn't load people.");
    await act(async () => new Promise((r) => setTimeout(r, 50)));
    expect(searchPeople).toHaveBeenCalledTimes(1);
    searchPeople.mockResolvedValue([PRIYA]);
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    expect(await screen.findByText('Priya Shah')).toBeTruthy();
    expect(searchPeople).toHaveBeenCalledTimes(2);
    expect(screen.queryByText("Couldn't load people.")).toBeNull();
  });

  it('Up and Down move through the rows, Enter and Space tick, Backspace removes the last value', async () => {
    await authorView([ME, PRIYA, SAM]);
    await screen.findByText('Sam Lee');
    fireEvent.keyDown(search(), { key: 'Enter' });
    expect(filters().get(NEW_CHAT_KEY).people.map((p) => p.id)).toEqual(['u-me']);
    fireEvent.keyDown(search(), { key: 'ArrowDown' });
    fireEvent.keyDown(search(), { key: ' ' });
    expect(filters().get(NEW_CHAT_KEY).people.map((p) => p.id)).toEqual(['u-me', 'p-priya']);
    fireEvent.keyDown(search(), { key: 'ArrowUp' });
    fireEvent.keyDown(search(), { key: 'ArrowUp' });
    fireEvent.keyDown(search(), { key: 'Enter' });
    expect(filters().get(NEW_CHAT_KEY).people.map((p) => p.id)).toEqual(['u-me', 'p-priya', 'p-sam']);
    fireEvent.keyDown(search(), { key: 'Backspace' });
    expect(filters().get(NEW_CHAT_KEY).people.map((p) => p.id)).toEqual(['u-me', 'p-priya']);
  });

  it('Backspace with letters typed edits the text and removes nothing', async () => {
    filters().setPeople(NEW_CHAT_KEY, [{ id: 'u1', name: 'Priya Shah' }]);
    await authorView([]);
    fireEvent.change(search(), { target: { value: 'a' } });
    expect(fireEvent.keyDown(search(), { key: 'Backspace' })).toBe(true);
    expect(filters().get(NEW_CHAT_KEY).people).toHaveLength(1);
  });

  it('Backspace on an empty field with nothing chosen is left to the browser', async () => {
    await authorView([ME]);
    await screen.findByText('Alex Kim (you)');
    expect(fireEvent.keyDown(search(), { key: 'Backspace' })).toBe(true);
  });

  it('Space is a space once you have typed', async () => {
    await authorView([PRIYA]);
    await screen.findByText('Priya Shah');
    fireEvent.change(search(), { target: { value: 'priya' } });
    fireEvent.keyDown(search(), { key: ' ' });
    expect(filters().get(NEW_CHAT_KEY).people).toEqual([]);
  });

  it('the picker stops at 20 people and says so in this kind only', async () => {
    filters().setPeople(NEW_CHAT_KEY, Array.from({ length: 20 }, (_, i) => ({ id: `p-${i}`, name: `Person ${i}` })));
    await authorView([{ id: 'p-extra', name: 'Extra Person', isCurrentUser: false }]);
    expect(screen.getByRole('status').textContent).toBe('You can choose up to 20 people.');
    fireEvent.click(await screen.findByText('Extra Person'));
    expect(filters().get(NEW_CHAT_KEY).people).toHaveLength(20);
    expect(filters().get(NEW_CHAT_KEY).people.some((p) => p.id === 'p-extra')).toBe(false);
    expect(screen.getByRole('option', { name: /Extra Person/ }).getAttribute('aria-disabled')).toBe('true');
    fireEvent.click(backButton());
    expect(screen.queryByRole('status')).toBeNull();
  });

  it('shows only its own note, and only while the kind holds a value', async () => {
    await authorView([PRIYA]);
    await screen.findByText('Priya Shah');
    expect(screen.queryByText(/left out while/)).toBeNull();
    fireEvent.click(screen.getByText('Priya Shah'));
    expect(screen.getByText("Sources that don't record an author are left out while Author is set.")).toBeTruthy();
    expect(screen.queryByText(/who last modified/)).toBeNull();
  });

  it('the list is the one scroller, and the loading line is not a listbox child', async () => {
    searchPeople.mockReturnValue(new Promise(() => undefined));
    wrap(<ComposerFiltersPanel />);
    openKind('Author');
    expect(screen.getByText('Loading...')).toBeTruthy();
    expect(screen.queryAllByRole('status')).toHaveLength(0);
  });

  it('a full page of people says more may exist; a shorter one does not', async () => {
    const page = (n: number, linkedFrom = n) =>
      Array.from({ length: n }, (_, i) => ({ id: `p-${i}`, name: `Person ${String(i).padStart(2, '0')}`, isCurrentUser: false, linked: i < linkedFrom }));
    const first = await authorView(page(19));
    await screen.findByText('Person 18');
    expect(screen.queryByTestId('composer-filter-people-more')).toBeNull();
    first.unmount();
    await authorView(page(20, 15));
    await screen.findByText('Person 19');
    const note = screen.getByTestId('composer-filter-people-more');
    expect(note.textContent).toBe('Showing the first 20 people. Type a name to find others.');
    expect(screen.getByRole('group', { name: 'Other members' }).contains(note)).toBe(true);
  });

  it('a person without a stored name reads "Unnamed person" on its row', async () => {
    filters().setPeople(NEW_CHAT_KEY, [{ id: 'u-raw-id', name: '' }]);
    wrap(<ComposerFiltersPanel />);
    expect(kindRow('Author').getAttribute('aria-label')).toBe('Author: Unnamed person');
    expect(screen.queryByText('u-raw-id')).toBeNull();
  });

  it('C3: a key the field handles never reaches the composer, and Enter never sends the message', async () => {
    searchPeople.mockResolvedValue([ME, PRIYA]);
    const seen = vi.fn();
    const onSubmit = vi.fn((e: React.FormEvent) => e.preventDefault());
    wrap(
      <form onSubmit={onSubmit} onKeyDown={(e) => seen(e.key)}>
        <ComposerFiltersPanel />
      </form>,
    );
    // Home too: its rows take the same keys.
    for (const key of ['ArrowDown', 'ArrowUp', 'Enter']) {
      if (key === 'Enter') break;
      expect(fireEvent.keyDown(search(), { key })).toBe(false);
    }
    fireEvent.keyDown(search(), { key: 'Enter' });
    await screen.findByText('Priya Shah');
    for (const key of ['ArrowDown', 'ArrowUp', 'Enter', 'Backspace', ' ', 'Enter']) {
      expect(fireEvent.keyDown(search(), { key })).toBe(false);
    }
    fireEvent.keyDown(search(), { key: 'a' });
    expect(seen.mock.calls.map((c) => c[0])).toEqual(['a']);
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it('C3: typing starts the highlight again at the first row', async () => {
    await authorView([ME, PRIYA, SAM]);
    await screen.findByText('Sam Lee');
    fireEvent.keyDown(search(), { key: 'ArrowDown' });
    fireEvent.keyDown(search(), { key: 'ArrowDown' });
    expect(search().getAttribute('aria-activedescendant')).toBe('composer-filter-opt-author-p-sam');
    fireEvent.change(search(), { target: { value: 'pr' } });
    await waitFor(() => expect(search().getAttribute('aria-activedescendant')).toBe('composer-filter-opt-author-u-me'));
  });

  it('C5: the listbox holds only groups and options', async () => {
    searchPeople.mockRejectedValue(new Error('503'));
    wrap(<ComposerFiltersPanel />);
    openKind('Author');
    await screen.findByText("Couldn't load people.");
    expect(screen.getByRole('listbox').querySelectorAll('[role="status"]')).toHaveLength(0);
  });

  it('rows of an older query are not selectable while a newer query is pending; finished results stay selectable', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      await authorView([PRIYA]);
      fireEvent.change(search(), { target: { value: 'pr' } });
      await act(async () => {
        vi.advanceTimersByTime(400);
      });
      await screen.findByText('Priya Shah');
      fireEvent.keyDown(search(), { key: 'Enter' });
      expect(filters().get(NEW_CHAT_KEY).people.map((p) => p.id)).toEqual(['p-priya']);
      fireEvent.keyDown(search(), { key: 'Enter' });
      expect(filters().get(NEW_CHAT_KEY).people).toEqual([]);
      searchPeople.mockReturnValue(new Promise(() => undefined));
      fireEvent.change(search(), { target: { value: 'sa' } });
      expect(screen.queryByText('Priya Shah')).toBeNull();
      fireEvent.keyDown(search(), { key: 'Enter' });
      await act(async () => {
        vi.advanceTimersByTime(400);
      });
      fireEvent.keyDown(search(), { key: 'Enter' });
      expect(filters().get(NEW_CHAT_KEY).people).toEqual([]);
    } finally {
      vi.useRealTimers();
    }
  });

  it('Up and Down scroll the active row into view', async () => {
    await authorView([ME, PRIYA, SAM]);
    await screen.findByText('Sam Lee');
    const spy = vi.spyOn(Element.prototype, 'scrollIntoView').mockImplementation(() => undefined);
    try {
      fireEvent.keyDown(search(), { key: 'ArrowDown' });
      await waitFor(() => expect(spy).toHaveBeenCalled());
      expect(spy.mock.instances.at(-1)).toBe(screen.getByRole('option', { name: /Priya Shah/ }));
      expect(spy).toHaveBeenLastCalledWith({ block: 'nearest' });
    } finally {
      spy.mockRestore();
    }
  });

  it('Enter that confirms an IME composition ticks nothing', async () => {
    await authorView([ME, PRIYA]);
    await screen.findByText('Priya Shah');
    fireEvent.keyDown(search(), { key: 'Enter', isComposing: true });
    fireEvent.keyDown(search(), { key: 'Enter', keyCode: 229 });
    expect(filters().get(NEW_CHAT_KEY).people).toEqual([]);
    fireEvent.keyDown(search(), { key: 'Enter' });
    expect(filters().get(NEW_CHAT_KEY).people.map((p) => p.id)).toEqual(['u-me']);
  });
});

describe('People view (Last modified by)', () => {
  it('asks the lookup for editors only here, and ticks into modifiers, not authors', async () => {
    searchPeople.mockResolvedValue([ME, PRIYA]);
    wrap(<ComposerFiltersPanel agentKey="agent-1" />);
    openKind('Last modified by');
    await screen.findByText('Priya Shah');
    expect(searchPeople.mock.calls[0][0]).toEqual({ q: '', agentKey: 'agent-1', role: 'editor' });
    fireEvent.click(screen.getByText('Priya Shah'));
    expect(filters().get(NEW_CHAT_KEY).modifiers).toEqual([{ id: 'p-priya', name: 'Priya Shah' }]);
    expect(filters().get(NEW_CHAT_KEY).people).toEqual([]);
    expect(screen.getByText("Sources that don't record who last modified them are left out while Last modified by is set.")).toBeTruthy();
    expect(screen.queryByText(/record an author/)).toBeNull();
  });

  it('a person can be both an author and a last editor, ticked in each view on its own', async () => {
    filters().setPeople(NEW_CHAT_KEY, [{ id: 'p-priya', name: 'Priya Shah' }]);
    searchPeople.mockResolvedValue([PRIYA]);
    wrap(<ComposerFiltersPanel />);
    openKind('Last modified by');
    expect((await screen.findByRole('option', { name: /Priya Shah/ })).getAttribute('aria-selected')).toBe('false');
    fireEvent.click(screen.getByText('Priya Shah'));
    fireEvent.click(backButton());
    expect(kindRow('Author').getAttribute('aria-label')).toBe('Author: Priya Shah');
    expect(kindRow('Last modified by').getAttribute('aria-label')).toBe('Last modified by: Priya Shah');
  });

  it('a lookup with no editors says No people match', async () => {
    searchPeople.mockResolvedValue([]);
    wrap(<ComposerFiltersPanel />);
    openKind('Last modified by');
    expect(await screen.findByText('No people match. Type more of the name.')).toBeTruthy();
  });

  it('Clear all removes both fields, and Undo puts both back', () => {
    filters().setPeople(NEW_CHAT_KEY, [{ id: 'u1', name: 'Priya Shah' }]);
    filters().setModifiers(NEW_CHAT_KEY, [{ id: 'p-arjun', name: 'Arjun Rao' }]);
    filters().setDate(NEW_CHAT_KEY, { field: 'created', before: '2026-12-09' });
    wrap(<ComposerFiltersPanel />);
    expect(screen.getByText('3 selected')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Clear all' }));
    expect(filters().get(NEW_CHAT_KEY).modifiers).toEqual([]);
    expect(filters().get(NEW_CHAT_KEY).date).toBeUndefined();
    const [title, options] = toastSuccess.mock.calls[0] as [string, { description: string; action: { label: string; onClick: () => void } }];
    expect(title).toBe('Filters cleared');
    expect(options.description).toBe('Your next question is no longer limited by person or date.');
    act(() => options.action.onClick());
    expect(filters().get(NEW_CHAT_KEY).people).toEqual([{ id: 'u1', name: 'Priya Shah' }]);
    expect(filters().get(NEW_CHAT_KEY).modifiers).toEqual([{ id: 'p-arjun', name: 'Arjun Rao' }]);
    expect(filters().get(NEW_CHAT_KEY).date).toEqual({ field: 'created', before: '2026-12-09' });
  });

  it('a new pick after Clear all dismisses the Undo toast; Undo itself dismisses nothing', async () => {
    searchPeople.mockResolvedValue([ME]);
    filters().setPeople(NEW_CHAT_KEY, [{ id: 'u1', name: 'Priya Shah' }]);
    wrap(
      <>
        <ComposerFiltersButton iconColor="var(--gray-11)" />
        <ComposerFiltersPanel />
      </>,
    );
    fireEvent.click(screen.getByRole('button', { name: 'Clear all' }));
    expect(toastDismiss).not.toHaveBeenCalled();
    const [, options] = toastSuccess.mock.calls[0] as unknown as [string, { action: { onClick: () => void } }];
    act(() => options.action.onClick());
    expect(toastDismiss).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Clear all' }));
    openKind('Author');
    fireEvent.click(await screen.findByText('Alex Kim (you)'));
    await waitFor(() => expect(toastDismiss).toHaveBeenCalledWith('toast-1'));
  });

  function Host() {
    const { key } = useComposerFilters();
    useNewChatStartsEmpty(key);
    return <ComposerFiltersPanel />;
  }

  it('Undo is withdrawn when the first question adopts the new chat, and kept while the conversation stays', async () => {
    filters().setPeople(NEW_CHAT_KEY, [{ id: 'p-priya', name: 'Priya Shah' }]);
    wrap(<Host />);
    fireEvent.click(screen.getByRole('button', { name: 'Clear all' }));
    expect(toastSuccess).toHaveBeenCalledTimes(1);
    expect(toastDismiss).not.toHaveBeenCalled();
    act(() => useChatStore.setState({ activeSlotId: 'slot-1' }));
    await waitFor(() => expect(toastDismiss).toHaveBeenCalledWith('toast-1'));
  });

  it('Undo is withdrawn when New chat leaves the conversation it would restore', async () => {
    useChatStore.setState({ activeSlotId: 'slot-1' });
    filters().setPeople('slot-1', [{ id: 'p-priya', name: 'Priya Shah' }]);
    wrap(<Host />);
    fireEvent.click(screen.getByRole('button', { name: 'Clear all' }));
    await act(async () => undefined);
    expect(toastDismiss).not.toHaveBeenCalled();
    act(() => useChatStore.setState({ activeSlotId: null }));
    await waitFor(() => expect(toastDismiss).toHaveBeenCalledWith('toast-1'));
  });

  it('Undo in an existing conversation is not withdrawn by anything but a pick', async () => {
    useChatStore.setState({ activeSlotId: 'slot-1' });
    filters().setPeople('slot-1', [{ id: 'p-priya', name: 'Priya Shah' }]);
    wrap(<Host />);
    fireEvent.click(screen.getByRole('button', { name: 'Clear all' }));
    await act(async () => undefined);
    expect(toastDismiss).not.toHaveBeenCalled();
  });
});

describe('Typing on home: hits grouped by kind', () => {
  const type = (value: string) => fireEvent.change(search(), { target: { value } });

  it('shows each field its own people, three at most each, from one request per field', async () => {
    const many = ['Ann Ames', 'Ben Bell', 'Cy Cole', 'Di Dunn', 'Ed Eve'].map((name, i) => ({ id: `p-${i}`, name, isCurrentUser: false }));
    searchPeople.mockResolvedValue(many);
    wrap(<ComposerFiltersPanel agentKey="agent-1" />);
    type('an');
    const author = await screen.findByRole('group', { name: 'Author' });
    const editor = screen.getByRole('group', { name: 'Last modified by' });
    for (const group of [author, editor]) {
      expect(Array.from(group.querySelectorAll('[role="option"]')).map((o) => o.textContent)).toEqual([
        'AAAnn Ames', 'BBBen Bell', 'CCCy Cole', expect.stringContaining('Show all in')]);
    }
    expect(within(author).getByText('Show all in Author')).toBeTruthy();
    expect(within(editor).getByText('Show all in Last modified by')).toBeTruthy();
    await waitFor(() => expect(searchPeople).toHaveBeenCalledTimes(2));
    const asked = searchPeople.mock.calls.map((c) => c[0]);
    expect(asked).toContainEqual({ q: 'an', agentKey: 'agent-1' });
    expect(asked).toContainEqual({ q: 'an', agentKey: 'agent-1', role: 'editor' });
    // The kind rows are gone while hits show.
    expect(screen.queryByTestId('composer-filter-kinds')).toBeNull();
  });

  it('a person who only edited records still shows under Last modified by, and not under Author', async () => {
    const EDITOR_ONLY = { id: 'p-ed', name: 'Eddie Only', isCurrentUser: false };
    searchPeople.mockImplementation(async (q: { role?: string }) => (q.role === 'editor' ? [EDITOR_ONLY] : []));
    wrap(<ComposerFiltersPanel agentKey="agent-1" />);
    type('ed');
    const editor = await screen.findByRole('group', { name: 'Last modified by' });
    expect(within(editor).getByText('Eddie Only')).toBeTruthy();
    expect(screen.queryByRole('group', { name: 'Author' })).toBeNull();
  });

  it('a tick sets the kind of its own group, and the same person stays unticked under the other kind', async () => {
    searchPeople.mockResolvedValue([PRIYA]);
    wrap(<ComposerFiltersPanel />);
    type('pr');
    const editor = await screen.findByRole('group', { name: 'Last modified by' });
    fireEvent.click(within(editor).getByText('Priya Shah'));
    expect(filters().get(NEW_CHAT_KEY).modifiers).toEqual([{ id: 'p-priya', name: 'Priya Shah' }]);
    expect(filters().get(NEW_CHAT_KEY).people).toEqual([]);
    expect(within(editor).getByRole('option', { name: /Priya Shah/ }).getAttribute('aria-selected')).toBe('true');
    expect(within(screen.getByRole('group', { name: 'Author' })).getByRole('option', { name: /Priya Shah/ }).getAttribute('aria-selected')).toBe('false');
    fireEvent.click(within(screen.getByRole('group', { name: 'Author' })).getByText('Priya Shah'));
    expect(filters().get(NEW_CHAT_KEY).people).toEqual([{ id: 'p-priya', name: 'Priya Shah' }]);
  });

  it('keys cross the groups, Enter ticks a hit, and Enter on Show all opens that kind with the text carried over', async () => {
    searchPeople.mockResolvedValue([PRIYA, SAM]);
    wrap(<ComposerFiltersPanel />);
    type('sa');
    await screen.findByText('Show all in Author');
    // Author: Priya, Sam, Show all; Last modified by: Priya, Sam, Show all.
    fireEvent.keyDown(search(), { key: 'Enter' });
    expect(filters().get(NEW_CHAT_KEY).people.map((p) => p.id)).toEqual(['p-priya']);
    for (let i = 0; i < 3; i += 1) fireEvent.keyDown(search(), { key: 'ArrowDown' });
    fireEvent.keyDown(search(), { key: 'Enter' });
    expect(filters().get(NEW_CHAT_KEY).modifiers.map((p) => p.id)).toEqual(['p-priya']);
    fireEvent.keyDown(search(), { key: 'ArrowDown' });
    fireEvent.keyDown(search(), { key: 'ArrowDown' });
    fireEvent.keyDown(search(), { key: 'Enter' });
    expect(screen.getByTestId('composer-filters-panel').getAttribute('data-view')).toBe('editor');
    expect((search() as HTMLInputElement).value).toBe('sa');
    await waitFor(() => expect(searchPeople.mock.calls.at(-1)![0]).toEqual({ q: 'sa', agentKey: undefined, role: 'editor' }));
  });

  it('clicking Show all in Author opens the Author view', async () => {
    searchPeople.mockResolvedValue([PRIYA]);
    wrap(<ComposerFiltersPanel />);
    type('pr');
    fireEvent.click(await screen.findByText('Show all in Author'));
    expect(screen.getByTestId('composer-filters-panel').getAttribute('data-view')).toBe('author');
    expect(screen.getByRole('region', { name: 'Author' })).toBeTruthy();
  });

  it('one letter says to type more, and asks nothing', async () => {
    wrap(<ComposerFiltersPanel />);
    type('p');
    expect(await screen.findByText('Type at least 3 letters to find people.')).toBeTruthy();
    expect(searchPeople).not.toHaveBeenCalled();
  });

  it('a failed lookup says so with Try again', async () => {
    searchPeople.mockRejectedValue(new Error('503'));
    wrap(<ComposerFiltersPanel />);
    type('pr');
    expect(await screen.findByText("Couldn't load people.")).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Try again' })).toBeTruthy();
  });

  it('clearing the text brings the kind rows back', async () => {
    searchPeople.mockResolvedValue([PRIYA]);
    wrap(<ComposerFiltersPanel />);
    type('pr');
    await screen.findByText('Show all in Author');
    type('');
    expect(screen.getByTestId('composer-filter-kinds')).toBeTruthy();
  });
});

describe('Date view', () => {
  // The picker stops at today (UTC), so the days these tests pick must not depend on the day they run.
  beforeEach(() => void vi.useFakeTimers({ toFake: ['Date'], now: new Date('2026-12-18T12:00:00Z') }));
  afterEach(() => void vi.useRealTimers());
  const day = (n: number) => screen.getByRole('button', { name: `2026-12-${String(n).padStart(2, '0')}` });
  const tab = (name: string) => screen.getByRole('tab', { name });
  const pickTab = (name: string) => {
    fireEvent.mouseDown(tab(name), { button: 0 });
    fireEvent.click(tab(name));
  };

  it('opens in place, with Date created first, the four modes and the calendar, and no popover or Apply', () => {
    wrap(<ComposerFiltersPanel />);
    openKind('Date');
    expect(screen.getByTestId('composer-filters-panel').getAttribute('data-view')).toBe('date');
    expect(screen.getByRole('radio', { name: 'Date created' }).getAttribute('aria-checked')).toBe('true');
    expect(screen.getByRole('radio', { name: 'Last updated' })).toBeTruthy();
    // Radix draws each tab's text twice (a bold copy keeps the width still).
    expect(screen.getAllByRole('tab').map((x) => (x.textContent as string).slice(0, (x.textContent as string).length / 2))).toEqual(['On', 'Before', 'After', 'Between']);
    expect(screen.getByTestId('date-range-inline')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Apply' })).toBeNull();
    expect(screen.queryByPlaceholderText(/./)).toBeNull();
    expect(screen.queryByText('Clear date')).toBeNull();
    expect(filters().get(NEW_CHAT_KEY).date).toBeUndefined();
    // Focus lands on the segmented control, since this view has no field.
    expect(document.activeElement).toBe(screen.getByRole('radio', { name: 'Date created' }));
  });

  it.each([
    ['On', [15], ['2026-12-15', '2026-12-15']],
    ['Before', [15], [undefined, '2026-12-15']],
    ['After', [15], ['2026-12-15', undefined]],
    ['Between', [10, 17], ['2026-12-10', '2026-12-17']],
  ] as const)('applies %s as soon as the dates are complete', (mode, days, expected) => {
    wrap(<ComposerFiltersPanel />);
    openKind('Date');
    fireEvent.click(screen.getByRole('radio', { name: 'Last updated' }));
    pickTab(mode);
    days.forEach((d, i) => {
      // Between waits for its second click.
      if (mode === 'Between' && i === 1) expect(filters().get(NEW_CHAT_KEY).date).toBeUndefined();
      fireEvent.click(day(d));
    });
    const date = filters().get(NEW_CHAT_KEY).date!;
    expect(date.field).toBe('modified');
    expect([date.after, date.before]).toEqual(expected);
  });

  it('Between with the end before the start still gives an ordered range', () => {
    wrap(<ComposerFiltersPanel />);
    openKind('Date');
    fireEvent.click(day(12));
    fireEvent.click(day(5));
    expect(filters().get(NEW_CHAT_KEY).date).toEqual({ field: 'created', after: '2026-12-05', before: '2026-12-12' });
  });

  it('changing the mode with a day already picked applies the new reading at once', () => {
    wrap(<ComposerFiltersPanel />);
    openKind('Date');
    pickTab('After');
    fireEvent.click(day(8));
    expect(filters().get(NEW_CHAT_KEY).date).toEqual({ field: 'created', after: '2026-12-08' });
    pickTab('Before');
    expect(filters().get(NEW_CHAT_KEY).date).toEqual({ field: 'created', before: '2026-12-08' });
  });

  it('Date created to Last updated keeps the dates', () => {
    filters().setDate(NEW_CHAT_KEY, { field: 'created', after: '2026-12-01', before: '2026-12-05' });
    wrap(<ComposerFiltersPanel />);
    openKind('Date');
    expect(screen.getByRole('radio', { name: 'Date created' }).getAttribute('aria-checked')).toBe('true');
    fireEvent.click(screen.getByRole('radio', { name: 'Last updated' }));
    expect(filters().get(NEW_CHAT_KEY).date).toEqual({ field: 'modified', after: '2026-12-01', before: '2026-12-05' });
  });

  it('shows the stored dates selected, and Clear date empties them and the calendar', () => {
    filters().setDate(NEW_CHAT_KEY, { field: 'created', after: '2026-12-01', before: '2026-12-05' });
    wrap(<ComposerFiltersPanel />);
    openKind('Date');
    expect(day(1).getAttribute('aria-pressed')).toBe('true');
    expect(day(5).getAttribute('aria-pressed')).toBe('true');
    fireEvent.click(screen.getByRole('button', { name: 'Clear date' }));
    expect(filters().get(NEW_CHAT_KEY).date).toBeUndefined();
    expect(day(1).getAttribute('aria-pressed')).toBe('false');
    expect(screen.queryByRole('button', { name: 'Clear date' })).toBeNull();
  });

  it('a day is reachable and pickable from the keyboard', () => {
    wrap(<ComposerFiltersPanel />);
    openKind('Date');
    pickTab('On');
    fireEvent.keyDown(day(9), { key: 'Enter' });
    expect(filters().get(NEW_CHAT_KEY).date).toEqual({ field: 'created', after: '2026-12-09', before: '2026-12-09' });
    expect(day(9).getAttribute('tabindex')).toBe('0');
    expect(day(20).getAttribute('aria-disabled')).toBe('true');
    expect(day(20).getAttribute('tabindex')).toBeNull();
  });

  it('cannot pick a day after today in UTC: early on the 19th in IST is still the 18th', () => {
    vi.setSystemTime(new Date('2026-12-18T20:00:00Z'));
    wrap(<ComposerFiltersPanel />);
    openKind('Date');
    pickTab('On');
    fireEvent.click(day(19));
    expect(day(19).getAttribute('aria-disabled')).toBe('true');
    expect(filters().get(NEW_CHAT_KEY).date).toBeUndefined();
    fireEvent.click(day(18));
    expect(filters().get(NEW_CHAT_KEY).date).toEqual({ field: 'created', after: '2026-12-18', before: '2026-12-18' });
  });

  it('todayUtc is the UTC day, not the local one', () => {
    expect(todayUtc(new Date('2026-12-19T00:30:00+05:30'))).toBe('2026-12-18');
    expect(todayUtc(new Date('2026-12-18T23:59:59Z'))).toBe('2026-12-18');
  });

  it('says why in the date view and on the chip, and stops when the date changes', () => {
    filters().setDate(NEW_CHAT_KEY, { field: 'created', after: '2026-12-19' });
    filters().markDateRefused(NEW_CHAT_KEY, "A date can't start in the future. Pick today or an earlier day, then send again.");
    const { unmount } = wrap(<ComposerFiltersRow onOpenFilters={() => undefined} />);
    expect(screen.getByTestId('composer-filters-date-refused').textContent).toContain("can't start in the future");
    // The failed answer's card announces it; the row line is not a second live region.
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.getByRole('button', { name: 'Date created after Dec 19, 2026' }).getAttribute('aria-invalid')).toBe('true');
    unmount();
    wrap(<ComposerFiltersPanel />);
    openKind('Date');
    expect(screen.getByTestId('composer-filters-date-refused-inline')).toBeTruthy();
    act(() => filters().setDate(NEW_CHAT_KEY, { field: 'created', after: '2026-12-18' }));
    expect(screen.queryByTestId('composer-filters-date-refused-inline')).toBeNull();
  });

  it('clamps a day past today to today when it is applied, whatever the picker still offered', () => {
    vi.setSystemTime(new Date('2026-12-19T00:10:00Z'));
    wrap(<ComposerFiltersPanel />);
    openKind('Date');
    pickTab('On');
    // The picker was drawn on the 19th (its last day offered); the clock is read again when the day is applied.
    vi.setSystemTime(new Date('2026-12-18T23:00:00Z'));
    fireEvent.click(day(19));
    expect(filters().get(NEW_CHAT_KEY).date).toEqual({ field: 'created', after: '2026-12-18', before: '2026-12-18' });
  });

  it('adds no live region of its own while the row and the date view are both on screen (the failed answer announces it)', () => {
    filters().setDate(NEW_CHAT_KEY, { field: 'created', after: '2026-12-19' });
    filters().markDateRefused(NEW_CHAT_KEY, "A date can't start in the future. Pick today or an earlier day, then send again.");
    wrap(
      <>
        <ComposerFiltersRow onOpenFilters={() => undefined} />
        <ComposerFiltersPanel />
      </>,
    );
    openKind('Date');
    expect(screen.queryAllByRole('alert')).toHaveLength(0);
    // The message is still on screen next to the picker.
    expect(screen.getByTestId('composer-filters-date-refused-inline').textContent).toContain("can't start in the future");
  });

  it('the footer has Clear date on the left and the count on the right, and no Clear all', () => {
    filters().setPeople(NEW_CHAT_KEY, [{ id: 'u1', name: 'Priya Shah' }]);
    filters().setDate(NEW_CHAT_KEY, { field: 'created', after: '2026-12-01' });
    wrap(<ComposerFiltersPanel />);
    openKind('Date');
    const footer = screen.getByTestId('composer-filters-footer');
    expect(within(footer).getByText('Clear date')).toBeTruthy();
    expect(within(footer).getByText('2 selected')).toBeTruthy();
    expect(within(footer).queryByText('Clear all')).toBeNull();
  });
});

describe('Chips above the message box', () => {
  const chipRow = (onOpen = () => undefined) => wrap(<ComposerFiltersRow onOpenFilters={onOpen} />);

  it('shows nothing when no filter is set', () => {
    const { container } = chipRow();
    expect(container.querySelector('[data-testid="composer-filters-row"]')).toBeNull();
  });

  it('every chip names its kind: field, operator, value', () => {
    filters().setPeople(NEW_CHAT_KEY, [{ id: 'u1', name: 'Priya Shah' }]);
    filters().setModifiers(NEW_CHAT_KEY, [{ id: 'p-arjun', name: 'Arjun Rao' }]);
    chipRow();
    expect(screen.getByText('Answer only from')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Author is Priya Shah' })).toBeTruthy();
    // "by" already reads as a sentence, so there is no "is".
    expect(screen.getByRole('button', { name: 'Last modified by Arjun Rao' })).toBeTruthy();
  });

  it('several people read "any of N people" and list the names in the accessible name', () => {
    filters().setPeople(NEW_CHAT_KEY, [{ id: 'u1', name: 'Priya Shah' }, { id: 'p-arjun', name: 'Arjun Rao' }]);
    filters().setModifiers(NEW_CHAT_KEY, [{ id: 'u1', name: 'Priya Shah' }, { id: 'p-arjun', name: 'Arjun Rao' }]);
    chipRow();
    expect(screen.getByRole('button', { name: 'Author is any of 2 people: Priya Shah, Arjun Rao' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Last modified by is any of 2 people: Priya Shah, Arjun Rao' })).toBeTruthy();
  });

  it.each([
    ['on', { field: 'created', after: '2026-12-03', before: '2026-12-03' }, 'Date created on Dec 3, 2026'],
    ['before', { field: 'created', before: '2026-12-03' }, 'Date created before Dec 3, 2026'],
    ['after', { field: 'modified', after: '2026-12-03' }, 'Last updated after Dec 3, 2026'],
    ['between', { field: 'modified', after: '2026-12-01', before: '2026-12-05' }, 'Last updated Dec 1 to Dec 5, 2026'],
    ['between years', { field: 'created', after: '2025-12-30', before: '2026-01-02' }, 'Date created Dec 30, 2025 to Jan 2, 2026'],
  ] as const)('date %s reads in the locale, never as ISO', (_m, date, text) => {
    filters().setDate(NEW_CHAT_KEY, date);
    chipRow();
    expect(screen.getByRole('button', { name: text })).toBeTruthy();
    expect(screen.queryByText(/2026-12/)).toBeNull();
  });

  it('clears on its own, leaving the other chips, and the button badge counts it', () => {
    filters().setPeople(NEW_CHAT_KEY, [{ id: 'u1', name: 'Priya Shah' }]);
    filters().setDate(NEW_CHAT_KEY, { field: 'created', after: '2026-12-01' });
    const { unmount } = wrap(<ComposerFiltersButton iconColor="var(--gray-11)" />);
    expect(screen.getByTestId('composer-filters-badge').textContent).toBe('2');
    unmount();
    chipRow();
    fireEvent.click(screen.getByRole('button', { name: 'Clear Date created filter' }));
    expect(filters().get(NEW_CHAT_KEY).date).toBeUndefined();
    expect(filters().get(NEW_CHAT_KEY).people).toHaveLength(1);
  });

  it('chips removable, with focus moving to the next chip and then to the message box', async () => {
    filters().setPeople(NEW_CHAT_KEY, [{ id: 'u1', name: 'Priya Shah' }]);
    filters().setModifiers(NEW_CHAT_KEY, [{ id: 'p-arjun', name: 'Arjun Rao' }]);
    const onEmptied = vi.fn();
    wrap(<ComposerFiltersRow onOpenFilters={() => undefined} onEmptied={onEmptied} />);
    fireEvent.click(screen.getByRole('button', { name: 'Clear Author filter' }));
    expect(filters().get(NEW_CHAT_KEY).people).toEqual([]);
    await waitFor(() => expect(document.activeElement?.getAttribute('aria-label')).toBe('Clear Last modified by filter'));
    fireEvent.click(screen.getByRole('button', { name: 'Clear Last modified by filter' }));
    await waitFor(() => expect(onEmptied).toHaveBeenCalledTimes(1));
  });

  it('a person without a stored name reads "Unnamed person", never the id', () => {
    filters().setPeople(NEW_CHAT_KEY, [{ id: 'u-raw-id', name: '' }]);
    chipRow();
    expect(screen.getByRole('button', { name: 'Author is Unnamed person' })).toBeTruthy();
    expect(screen.queryByText('u-raw-id')).toBeNull();
  });

  it('a kept clause with other roles shows as a chip that can be cleared', () => {
    useComposerFiltersStore.getState().replay('slot-o', {
      apps: [],
      kb: [],
      people: [{ roles: ['author', 'editor'], ids: ['p-1'], labels: ['Arjun Rao'] }],
    } as never);
    useChatStore.setState({ activeSlotId: 'slot-o' });
    chipRow();
    fireEvent.click(screen.getByRole('button', { name: 'Clear People filter' }));
    expect(filters().get('slot-o').others ?? []).toEqual([]);
  });

  it("reads the active conversation's filters only", () => {
    filters().setPeople('slot-a', [{ id: 'u1', name: 'Priya Shah' }]);
    useChatStore.setState({ activeSlotId: 'slot-b' });
    const { container } = chipRow();
    expect(container.querySelector('[data-testid="composer-filters-row"]')).toBeNull();
  });

  it.each([
    ['Author is Priya Shah', 'author'],
    ['Last modified by Arjun Rao', 'editor'],
    ['Date created after Dec 1, 2026', 'date'],
  ])('the chip "%s" opens the filters on its own kind', (name, view) => {
    filters().setPeople(NEW_CHAT_KEY, [{ id: 'u1', name: 'Priya Shah' }]);
    filters().setModifiers(NEW_CHAT_KEY, [{ id: 'p-arjun', name: 'Arjun Rao' }]);
    filters().setDate(NEW_CHAT_KEY, { field: 'created', after: '2026-12-01' });
    searchPeople.mockResolvedValue([]);
    const onOpen = vi.fn();
    const { unmount } = chipRow(onOpen);
    fireEvent.click(screen.getByRole('button', { name }));
    expect(onOpen).toHaveBeenCalledTimes(1);
    unmount();
    // The host opens the panel after the chip asked: it lands on that kind, not on home.
    wrap(<ComposerFiltersPanel />);
    expect(screen.getByTestId('composer-filters-panel').getAttribute('data-view')).toBe(view);
  });

  it('a chip pressed while the panel is already open moves it to that kind', () => {
    filters().setModifiers(NEW_CHAT_KEY, [{ id: 'p-arjun', name: 'Arjun Rao' }]);
    searchPeople.mockResolvedValue([]);
    wrap(
      <>
        <ComposerFiltersRow onOpenFilters={() => undefined} />
        <ComposerFiltersPanel />
      </>,
    );
    expect(screen.getByTestId('composer-filters-panel').getAttribute('data-view')).toBe('home');
    fireEvent.click(screen.getByRole('button', { name: 'Last modified by Arjun Rao' }));
    expect(screen.getByTestId('composer-filters-panel').getAttribute('data-view')).toBe('editor');
  });

  it('a request that nobody took does not leak into the next plain opening', () => {
    filters().setDate(NEW_CHAT_KEY, { field: 'created', after: '2026-12-01' });
    const { unmount } = chipRow();
    fireEvent.click(screen.getByRole('button', { name: 'Date created after Dec 1, 2026' }));
    unmount();
    const first = wrap(<ComposerFiltersPanel />);
    expect(screen.getByTestId('composer-filters-panel').getAttribute('data-view')).toBe('date');
    first.unmount();
    wrap(<ComposerFiltersPanel />);
    expect(screen.getByTestId('composer-filters-panel').getAttribute('data-view')).toBe('home');
  });
});

describe('Keyboard, back and focus in the popover', () => {
  it('Escape steps back from a kind to home, then closes the popover', async () => {
    searchPeople.mockResolvedValue([ME]);
    const onOpenChange = vi.fn();
    wrapPopover(onOpenChange);
    openKind('Author');
    await screen.findByText('Alex Kim (you)');
    fireEvent.keyDown(search(), { key: 'Escape' });
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(screen.getByTestId('composer-filters-panel').getAttribute('data-view')).toBe('home');
    expect(search().getAttribute('aria-activedescendant')).toBe('composer-filter-kind-author');
    fireEvent.keyDown(search(), { key: 'Escape' });
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it('Escape in the date view steps back too, with focus back on the field', () => {
    const onOpenChange = vi.fn();
    wrapPopover(onOpenChange);
    openKind('Date');
    fireEvent.keyDown(document.activeElement as Element, { key: 'Escape' });
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(screen.getByTestId('composer-filters-panel').getAttribute('data-view')).toBe('home');
    expect(document.activeElement).toBe(search());
  });

  it('Left on an empty field steps back, but not with text typed', async () => {
    searchPeople.mockResolvedValue([ME]);
    wrap(<ComposerFiltersPanel />);
    openKind('Author');
    fireEvent.change(search(), { target: { value: 'al' } });
    expect(fireEvent.keyDown(search(), { key: 'ArrowLeft' })).toBe(true);
    expect(screen.getByTestId('composer-filters-panel').getAttribute('data-view')).toBe('author');
    fireEvent.change(search(), { target: { value: '' } });
    fireEvent.keyDown(search(), { key: 'ArrowLeft' });
    expect(screen.getByTestId('composer-filters-panel').getAttribute('data-view')).toBe('home');
  });

  it('on home Down and Up move through the rows, Right and Enter open one, and the field keeps focus', () => {
    searchPeople.mockResolvedValue([]);
    wrap(<ComposerFiltersPanel />);
    expect(search().getAttribute('aria-activedescendant')).toBe('composer-filter-kind-author');
    fireEvent.keyDown(search(), { key: 'ArrowDown' });
    expect(search().getAttribute('aria-activedescendant')).toBe('composer-filter-kind-editor');
    fireEvent.keyDown(search(), { key: 'ArrowUp' });
    fireEvent.keyDown(search(), { key: 'ArrowUp' });
    // Up from the first row wraps to the last.
    expect(search().getAttribute('aria-activedescendant')).toBe('composer-filter-kind-date');
    fireEvent.keyDown(search(), { key: 'ArrowRight' });
    expect(screen.getByTestId('composer-filters-panel').getAttribute('data-view')).toBe('date');
    fireEvent.click(backButton());
    fireEvent.keyDown(search(), { key: 'ArrowUp' });
    fireEvent.keyDown(search(), { key: 'Enter' });
    expect(screen.getByTestId('composer-filters-panel').getAttribute('data-view')).toBe('editor');
  });

  it('every handled key stops there, and Enter on home sends nothing', () => {
    const onSubmit = vi.fn((e: React.FormEvent) => e.preventDefault());
    const seen = vi.fn();
    wrap(
      <form onSubmit={onSubmit} onKeyDown={(e) => seen(e.key)}>
        <ComposerFiltersPanel />
      </form>,
    );
    expect(fireEvent.keyDown(search(), { key: 'ArrowDown' })).toBe(false);
    expect(fireEvent.keyDown(search(), { key: 'Enter' })).toBe(false);
    expect(seen).not.toHaveBeenCalled();
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it('Tab order in a view: back button, then the field', async () => {
    searchPeople.mockResolvedValue([ME]);
    wrap(<ComposerFiltersPanel />);
    openKind('Author');
    const order = Array.from(screen.getByTestId('composer-filters-panel').querySelectorAll<HTMLElement>('button, input, [tabindex="0"]'))
      .filter((el) => el.tabIndex >= 0)
      .map((el) => el.getAttribute('aria-label') ?? el.tagName);
    expect(order.slice(0, 2)).toEqual(['Back to filters', 'Search people']);
  });

  it('ARIA: the field is a combobox over the list, the rows are options in labelled groups, and the region is named by the kind', async () => {
    searchPeople.mockResolvedValue([ME, PRIYA]);
    wrap(<ComposerFiltersPanel />);
    expect(search().getAttribute('aria-controls')).toBe('composer-filter-list');
    expect(document.getElementById('composer-filter-list')?.getAttribute('role')).toBe('listbox');
    openKind('Author');
    await screen.findByText('Priya Shah');
    const list = screen.getByRole('listbox');
    expect(list.id).toBe('composer-filter-list');
    expect(list.getAttribute('aria-multiselectable')).toBe('true');
    expect(search().getAttribute('aria-controls')).toBe(list.id);
    expect(document.getElementById(search().getAttribute('aria-activedescendant')!)?.getAttribute('role')).toBe('option');
    expect(screen.getByRole('group', { name: 'People' })).toBeTruthy();
    expect(screen.getByRole('region', { name: 'Author' })).toBeTruthy();
  });

  it('a loading and a no-match line are polite live regions', async () => {
    searchPeople.mockResolvedValue([]);
    wrap(<ComposerFiltersPanel />);
    openKind('Author');
    expect(screen.getByText('Loading...').getAttribute('aria-live')).toBe('polite');
    expect((await screen.findByText('No people match. Type more of the name.')).getAttribute('aria-live')).toBe('polite');
  });
});
