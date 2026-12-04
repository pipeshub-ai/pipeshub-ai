import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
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

const searchPeople = vi.fn();
vi.mock('@/chat/api', () => ({ ChatApi: { searchPeople: (...args: unknown[]) => searchPeople(...args) } }));

const { useChatStore } = await import('@/chat/store');
const { NEW_CHAT_KEY, useComposerFiltersStore } = await import('@/chat/stores/composer-filters-store');
const { ComposerFiltersPanel, ComposerFiltersPopover } = await import('../composer-filters-popover');
const { ComposerFiltersRow } = await import('../composer-filters-row');
const { ComposerFiltersButton } = await import('../composer-filters-button');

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
});
afterEach(() => cleanup());

describe('Composer filters popover', () => {
  it('popover titled Answer only from with helper text', () => {
    wrap(
      <ComposerFiltersPopover open onOpenChange={() => undefined}>
        <ComposerFiltersButton iconColor="var(--gray-11)" />
      </ComposerFiltersPopover>,
    );
    expect(screen.getByText('Answer only from')).toBeTruthy();
    expect(screen.getByText('Applies to your next question and stays until you remove it.')).toBeTruthy();
    expect(screen.getAllByText('Author').length).toBeGreaterThan(0);
    // Author only in this release: no Type or date control.
    for (const control of ['Type', 'Date created', 'Last updated']) {
      expect(screen.queryAllByText(control)).toHaveLength(0);
    }
  });

  it('the Filters button names how many filters are set', () => {
    filters().setModifiers(NEW_CHAT_KEY, [{ id: 'p-arjun', name: 'Arjun Rao' }]);
    filters().setPeople(NEW_CHAT_KEY, [{ id: 'u1', name: 'Priya Shah' }]);
    wrap(<ComposerFiltersButton iconColor="var(--gray-11)" />);
    expect(screen.getByRole('button', { name: 'Filters, 2 set' })).toBeTruthy();
  });
});

describe('Author picker', () => {
  it('picker queries searchPeople with agentKey in agent chat', async () => {
    searchPeople.mockResolvedValue([{ id: 'u-me', name: 'Priya Shah', isCurrentUser: true }]);
    wrap(<ComposerFiltersPanel agentKey="agent-1" />);
    fireEvent.click(screen.getByRole('button', { name: /Author/ }));
    await waitFor(() => expect(searchPeople).toHaveBeenCalled());
    expect(searchPeople.mock.calls[0][0]).toEqual({ q: '', agentKey: 'agent-1' });
    expect(await screen.findByText('Priya Shah (you)')).toBeTruthy();
  });

  it('asks nothing for one letter, then looks up two, and picks a person', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      wrap(<ComposerFiltersPanel agentKey={null} />);
      fireEvent.click(screen.getByRole('button', { name: /Author/ }));
      await waitFor(() => expect(searchPeople).toHaveBeenCalledTimes(1));
      searchPeople.mockResolvedValue([{ id: 'p-arjun', name: 'Arjun Rao', isCurrentUser: false }]);
      const box = screen.getByRole('textbox');
      fireEvent.change(box, { target: { value: 'a' } });
      await act(async () => {
        vi.advanceTimersByTime(400);
      });
      expect(searchPeople).toHaveBeenCalledTimes(1);
      expect(screen.getByText('Type at least 2 letters to find people.')).toBeTruthy();
      fireEvent.change(box, { target: { value: 'ar' } });
      await act(async () => {
        vi.advanceTimersByTime(400);
      });
      await waitFor(() => expect(searchPeople).toHaveBeenCalledTimes(2));
      expect(searchPeople.mock.calls[1][0]).toEqual({ q: 'ar', agentKey: null });
      fireEvent.click(await screen.findByText('Arjun Rao'));
      expect(filters().get(NEW_CHAT_KEY).people).toEqual([{ id: 'p-arjun', name: 'Arjun Rao' }]);
    } finally {
      vi.useRealTimers();
    }
  });

  it('a failed lookup says so and keeps the chosen filters (TS-FAIL-04)', async () => {
    filters().setModifiers(NEW_CHAT_KEY, [{ id: 'p-arjun', name: 'Arjun Rao' }]);
    searchPeople.mockRejectedValue(new Error('503'));
    wrap(<ComposerFiltersPanel />);
    fireEvent.click(screen.getByRole('button', { name: /Author/ }));
    expect(await screen.findByText("Couldn't load people. Try again.")).toBeTruthy();
    expect(filters().get(NEW_CHAT_KEY).modifiers).toEqual([{ id: 'p-arjun', name: 'Arjun Rao' }]);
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
  it('4: the Author picker stops at 20 people and says why', async () => {
    const twenty = Array.from({ length: 20 }, (_, i) => ({ id: `p-${i}`, name: `Person ${i}` }));
    filters().setPeople(NEW_CHAT_KEY, twenty);
    searchPeople.mockResolvedValue([{ id: 'p-extra', name: 'Extra Person', isCurrentUser: false }]);
    wrap(<ComposerFiltersPanel />);
    expect(screen.getByText('You can choose up to 20 authors.')).toBeTruthy();
    // With people chosen, the trigger is the "is any of" segment (the ✕ beside it clears).
    fireEvent.click(screen.getByText('is any of'));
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

  it('7: one person picked reads "Author is", not "is any of 1 Authors"', () => {
    filters().setPeople(NEW_CHAT_KEY, [{ id: 'u1', name: 'Priya Shah' }]);
    wrap(<ComposerFiltersPanel />);
    expect(screen.queryByText('is any of')).toBeNull();
    expect(screen.queryByText('Authors')).toBeNull();
  });
});
