import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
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

vi.mock('@/chat/api', () => ({ ChatApi: { searchPeople: vi.fn(async () => []) } }));

vi.mock('@/chat/components/chat-panel/expansion-panels/connectors-collections/collections-tab', () => ({ CollectionsTab: () => null }));
vi.mock('@/chat/components/chat-panel/expansion-panels/agent-scoped-resources-panel', () => ({ AgentScopedResourcesPanel: () => null }));
vi.mock('@/chat/components/chat-panel/expansion-panels/universal-agent-resources-panel', () => ({ UniversalAgentResourcesPanel: () => null }));
vi.mock('@/chat/components/chat-panel/expansion-panels/model-selector/model-selector-panel', () => ({ ModelSelectorPanel: () => null }));

const { useComposerFiltersStore, NEW_CHAT_KEY } = await import('@/chat/stores/composer-filters-store');
const { MobileQueryOptionsSheet } = await import('@/chat/components/chat-panel/expansion-panels/mobile-query-options-sheet');
const { AppliedFilters } = await import('../../applied-filters');

class NoopObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}
globalThis.ResizeObserver ??= NoopObserver as unknown as typeof ResizeObserver;

beforeEach(() => useComposerFiltersStore.setState({ bySlot: {} }));
afterEach(() => cleanup());

describe('phone options sheet (TS-UIC-04, gap G-10)', () => {
  it('mobile sheet lists Filters', () => {
    useComposerFiltersStore.getState().setPeople(NEW_CHAT_KEY, [{ id: 'u1', name: 'Priya Shah' }]);
    render(<Theme><MobileQueryOptionsSheet open onOpenChange={() => undefined} showFilters /></Theme>);
    const row = screen.getByTestId('mobile-composer-filters');
    expect(row.textContent).toContain('Filters');
    expect(row.textContent).toContain('1 set');
    fireEvent.click(row);
    expect(screen.getByText('Answer only from')).toBeTruthy();
  });

  it('opens on the filters when a chip asks for them, and works from the keyboard', () => {
    render(<Theme><MobileQueryOptionsSheet open onOpenChange={() => undefined} showFilters initialPanel="filters" /></Theme>);
    expect(screen.getByTestId('composer-filters-panel')).toBeTruthy();
  });

  it('the Filters row is a keyboard control', () => {
    render(<Theme><MobileQueryOptionsSheet open onOpenChange={() => undefined} showFilters /></Theme>);
    const row = screen.getByTestId('mobile-composer-filters');
    expect(row.getAttribute('role')).toBe('button');
    fireEvent.keyDown(row, { key: 'Enter' });
    expect(screen.getByTestId('composer-filters-panel')).toBeTruthy();
  });

  it('drilled into a kind the sheet shows one back control, the panel\'s, and the sheet\'s returns on the home', () => {
    render(<Theme><MobileQueryOptionsSheet open onOpenChange={() => undefined} showFilters initialPanel="filters" /></Theme>);
    // On the filters home the sheet's own back (to the options) is there and the panel has none.
    expect(screen.getByRole('button', { name: 'Back' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Back to filters' })).toBeNull();
    fireEvent.click(screen.getByRole('option', { name: /^Date/ }));
    expect(screen.getByRole('button', { name: 'Back to filters' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Back' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Back to filters' }));
    expect(screen.getByRole('button', { name: 'Back' })).toBeTruthy();
  });

  it('the panel is never taller than the sheet has room for, and is the popover height at most', () => {
    render(<Theme><MobileQueryOptionsSheet open onOpenChange={() => undefined} showFilters initialPanel="filters" /></Theme>);
    const box = screen.getByTestId('mobile-composer-filters-box');
    expect(box.style.height).toContain('min(calc(var(--space-9) * 8)');
    expect(box.style.height).toContain('85dvh');
    expect(screen.getByTestId('composer-filters-panel').closest('.mobile-sheet')?.getAttribute('style')).toContain('max-height: 85dvh');
  });

  it('leaves Filters out in web search', () => {
    render(<Theme><MobileQueryOptionsSheet open onOpenChange={() => undefined} showFilters={false} /></Theme>);
    expect(screen.queryByTestId('mobile-composer-filters')).toBeNull();
  });
});

describe('a sent question shows its filters read-only (TS-UIC-05)', () => {
  it('shows the people chips', () => {
    render(
      <Theme>
        <AppliedFilters
          appliedFilters={{
            apps: [],
            kb: [],
            people: [{ roles: ['author'], ids: ['u1'], labels: ['Priya Shah'] }],
          }}
        />
      </Theme>,
    );
    const chips = screen.getAllByTestId('sent-composer-filter').map((c) => c.getAttribute('title'));
    expect(chips).toEqual(['Author is Priya Shah']);
    expect(screen.queryByRole('button', { name: /Clear/ })).toBeNull();
  });

  it("another person's turn in a shared chat (people removed by the server) shows no people chip", () => {
    render(<Theme><AppliedFilters appliedFilters={{ apps: [], kb: [] }} /></Theme>);
    expect(screen.queryAllByTestId('sent-composer-filter')).toHaveLength(0);
  });
});
