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
const { useFiltersNav, requestFiltersView } = await import('../composer-filters-nav');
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


// A panel's commits, counted: a view that re-renders without cause (an effect that sets state each time it runs)
// shows up here as a count that grows with time instead of staying put.
function counted(node: React.ReactNode) {
  const commits = { n: 0 };
  const view = wrap(
    <React.Profiler id="panel" onRender={() => void (commits.n += 1)}>
      {node}
    </React.Profiler>,
  );
  return { commits, ...view };
}
const settle = (ms = 60) => act(async () => new Promise((r) => setTimeout(r, ms)));
const kindRow = (kind: string) => screen.getByRole('option', { name: new RegExp(`^${kind}:`) });
const openKind = (kind: string) => fireEvent.click(kindRow(kind));
const type = (value: string) => fireEvent.change(search(), { target: { value } });

describe('Render and request budgets', () => {
  it('home renders a bounded number of times, asks nothing, and stays still', async () => {
    const { commits } = counted(<ComposerFiltersPanel />);
    const atOpen = commits.n;
    expect(atOpen).toBeLessThanOrEqual(3);
    await settle(400);
    expect(commits.n).toBe(atOpen);
    expect(searchPeople).not.toHaveBeenCalled();
  });

  it('opening a people view is one request and a bounded number of renders, then nothing more happens', async () => {
    searchPeople.mockResolvedValue([ME, PRIYA, SAM]);
    const { commits } = counted(<ComposerFiltersPanel />);
    const before = commits.n;
    openKind('Author');
    await screen.findByText('Sam Lee');
    await settle(400);
    const used = commits.n - before;
    expect(used).toBeLessThanOrEqual(8);
    const after = commits.n;
    await settle(400);
    expect(commits.n).toBe(after);
    expect(searchPeople).toHaveBeenCalledTimes(1);
  });

  it('typing is debounced: a burst of letters is one request, and each letter is one bounded render', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      searchPeople.mockResolvedValue([PRIYA]);
      const { commits } = counted(<ComposerFiltersPanel />);
      openKind('Author');
      await waitFor(() => expect(searchPeople).toHaveBeenCalledTimes(1));
      const before = commits.n;
      for (const text of ['p', 'pr', 'pri', 'priy']) {
        type(text);
        await act(async () => void vi.advanceTimersByTime(100));
      }
      // Nothing has paused long enough yet: still the one request from opening.
      expect(searchPeople).toHaveBeenCalledTimes(1);
      await act(async () => void vi.advanceTimersByTime(400));
      await screen.findByText('Priya Shah');
      expect(searchPeople).toHaveBeenCalledTimes(2);
      expect(searchPeople.mock.calls[1][0]).toMatchObject({ q: 'priy' });
      expect(commits.n - before).toBeLessThanOrEqual(16);
      const after = commits.n;
      await act(async () => void vi.advanceTimersByTime(2000));
      expect(commits.n).toBe(after);
      expect(searchPeople).toHaveBeenCalledTimes(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it('a failed lookup is asked once, not in a loop, and a re-render does not ask again', async () => {
    searchPeople.mockRejectedValue(new Error('503'));
    const { commits } = counted(<ComposerFiltersPanel />);
    openKind('Author');
    await screen.findByText("Couldn't load people.");
    const after = commits.n;
    await settle(600);
    expect(searchPeople).toHaveBeenCalledTimes(1);
    expect(commits.n).toBe(after);
    // An unrelated change of the store re-renders the panel but is not a reason to ask again.
    act(() => filters().setDate(NEW_CHAT_KEY, { field: 'created', after: '2026-12-01' }));
    await settle(100);
    expect(searchPeople).toHaveBeenCalledTimes(1);
  });

  it('a failed typed search on home is asked once as well', async () => {
    searchPeople.mockRejectedValue(new Error('503'));
    counted(<ComposerFiltersPanel />);
    type('pr');
    await screen.findByText("Couldn't load people.");
    await settle(700);
    // One request for each field (author, last modified by), and no repeat after the failure.
    expect(searchPeople).toHaveBeenCalledTimes(2);
  });

  it('going between kinds asks once per visit, and an unchanged query is not asked again', async () => {
    searchPeople.mockResolvedValue([ME]);
    counted(<ComposerFiltersPanel />);
    openKind('Author');
    await screen.findByText('Alex Kim (you)');
    fireEvent.click(screen.getByRole('button', { name: 'Back to filters' }));
    openKind('Last modified by');
    await screen.findByText('Alex Kim (you)');
    fireEvent.click(screen.getByRole('button', { name: 'Back to filters' }));
    openKind('Date');
    fireEvent.click(screen.getByRole('button', { name: 'Back to filters' }));
    await settle(300);
    expect(searchPeople).toHaveBeenCalledTimes(2);
    expect(searchPeople.mock.calls.map((c) => (c[0] as { role?: string }).role)).toEqual([undefined, 'editor']);
  });

  it('ticking and applying a date each render a bounded number of times and write the store once', async () => {
    vi.useFakeTimers({ toFake: ['Date'], now: new Date('2026-12-18T12:00:00Z') });
    try {
      const { commits } = counted(<ComposerFiltersPanel />);
      openKind('Date');
      let writes = 0;
      const stop = useComposerFiltersStore.subscribe(() => void (writes += 1));
      const before = commits.n;
      fireEvent.click(screen.getByRole('button', { name: '2026-12-03' }));
      // Between: the first click is only a start, so nothing is written yet.
      expect(writes).toBe(0);
      fireEvent.click(screen.getByRole('button', { name: '2026-12-07' }));
      expect(writes).toBe(1);
      expect(commits.n - before).toBeLessThanOrEqual(6);
      const after = commits.n;
      await settle(300);
      expect(commits.n).toBe(after);
      expect(writes).toBe(1);
      stop();
    } finally {
      vi.useRealTimers();
    }
  });

  it('a person ticked is one store write and one bounded render', async () => {
    searchPeople.mockResolvedValue([PRIYA]);
    const { commits } = counted(<ComposerFiltersPanel />);
    openKind('Author');
    fireEvent.click(await screen.findByText('Priya Shah'));
    let writes = 0;
    const stop = useComposerFiltersStore.subscribe(() => void (writes += 1));
    const before = commits.n;
    fireEvent.click(screen.getByText('Priya Shah'));
    expect(writes).toBe(1);
    // The write re-renders the panel (twice: the store, then the tick's own checkbox), and no more.
    expect(commits.n - before).toBeLessThanOrEqual(4);
    stop();
  });

  it('switching views makes a bounded number of commits each way', async () => {
    searchPeople.mockResolvedValue([ME]);
    const { commits } = counted(<ComposerFiltersPanel />);
    for (const kind of ['Author', 'Last modified by', 'Date']) {
      const before = commits.n;
      openKind(kind);
      await settle(30);
      expect(commits.n - before).toBeLessThanOrEqual(8);
      const mid = commits.n;
      fireEvent.click(screen.getByRole('button', { name: 'Back to filters' }));
      expect(commits.n - mid).toBeLessThanOrEqual(4);
    }
  });
});

describe('State safety', () => {
  it('store writes are idempotent: the same date or people written twice read back the same', () => {
    const date = { field: 'created', after: '2026-12-01', before: '2026-12-05' } as const;
    filters().setDate(NEW_CHAT_KEY, date);
    const once = JSON.stringify(filters().get(NEW_CHAT_KEY));
    filters().setDate(NEW_CHAT_KEY, date);
    expect(JSON.stringify(filters().get(NEW_CHAT_KEY))).toBe(once);
    filters().setPeople(NEW_CHAT_KEY, [{ id: 'u1', name: 'Priya Shah' }]);
    filters().setPeople(NEW_CHAT_KEY, [{ id: 'u1', name: 'Priya Shah' }]);
    expect(filters().get(NEW_CHAT_KEY).people).toEqual([{ id: 'u1', name: 'Priya Shah' }]);
    filters().clear(NEW_CHAT_KEY);
    filters().clear(NEW_CHAT_KEY);
    expect(filters().get(NEW_CHAT_KEY)).toEqual({ people: [], modifiers: [] });
  });

  it('ticking the same person twice leaves nothing, and Clear all twice is harmless', async () => {
    searchPeople.mockResolvedValue([PRIYA]);
    counted(<ComposerFiltersPanel />);
    openKind('Author');
    const row = await screen.findByText('Priya Shah');
    fireEvent.click(row);
    fireEvent.click(row);
    expect(filters().get(NEW_CHAT_KEY).people).toEqual([]);
    fireEvent.click(row);
    fireEvent.click(screen.getByRole('button', { name: 'Back to filters' }));
    fireEvent.click(screen.getByRole('button', { name: 'Clear all' }));
    expect(screen.queryByRole('button', { name: 'Clear all' })).toBeNull();
    expect(filters().get(NEW_CHAT_KEY).people).toEqual([]);
  });

  it('unmounting while a lookup is in flight cancels it and sets no state afterwards', async () => {
    const errors = vi.spyOn(console, 'error').mockImplementation(() => undefined);
    let resolve!: (rows: unknown[]) => void;
    let signal: AbortSignal | undefined;
    searchPeople.mockImplementation((_q: unknown, s: AbortSignal) => {
      signal = s;
      return new Promise((r) => void (resolve = r));
    });
    const view = counted(<ComposerFiltersPanel />);
    openKind('Author');
    await waitFor(() => expect(searchPeople).toHaveBeenCalledTimes(1));
    view.unmount();
    expect(signal?.aborted).toBe(true);
    const commitsAtUnmount = view.commits.n;
    resolve([PRIYA]);
    await settle(50);
    expect(view.commits.n).toBe(commitsAtUnmount);
    expect(errors).not.toHaveBeenCalled();
    errors.mockRestore();
  });

  it('a newer view cancels the older lookup, and its late reply never shows', async () => {
    const replies: Array<(rows: unknown[]) => void> = [];
    searchPeople.mockImplementation(() => new Promise((r) => void replies.push(r)));
    counted(<ComposerFiltersPanel />);
    openKind('Author');
    await waitFor(() => expect(replies).toHaveLength(1));
    fireEvent.click(screen.getByRole('button', { name: 'Back to filters' }));
    openKind('Last modified by');
    await waitFor(() => expect(replies).toHaveLength(2));
    replies[0]([PRIYA]);
    await settle(30);
    expect(screen.queryByText('Priya Shah')).toBeNull();
    replies[1]([SAM]);
    expect(await screen.findByText('Sam Lee')).toBeTruthy();
  });

  it('each conversation keeps its own filters, and a change in one never reaches another', async () => {
    filters().setPeople('slot-a', [{ id: 'u1', name: 'Priya Shah' }]);
    filters().setDate('slot-b', { field: 'modified', before: '2026-12-09' });
    useChatStore.setState({ activeSlotId: 'slot-a' });
    wrap(<ComposerFiltersPanel />);
    expect(kindRow('Author').getAttribute('aria-label')).toBe('Author: Priya Shah');
    expect(kindRow('Date').getAttribute('aria-label')).toBe('Date: Any time');
    act(() => useChatStore.setState({ activeSlotId: 'slot-b' }));
    expect(kindRow('Author').getAttribute('aria-label')).toBe('Author: Anyone');
    expect(kindRow('Date').getAttribute('aria-label')).toBe('Date: Last updated before Dec 9, 2026');
    fireEvent.click(screen.getByRole('button', { name: 'Clear Date filter' }));
    expect(filters().get('slot-b').date).toBeUndefined();
    expect(filters().get('slot-a').people).toHaveLength(1);
    act(() => useChatStore.setState({ activeSlotId: 'slot-a' }));
    expect(kindRow('Author').getAttribute('aria-label')).toBe('Author: Priya Shah');
  });

  it('a person picked in a view lands on the conversation that was active, even after a switch back and forth', async () => {
    searchPeople.mockResolvedValue([PRIYA]);
    useChatStore.setState({ activeSlotId: 'slot-a' });
    wrap(<ComposerFiltersPanel />);
    openKind('Author');
    fireEvent.click(await screen.findByText('Priya Shah'));
    act(() => useChatStore.setState({ activeSlotId: 'slot-b' }));
    act(() => useChatStore.setState({ activeSlotId: 'slot-a' }));
    expect(filters().get('slot-a').people.map((p) => p.id)).toEqual(['p-priya']);
    expect(filters().get('slot-b').people).toEqual([]);
    expect(filters().get(NEW_CHAT_KEY).people).toEqual([]);
  });

  it('rapid open and close leaves no stale view, text or Escape hook behind', async () => {
    searchPeople.mockResolvedValue([ME]);
    const Toggle = () => {
      const [open, setOpen] = React.useState(true);
      return (
        <>
          <button type="button" onClick={() => setOpen((o) => !o)}>flip</button>
          <ComposerFiltersPopover open={open} onOpenChange={setOpen}>
            <ComposerFiltersButton iconColor="var(--gray-11)" />
          </ComposerFiltersPopover>
        </>
      );
    };
    wrap(<Toggle />);
    openKind('Author');
    type('al');
    for (let i = 0; i < 6; i += 1) fireEvent.click(screen.getByRole('button', { name: 'flip' }));
    // An even number of flips: open again, from a fresh panel.
    expect(screen.getByTestId('composer-filters-panel').getAttribute('data-view')).toBe('home');
    expect((search() as HTMLInputElement).value).toBe('');
    fireEvent.click(screen.getByRole('button', { name: 'flip' }));
    expect(screen.queryByTestId('composer-filters-panel')).toBeNull();
    expect(useFiltersNav.getState().stepBack).toBeNull();
    await settle(400);
    // Every lookup that was started was cancelled or answered: none keeps running.
    const calls = searchPeople.mock.calls.length;
    await settle(400);
    expect(searchPeople.mock.calls.length).toBe(calls);
  });

  it('a chip ask made while no panel exists is taken by the next one only', () => {
    requestFiltersView('date');
    const a = wrap(<ComposerFiltersPanel />);
    expect(screen.getByTestId('composer-filters-panel').getAttribute('data-view')).toBe('date');
    a.unmount();
    wrap(<ComposerFiltersPanel />);
    expect(screen.getByTestId('composer-filters-panel').getAttribute('data-view')).toBe('home');
    expect(useFiltersNav.getState().request).toBeNull();
  });

  it('the panel reads a stale ask for a kind that is not there without breaking', () => {
    requestFiltersView('group:nothing');
    wrap(<ComposerFiltersPanel />);
    expect(screen.getByTestId('composer-filters-panel').getAttribute('data-view')).toBe('group:nothing');
    fireEvent.click(screen.getByRole('button', { name: 'Back to filters' }));
    expect(screen.getByTestId('composer-filters-panel').getAttribute('data-view')).toBe('home');
  });
});
