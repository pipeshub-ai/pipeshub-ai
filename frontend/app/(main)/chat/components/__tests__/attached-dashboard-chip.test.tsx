import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';
import { attachedDashboardOf } from '../../attached-dashboard';
import { useChatStore } from '../../store';
import type { ChatSlot } from '../../types';
import { AttachedDashboardChip } from '../attached-dashboard-chip';

const router = vi.hoisted(() => ({ replace: vi.fn() }));
vi.mock('next/navigation', () => ({ useRouter: () => router }));
const api = vi.hoisted(() => ({ open: vi.fn() }));
vi.mock('@/app/(main)/dashboards/api', () => ({ DashboardsApi: api }));

const initial = useChatStore.getState();
const TITLE = 'Late <b>tickets</b>';
const dashboard = (over: object = {}) => ({
  id: 'd-1', version: 3, shareRevision: 1, relation: 'owner', withheld: null,
  definition: { schemaVersion: 1, title: TITLE, timezone: 'viewer', refreshSeconds: null, queries: {}, tiles: [] },
  description: { tiles: [], requests: [] }, ...over,
});
const attached = () => attachedDashboardOf(useChatStore.getState(), useChatStore.getState().activeSlotId);
const onRemoved = vi.fn();
const SAID = {
  later: "What this dashboard names can't be checked just now. Try again in a minute.",
  gone: "This dashboard can't be opened any more. Remove it here to go on.",
  newer: "This dashboard was saved by a newer version of PipesHub, so it can't be changed here.",
  hidden: "This dashboard names something you can't open. Take that out on its page first.",
};
async function show(over: Partial<ChatSlot> = {}) {
  const slotId = useChatStore.getState().createSlot(null);
  useChatStore.getState().updateSlot(slotId, over);
  useChatStore.setState({ activeSlotId: slotId, addressDashboardId: 'd-1' });
  const view = render(<Theme><AttachedDashboardChip onRemoved={onRemoved} /></Theme>);
  await act(async () => { await new Promise((r) => setTimeout(r, 0)); });
  return view;
}

beforeEach(() => {
  window.history.replaceState(null, '', '/chat/?dashboardId=d-1&projectId=p-1');
  api.open.mockResolvedValue(dashboard());
});
afterEach(() => {
  cleanup();
  useChatStore.setState(initial, true);
  vi.clearAllMocks();
});

describe('the dashboard above the box', () => {
  it('is named, in the words of its owner as text', async () => {
    const { container } = await show();
    expect(screen.getByRole('group', { name: `This chat changes the dashboard "${TITLE}"` })).toBeTruthy();
    expect(container.querySelector('b')).toBeNull();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('goes for good when it is taken away: from the chat and from the address', async () => {
    await show();
    fireEvent.click(screen.getByRole('button', { name: `Stop changing "${TITLE}" in this chat` }));
    expect(attached()).toBeNull();
    expect(router.replace.mock.calls).toEqual([['/chat/?projectId=p-1']]);
    expect(onRemoved).toHaveBeenCalledTimes(1);
    expect(screen.queryByTestId('attached-dashboard')).toBeNull();
  });

  it.each([
    ['is gone', () => api.open.mockRejectedValue({ statusCode: 404 }), 'gone'],
    ['names something its owner cannot open', () => api.open.mockResolvedValue(dashboard({ withheld: 'not_visible' })), 'hidden'],
    ['was saved by a newer version', () => api.open.mockResolvedValue(dashboard({ definition: null })), 'newer'],
  ])('says before the question is asked that it %s', async (_what, given, problem) => {
    given();
    await show();
    expect(screen.getByRole('alert').textContent).toBe(SAID[problem as keyof typeof SAID]);
  });

  it.each(['gone', 'newer', 'hidden', 'later'] as const)('says what the server said to the last question: %s', async (dashboardProblem) => {
    await show({ dashboardProblem });
    expect(screen.getByRole('alert').textContent).toBe(SAID[dashboardProblem]);
  });

  it.each([
    ['cannot be read', () => api.open.mockRejectedValue({ statusCode: 503 })],
    ['cannot be looked through', () => api.open.mockResolvedValue(dashboard({ withheld: 'unknown', description: null }))],
  ])('is no problem when it only %s just now', async (_what, given) => {
    given();
    await show();
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.getByTestId('attached-dashboard')).toBeTruthy();
  });

  it('is not there in a chat with an agent', async () => {
    await show({ threadAgentId: 'agent-1' });
    expect(screen.queryByTestId('attached-dashboard')).toBeNull();
    expect(api.open).not.toHaveBeenCalled();
  });
});
