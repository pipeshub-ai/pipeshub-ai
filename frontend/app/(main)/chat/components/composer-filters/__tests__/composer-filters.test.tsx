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
const { ComposerFiltersPanel, ComposerFiltersPopover } = await import('../composer-filters-popover');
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

describe('Composer filters popover', () => {
  it('popover titled Answer only from, with one search field focused', () => {
    wrap(
      <ComposerFiltersPopover open onOpenChange={() => undefined}>
        <ComposerFiltersButton iconColor="var(--gray-11)" />
      </ComposerFiltersPopover>,
    );
    expect(screen.getByText('Answer only from')).toBeTruthy();
    expect(screen.getByText('Applies to your next question and stays until you remove it.')).toBeTruthy();
    expect(search().getAttribute('placeholder')).toBe('Search people');
    expect(document.activeElement).toBe(search());
    // One group in this build, and no per-field controls.
    expect(screen.getAllByText('People').length).toBeGreaterThan(0);
    for (const control of ['Type', 'Date created', 'Last updated', 'Author']) {
      expect(screen.queryAllByText(control)).toHaveLength(0);
    }
  });

  it('the extension point adds no group here', () => {
    searchPeople.mockResolvedValue([ME]);
    wrap(<ComposerFiltersPanel />);
    expect(screen.getAllByRole('group')).toHaveLength(1);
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

describe('People search', () => {
  it('lists you first, then the others, for an empty field', async () => {
    searchPeople.mockResolvedValue([PRIYA, ME, SAM]);
    wrap(<ComposerFiltersPanel agentKey="agent-1" />);
    await screen.findByText('Alex Kim (you)');
    expect(searchPeople.mock.calls[0][0]).toEqual({ q: '', agentKey: 'agent-1' });
    const names = screen.getAllByRole('option').map((o) => o.textContent);
    expect(names).toEqual(['AKAlex Kim (you)', 'PSPriya Shah', 'SLSam Lee']);
  });

  it('lists members with nothing you can read under Other members, after the authors, and keys through both', async () => {
    const BO = { id: 'u-bo', name: 'Bo Chen', isCurrentUser: false, linked: false };
    searchPeople.mockResolvedValue([ME, BO, PRIYA]);
    wrap(<ComposerFiltersPanel />);
    await screen.findByText('Bo Chen');
    const people = screen.getByRole('group', { name: 'People' });
    const members = screen.getByRole('group', { name: 'Other members' });
    expect(Array.from(people.querySelectorAll('[role="option"]')).map((o) => o.textContent)).toEqual([
      'AKAlex Kim (you)', 'PSPriya Shah']);
    expect(Array.from(members.querySelectorAll('[role="option"]')).map((o) => o.textContent)).toEqual(['BCBo Chen']);
    expect(members.textContent).toContain('Nothing recent by them is in what you can access here.');
    // Keys follow what is drawn: you, Priya, then Bo.
    fireEvent.keyDown(search(), { key: 'ArrowDown' });
    fireEvent.keyDown(search(), { key: 'ArrowDown' });
    fireEvent.keyDown(search(), { key: 'Enter' });
    expect(filters().get(NEW_CHAT_KEY).people.map((p) => p.id)).toEqual(['u-bo']);
  });

  it('a name only members match shows them alone, with no No authors match above them', async () => {
    searchPeople.mockResolvedValue([{ id: 'u-bo', name: 'Bo Chen', isCurrentUser: false, linked: false }]);
    wrap(<ComposerFiltersPanel />);
    fireEvent.change(search(), { target: { value: 'bo' } });
    const members = await screen.findByRole('group', { name: 'Other members' });
    expect(within(members).getByText('Bo Chen')).toBeTruthy();
    expect(members.getAttribute('aria-describedby')).toBeTruthy();
    expect(document.getElementById(members.getAttribute('aria-describedby')!)?.textContent).toBe(
      'Nothing recent by them is in what you can access here.');
    expect(screen.queryByText('No authors match')).toBeNull();
    expect(screen.queryByRole('group', { name: 'People' })).toBeNull();
  });

  it('a name nobody matches still says No authors match', async () => {
    searchPeople.mockResolvedValue([]);
    wrap(<ComposerFiltersPanel />);
    fireEvent.change(search(), { target: { value: 'zz' } });
    expect(await screen.findByText('No authors match')).toBeTruthy();
  });

  it('shows no Other members group when every person is linked', async () => {
    searchPeople.mockResolvedValue([ME, PRIYA]);
    wrap(<ComposerFiltersPanel />);
    await screen.findByText('Priya Shah');
    expect(screen.queryByRole('group', { name: 'Other members' })).toBeNull();
  });

  it('a list with only you still renders', async () => {
    searchPeople.mockResolvedValue([ME]);
    wrap(<ComposerFiltersPanel />);
    expect(await screen.findByText('Alex Kim (you)')).toBeTruthy();
  });

  it('asks nothing for one letter, then looks up two, and ticks a person', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      wrap(<ComposerFiltersPanel agentKey={null} />);
      await waitFor(() => expect(searchPeople).toHaveBeenCalledTimes(1));
      searchPeople.mockResolvedValue([{ id: 'p-arjun', name: 'Arjun Rao', isCurrentUser: false }]);
      fireEvent.change(search(), { target: { value: 'a' } });
      await act(async () => {
        vi.advanceTimersByTime(400);
      });
      expect(searchPeople).toHaveBeenCalledTimes(1);
      expect(screen.getByText('Type at least 2 letters to find people.')).toBeTruthy();
      fireEvent.change(search(), { target: { value: 'ar' } });
      await act(async () => {
        vi.advanceTimersByTime(400);
      });
      await waitFor(() => expect(searchPeople).toHaveBeenCalledTimes(2));
      expect(searchPeople.mock.calls[1][0]).toEqual({ q: 'ar', agentKey: null });
      fireEvent.click(await screen.findByText('Arjun Rao'));
      expect(filters().get(NEW_CHAT_KEY).people).toEqual([{ id: 'p-arjun', name: 'Arjun Rao' }]);
      // The popover stays open for more: the row is ticked and a chip sits under the field.
      expect(screen.getByRole('option', { name: /Arjun Rao/ }).getAttribute('aria-selected')).toBe('true');
      expect(screen.getByRole('button', { name: 'Remove Arjun Rao' })).toBeTruthy();
    } finally {
      vi.useRealTimers();
    }
  });

  it('says so when nobody matches, and when the lookup fails, keeping the chosen filters (TS-FAIL-04)', async () => {
    filters().setModifiers(NEW_CHAT_KEY, [{ id: 'p-arjun', name: 'Arjun Rao' }]);
    searchPeople.mockResolvedValueOnce([]);
    const { unmount } = wrap(<ComposerFiltersPanel />);
    expect(await screen.findByText('No authors match')).toBeTruthy();
    unmount();
    searchPeople.mockRejectedValue(new Error('503'));
    wrap(<ComposerFiltersPanel />);
    expect(await screen.findByText("Couldn't load people. Try again.")).toBeTruthy();
    expect(filters().get(NEW_CHAT_KEY).modifiers).toEqual([{ id: 'p-arjun', name: 'Arjun Rao' }]);
  });

  it('Up and Down move through the rows, Enter and Space tick, Backspace removes the last chip', async () => {
    searchPeople.mockResolvedValue([ME, PRIYA, SAM]);
    wrap(<ComposerFiltersPanel />);
    await screen.findByText('Sam Lee');
    // The first row is active; Enter ticks it.
    fireEvent.keyDown(search(), { key: 'Enter' });
    expect(filters().get(NEW_CHAT_KEY).people.map((p) => p.id)).toEqual(['u-me']);
    fireEvent.keyDown(search(), { key: 'ArrowDown' });
    fireEvent.keyDown(search(), { key: ' ' });
    expect(filters().get(NEW_CHAT_KEY).people.map((p) => p.id)).toEqual(['u-me', 'p-priya']);
    fireEvent.keyDown(search(), { key: 'ArrowUp' });
    fireEvent.keyDown(search(), { key: 'ArrowUp' });
    fireEvent.keyDown(search(), { key: 'Enter' });
    // Up from the first row wraps to the last: Sam is ticked.
    expect(filters().get(NEW_CHAT_KEY).people.map((p) => p.id)).toEqual(['u-me', 'p-priya', 'p-sam']);
    fireEvent.keyDown(search(), { key: 'Backspace' });
    expect(filters().get(NEW_CHAT_KEY).people.map((p) => p.id)).toEqual(['u-me', 'p-priya']);
  });

  it('Backspace with letters typed edits the text and removes no chip', async () => {
    filters().setPeople(NEW_CHAT_KEY, [{ id: 'u1', name: 'Priya Shah' }]);
    wrap(<ComposerFiltersPanel />);
    fireEvent.change(search(), { target: { value: 'a' } });
    fireEvent.keyDown(search(), { key: 'Backspace' });
    expect(filters().get(NEW_CHAT_KEY).people).toHaveLength(1);
  });

  it('Space is a space once you have typed', async () => {
    searchPeople.mockResolvedValue([PRIYA]);
    wrap(<ComposerFiltersPanel />);
    await screen.findByText('Priya Shah');
    fireEvent.change(search(), { target: { value: 'priya' } });
    fireEvent.keyDown(search(), { key: ' ' });
    expect(filters().get(NEW_CHAT_KEY).people).toEqual([]);
  });

  it('footer counts what is chosen, and Clear all is undone from the toast', async () => {
    searchPeople.mockResolvedValue([ME]);
    filters().setPeople(NEW_CHAT_KEY, [
      { id: 'u1', name: 'Priya Shah' },
      { id: 'u2', name: 'Sam Lee' },
    ]);
    wrap(<ComposerFiltersPanel />);
    expect(screen.getByText('2 selected')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Clear all' }));
    expect(filters().get(NEW_CHAT_KEY).people).toEqual([]);
    expect(toastSuccess).toHaveBeenCalledTimes(1);
    const [title, options] = toastSuccess.mock.calls[0] as [string, { description: string; action: { label: string; onClick: () => void } }];
    expect(title).toBe('Filters cleared');
    expect(options.description).toBe('Your next question is no longer limited by author.');
    expect(options.action.label).toBe('Undo');
    act(() => options.action.onClick());
    expect(filters().get(NEW_CHAT_KEY).people.map((p) => p.id)).toEqual(['u1', 'u2']);
  });

  it('a new pick after Clear all dismisses the Undo toast, so Undo is always exactly the filters from before', async () => {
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
    fireEvent.click(await screen.findByText('Alex Kim (you)'));
    await waitFor(() => expect(toastDismiss).toHaveBeenCalledWith('toast-1'));
  });

  it('Undo itself does not dismiss anything', async () => {
    searchPeople.mockResolvedValue([ME]);
    filters().setPeople(NEW_CHAT_KEY, [{ id: 'u1', name: 'Priya Shah' }]);
    wrap(
      <>
        <ComposerFiltersButton iconColor="var(--gray-11)" />
        <ComposerFiltersPanel />
      </>,
    );
    fireEvent.click(screen.getByRole('button', { name: 'Clear all' }));
    const [, options] = toastSuccess.mock.calls[0] as unknown as [string, { action: { onClick: () => void } }];
    act(() => options.action.onClick());
    expect(filters().get(NEW_CHAT_KEY).people.map((p) => p.id)).toEqual(['u1']);
    expect(toastDismiss).not.toHaveBeenCalled();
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
    await screen.findByText('Priya Shah');
    for (const key of ['ArrowDown', 'ArrowUp', 'Enter', 'Backspace', ' ', 'Enter']) {
      const proceed = fireEvent.keyDown(search(), { key });
      // preventDefault was called, so the browser would not submit the form or scroll.
      expect(proceed).toBe(false);
    }
    // Typing a letter is not the field's to stop: the page still sees it (and nothing handled it).
    fireEvent.keyDown(search(), { key: 'a' });
    expect(seen.mock.calls.map((c) => c[0])).toEqual(['a']);
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it('C3: typing starts the highlight again at the first row', async () => {
    searchPeople.mockResolvedValue([ME, PRIYA, SAM]);
    wrap(<ComposerFiltersPanel />);
    await screen.findByText('Sam Lee');
    fireEvent.keyDown(search(), { key: 'ArrowDown' });
    fireEvent.keyDown(search(), { key: 'ArrowDown' });
    expect(search().getAttribute('aria-activedescendant')).toBe('composer-filter-opt-people-p-sam');
    fireEvent.change(search(), { target: { value: 'pr' } });
    // The rows of the old query go at once; the new reply brings the first row back as the active one.
    await waitFor(() => expect(search().getAttribute('aria-activedescendant')).toBe('composer-filter-opt-people-u-me'));
  });

  it('C5: the listbox holds only groups and options, never a status or a spinner', async () => {
    searchPeople.mockRejectedValue(new Error('503'));
    wrap(<ComposerFiltersPanel />);
    await screen.findByText("Couldn't load people. Try again.");
    const list = screen.getByRole('listbox');
    expect(list.querySelectorAll('[role="status"]')).toHaveLength(0);
    expect(list.querySelector('[aria-live]')?.textContent).toBe("Couldn't load people. Try again.");
  });

  it('C4: in the popover the list is the one scroller; the box around it does not scroll', async () => {
    searchPeople.mockResolvedValue([ME]);
    wrap(
      <ComposerFiltersPopover open onOpenChange={() => undefined}>
        <ComposerFiltersButton iconColor="var(--gray-11)" />
      </ComposerFiltersPopover>,
    );
    await screen.findByText('Alex Kim (you)');
    const content = screen.getByTestId('composer-filters-panel').closest('.rt-PopoverContent') as HTMLElement;
    expect(content.style.overflow).toBe('hidden');
    expect(screen.getByRole('listbox').style.overflowY).toBe('auto');
    // About five rows high, as the composer's other menus: a large org scrolls inside it, not down the screen.
    expect(screen.getByRole('listbox').style.maxHeight).toBe('calc(var(--space-9) * 5 + var(--space-7))');
  });

  it('a full page of people says more may exist; a shorter one does not', async () => {
    const page = (n: number, linkedFrom = n) => Array.from({ length: n }, (_, i) => ({
      id: `p-${i}`, name: `Person ${String(i).padStart(2, '0')}`, isCurrentUser: false, linked: i < linkedFrom,
    }));
    searchPeople.mockResolvedValue(page(19));
    const first = wrap(<ComposerFiltersPanel />);
    await screen.findByText('Person 18');
    expect(screen.queryByTestId('composer-filter-people-more')).toBeNull();
    first.unmount();

    // 15 authors and 5 members: the note closes the last group, Other members.
    searchPeople.mockResolvedValue(page(20, 15));
    wrap(<ComposerFiltersPanel />);
    await screen.findByText('Person 19');
    const note = screen.getByTestId('composer-filter-people-more');
    expect(note.textContent).toBe('Showing the first 20 people. Type a name to find others.');
    expect(screen.getByRole('group', { name: 'Other members' }).contains(note)).toBe(true);
  });

  it('C11: the phone sheet shows its own title, so the panel leaves its own out', () => {
    wrap(<ComposerFiltersPanel hideTitle />);
    expect(screen.queryByText('Answer only from')).toBeNull();
    expect(screen.queryByText('Applies to your next question and stays until you remove it.')).toBeNull();
  });

  it('no footer while nothing is chosen', async () => {
    searchPeople.mockResolvedValue([ME]);
    wrap(<ComposerFiltersPanel />);
    await screen.findByText('Alex Kim (you)');
    expect(screen.queryByTestId('composer-filters-footer')).toBeNull();
  });
});

describe('Chips above the message box', () => {
  it('shows nothing when no filter is set', () => {
    const { container } = wrap(<ComposerFiltersRow onOpenFilters={() => undefined} />);
    expect(container.querySelector('[data-testid="composer-filters-row"]')).toBeNull();
  });

  it('chips removable with aria-label Clear Author filter', async () => {
    filters().setPeople(NEW_CHAT_KEY, [{ id: 'u1', name: 'Priya Shah' }]);
    filters().setModifiers(NEW_CHAT_KEY, [{ id: 'p-arjun', name: 'Arjun Rao' }]);
    const onEmptied = vi.fn();
    wrap(<ComposerFiltersRow onOpenFilters={() => undefined} onEmptied={onEmptied} />);
    expect(screen.getByText('Answer only from')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Author is Priya Shah' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Last modified by is Arjun Rao' })).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: 'Clear Author filter' }));
    expect(filters().get(NEW_CHAT_KEY).people).toEqual([]);
    // Focus moves to the next chip's clear button, then to the message box once none is left.
    await waitFor(() =>
      expect(document.activeElement?.getAttribute('aria-label')).toBe('Clear Last modified by filter'),
    );
    fireEvent.click(screen.getByRole('button', { name: 'Clear Last modified by filter' }));
    await waitFor(() => expect(onEmptied).toHaveBeenCalledTimes(1));
  });

  it('a chip opens the filters', () => {
    filters().setPeople(NEW_CHAT_KEY, [{ id: 'u1', name: 'Priya Shah' }, { id: 'p-arjun', name: 'Arjun Rao' }]);
    const onOpen = vi.fn();
    wrap(<ComposerFiltersRow onOpenFilters={onOpen} />);
    fireEvent.click(screen.getByRole('button', { name: 'Author is any of 2 people: Priya Shah, Arjun Rao' }));
    expect(onOpen).toHaveBeenCalledTimes(1);
  });

  it("reads the active conversation's filters only", () => {
    filters().setPeople('slot-a', [{ id: 'u1', name: 'Priya Shah' }]);
    useChatStore.setState({ activeSlotId: 'slot-b' });
    const { container } = wrap(<ComposerFiltersRow onOpenFilters={() => undefined} />);
    expect(container.querySelector('[data-testid="composer-filters-row"]')).toBeNull();
  });
});

describe('fix round 1 (review S8)', () => {
  it('4: the picker stops at 20 people and says why', async () => {
    const twenty = Array.from({ length: 20 }, (_, i) => ({ id: `p-${i}`, name: `Person ${i}` }));
    filters().setPeople(NEW_CHAT_KEY, twenty);
    searchPeople.mockResolvedValue([{ id: 'p-extra', name: 'Extra Person', isCurrentUser: false }]);
    wrap(<ComposerFiltersPanel />);
    expect(screen.getByText('You can choose up to 20 authors.')).toBeTruthy();
    fireEvent.click(await screen.findByText('Extra Person'));
    expect(filters().get(NEW_CHAT_KEY).people).toHaveLength(20);
    expect(filters().get(NEW_CHAT_KEY).people.some((p) => p.id === 'p-extra')).toBe(false);
  });

  it('6: a person without a stored name reads "Unnamed person", never the id', () => {
    filters().setPeople(NEW_CHAT_KEY, [{ id: 'u-raw-id', name: '' }]);
    wrap(<ComposerFiltersRow onOpenFilters={() => undefined} />);
    expect(screen.getByRole('button', { name: 'Author is Unnamed person' })).toBeTruthy();
    expect(screen.queryByText('u-raw-id')).toBeNull();
  });

  it('6: a kept clause with other roles shows as a chip that can be cleared', () => {
    useComposerFiltersStore.getState().replay('slot-o', {
      apps: [],
      kb: [],
      people: [{ roles: ['author', 'editor'], ids: ['p-1'], labels: ['Arjun Rao'] }],
    } as never);
    useChatStore.setState({ activeSlotId: 'slot-o' });
    wrap(<ComposerFiltersRow onOpenFilters={() => undefined} />);
    fireEvent.click(screen.getByRole('button', { name: 'Clear People filter' }));
    expect(filters().get('slot-o').others ?? []).toEqual([]);
  });

  it('7: one person picked reads as one chip under the field, not "is any of"', () => {
    filters().setPeople(NEW_CHAT_KEY, [{ id: 'u1', name: 'Priya Shah' }]);
    wrap(<ComposerFiltersPanel />);
    expect(screen.queryByText('is any of')).toBeNull();
    expect(screen.getByRole('button', { name: 'Remove Priya Shah' })).toBeTruthy();
  });
});

describe('review round: lookups, keys and Undo', () => {
  it('rows of an older query are not selectable while a newer query is pending; finished results stay selectable', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      searchPeople.mockResolvedValue([PRIYA]);
      wrap(<ComposerFiltersPanel />);
      fireEvent.change(search(), { target: { value: 'pr' } });
      await act(async () => {
        vi.advanceTimersByTime(400);
      });
      await screen.findByText('Priya Shah');
      // Finished results stay selectable.
      fireEvent.keyDown(search(), { key: 'Enter' });
      expect(filters().get(NEW_CHAT_KEY).people.map((p) => p.id)).toEqual(['p-priya']);
      fireEvent.keyDown(search(), { key: 'Enter' });
      expect(filters().get(NEW_CHAT_KEY).people).toEqual([]);

      // A newer query whose reply has not come: the old row is gone, so neither Enter nor a click can pick it.
      searchPeople.mockReturnValue(new Promise(() => undefined));
      fireEvent.change(search(), { target: { value: 'sa' } });
      expect(screen.queryByText('Priya Shah')).toBeNull();
      fireEvent.keyDown(search(), { key: 'Enter' });
      await act(async () => {
        vi.advanceTimersByTime(400);
      });
      fireEvent.keyDown(search(), { key: 'Enter' });
      expect(screen.queryByText('Priya Shah')).toBeNull();
      expect(filters().get(NEW_CHAT_KEY).people).toEqual([]);
    } finally {
      vi.useRealTimers();
    }
  });

  it('Up and Down scroll the active row into view', async () => {
    searchPeople.mockResolvedValue([ME, PRIYA, SAM]);
    wrap(<ComposerFiltersPanel />);
    await screen.findByText('Sam Lee');
    const spy = vi.spyOn(Element.prototype, 'scrollIntoView').mockImplementation(() => undefined);
    try {
      fireEvent.keyDown(search(), { key: 'ArrowDown' });
      await waitFor(() => expect(spy).toHaveBeenCalled());
      const row = screen.getByRole('option', { name: /Priya Shah/ });
      expect(spy.mock.instances.at(-1)).toBe(row);
      expect(spy).toHaveBeenLastCalledWith({ block: 'nearest' });
    } finally {
      spy.mockRestore();
    }
  });

  it('Enter that confirms an IME composition ticks nothing', async () => {
    searchPeople.mockResolvedValue([ME, PRIYA]);
    wrap(<ComposerFiltersPanel />);
    await screen.findByText('Priya Shah');
    fireEvent.keyDown(search(), { key: 'Enter', isComposing: true });
    expect(filters().get(NEW_CHAT_KEY).people).toEqual([]);
    // Some browsers report the confirming Enter after composition ended, with keyCode 229.
    fireEvent.keyDown(search(), { key: 'Enter', keyCode: 229 });
    expect(filters().get(NEW_CHAT_KEY).people).toEqual([]);
    fireEvent.keyDown(search(), { key: 'Enter' });
    expect(filters().get(NEW_CHAT_KEY).people.map((p) => p.id)).toEqual(['u-me']);
  });

  function Host() {
    const { key } = useComposerFilters();
    useNewChatStartsEmpty(key);
    return <ComposerFiltersPanel />;
  }

  it('Undo is withdrawn when the first question adopts the new chat, and kept while the conversation stays', async () => {
    searchPeople.mockResolvedValue([PRIYA]);
    wrap(<Host />);
    fireEvent.click(await screen.findByText('Priya Shah'));
    fireEvent.click(screen.getByRole('button', { name: 'Clear all' }));
    expect(toastSuccess).toHaveBeenCalledTimes(1);
    // Before the first send the new chat keeps its key: Undo stays.
    expect(toastDismiss).not.toHaveBeenCalled();
    // The first question makes a slot and adopts the new chat: Undo would write to a key nobody reads.
    act(() => useChatStore.setState({ activeSlotId: 'slot-1' }));
    await waitFor(() => expect(toastDismiss).toHaveBeenCalledWith('toast-1'));
  });

  it('Undo is withdrawn when New chat leaves the conversation it would restore', async () => {
    useChatStore.setState({ activeSlotId: 'slot-1' });
    filters().setPeople('slot-1', [{ id: 'p-priya', name: 'Priya Shah' }]);
    searchPeople.mockResolvedValue([PRIYA]);
    wrap(<Host />);
    await screen.findByText('Priya Shah');
    fireEvent.click(screen.getByRole('button', { name: 'Clear all' }));
    await act(async () => undefined);
    expect(toastDismiss).not.toHaveBeenCalled();
    // New chat: Undo would refill the old conversation, not the empty composer the user now sees.
    act(() => useChatStore.setState({ activeSlotId: null }));
    await waitFor(() => expect(toastDismiss).toHaveBeenCalledWith('toast-1'));
  });

  it('Undo in an existing conversation is not withdrawn by anything but a pick', async () => {
    useChatStore.setState({ activeSlotId: 'slot-1' });
    filters().setPeople('slot-1', [{ id: 'p-priya', name: 'Priya Shah' }]);
    searchPeople.mockResolvedValue([PRIYA]);
    wrap(<Host />);
    await screen.findByText('Priya Shah');
    fireEvent.click(screen.getByRole('button', { name: 'Clear all' }));
    await act(async () => undefined);
    expect(toastDismiss).not.toHaveBeenCalled();
  });
});
