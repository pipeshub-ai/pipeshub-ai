import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, screen } from '@testing-library/react';
import { useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import { useUserStore } from '@/lib/store/user-store';
import { go } from './navigation';
import { renderPage, switchOn } from './setup-page';

vi.mock('next/navigation', async () => (await import('./navigation')).navigation);
vi.mock('@/app/components/pins/api', async () => (await import('./pins')).pinsModule);

const api = vi.hoisted(() => ({ capabilities: vi.fn(), list: vi.fn(), open: vi.fn(), results: vi.fn(), remove: vi.fn() }));
vi.mock('../api', () => ({ DashboardsApi: api }));

const settle = () => act(async () => { await new Promise((r) => setTimeout(r, 0)); });

// Neo4j, ArangoDB and PostgreSQL all count records. This is what the page says for a store that does not, so its words name none.
describe('a workspace whose graph store cannot count records', () => {
  beforeEach(() => api.capabilities.mockResolvedValue({ available: false, reasons: ['store_cannot_answer'] }));
  afterEach(() => {
    cleanup();
    Object.values(api).forEach((mock) => mock.mockReset());
    useFeatureFlagsStore.setState(useFeatureFlagsStore.getInitialState(), true);
    useUserStore.setState(useUserStore.getInitialState(), true);
  });

  it.each([[false, ''], [false, 'dashboardId=d-1'], [true, ''], [true, 'dashboardId=d-1']])('one page says so and nothing is asked again (administrator: %s, "%s")', async (isAdmin, query) => {
    act(switchOn);
    act(() => useUserStore.setState({ profile: { isAdmin } } as never));
    go(query);
    renderPage();
    await settle();
    expect(screen.getByText('Dashboards are not available in this workspace yet.')).toBeTruthy();
    // The reason is for who can do something about it, and it is the store and nothing else.
    expect(screen.queryAllByRole('listitem')).toHaveLength(isAdmin ? 1 : 0);
    expect(document.body.textContent).not.toMatch(/turned off|Neo4j|ArangoDB|Postgres/i);
    expect(document.body.textContent).not.toMatch(/\d/);
    expect(api.list).not.toHaveBeenCalled();
    expect(api.open).not.toHaveBeenCalled();
    expect(api.results).not.toHaveBeenCalled();
  });
});
