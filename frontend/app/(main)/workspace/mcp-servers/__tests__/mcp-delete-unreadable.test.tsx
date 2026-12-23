import React from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { installBrowserShims, renderInTheme } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';
import { useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import { useUserStore } from '@/lib/store/user-store';

const router = vi.hoisted(() => ({ replace: vi.fn(), push: vi.fn() }));
const mcpApi = vi.hoisted(() => ({
  getCatalog: vi.fn(),
  getMyMcpServers: vi.fn(),
  listInstances: vi.fn(),
  deleteUnreadableInstances: vi.fn(),
}));
vi.mock('next/navigation', () => ({ useRouter: () => router, useSearchParams: () => new URLSearchParams() }));
vi.mock('../api', () => ({ McpServersApi: mcpApi }));
vi.mock('@/app/components/ui/service-gate', () => ({
  ServiceGate: ({ children }: { children: React.ReactNode }) => <>{children}</>,
}));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/app/components/ui/lottie-loader', () => ({ LottieLoader: () => null }));

import TeamMcpServersPage from '../team/page';
import PersonalMcpServersPage from '../personal/page';
import { useToastStore } from '@/lib/store/toast-store';
import { isStoredSettingsErrorShownInline } from '@/lib/api/stored-settings-error';

/** What the API client hands a page for a 503 CONFIG_UNREADABLE. */
const unreadable = {
  type: 'SERVER_ERROR',
  message: 'x',
  statusCode: 503,
  originalError: { response: { status: 503, data: { error: { code: 'CONFIG_UNREADABLE' } } } },
};

function signInAsAdmin() {
  useUserStore.setState({
    isInitialized: true,
    profile: {
      userId: 'u-admin', firstName: null, lastName: null, fullName: null, email: null,
      isAdmin: true, avatarUrl: null, hasLoggedIn: true,
    },
  } as never);
}

beforeEach(() => {
  installBrowserShims();
  signInAsAdmin();
  useFeatureFlagsStore.setState({ flags: { ENABLE_MCP: true }, loaded: true } as never);
  mcpApi.getCatalog.mockResolvedValue({ templates: [], customStdioAllowed: false });
  mcpApi.getMyMcpServers.mockResolvedValue({ instances: [] });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('the team MCP servers page, when a stored server cannot be read', () => {
  it('says the stored settings cannot be read and offers the delete, not an empty catalog', async () => {
    mcpApi.listInstances.mockRejectedValue(unreadable);
    renderInTheme(<TeamMcpServersPage />);

    const banner = await screen.findByTestId('stored-settings-banner');
    expect(banner.textContent).toContain("can't be read");
    // An unreadable list is not an empty one.
    expect(screen.queryByText('No MCP servers yet')).toBeNull();
    expect(within(banner).getByTestId('stored-settings-replace').textContent).toBe('Delete unreadable servers');
    expect(mcpApi.deleteUnreadableInstances).not.toHaveBeenCalled();
  });

  it('claims every read that failed this way, so the note is the only place it is said', async () => {
    const catalogFailure = { ...unreadable };
    const listFailure = { ...unreadable };
    mcpApi.getCatalog.mockRejectedValue(catalogFailure);
    mcpApi.listInstances.mockRejectedValue(listFailure);
    renderInTheme(<TeamMcpServersPage />);

    await screen.findByTestId('stored-settings-banner');
    expect(isStoredSettingsErrorShownInline(catalogFailure)).toBe(true);
    expect(isStoredSettingsErrorShownInline(listFailure)).toBe(true);
  });

  it('deletes only after the admin confirms, then reloads the list', async () => {
    mcpApi.listInstances.mockRejectedValueOnce(unreadable).mockResolvedValue({ instances: [] });
    mcpApi.deleteUnreadableInstances.mockResolvedValue({
      success: true,
      deleted: [
        { instanceId: 'i-1', referencingAgents: [] },
        { instanceId: 'i-2', referencingAgents: [] },
      ],
    });
    renderInTheme(<TeamMcpServersPage />);

    fireEvent.click(await screen.findByTestId('stored-settings-replace'));
    expect(mcpApi.deleteUnreadableInstances).not.toHaveBeenCalled();
    const dialog = await screen.findByRole('alertdialog');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Delete' }));

    await waitFor(() => expect(mcpApi.deleteUnreadableInstances).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(mcpApi.listInstances).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.queryByTestId('stored-settings-banner')).toBeNull());
    // No deleted server was attached to an agent, so there is nothing to reattach.
    expect(screen.queryByTestId('mcp-deleted-unreadable-agents')).toBeNull();
  });

  it('after the delete, lists each agent that had a deleted server attached, once, until dismissed', async () => {
    mcpApi.listInstances.mockRejectedValueOnce(unreadable).mockResolvedValue({ instances: [] });
    mcpApi.deleteUnreadableInstances.mockResolvedValue({
      success: true,
      deleted: [
        { instanceId: 'i-1', referencingAgents: [{ id: 'a1', name: 'Sales bot' }, { id: 'a2', name: 'Support bot' }] },
        { instanceId: 'i-2', referencingAgents: [{ id: 'a1', name: 'Sales bot' }] },
      ],
    });
    renderInTheme(<TeamMcpServersPage />);

    fireEvent.click(await screen.findByTestId('stored-settings-replace'));
    const dialog = await screen.findByRole('alertdialog');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Delete' }));

    const notice = await screen.findByTestId('mcp-deleted-unreadable-agents');
    expect(notice.textContent).toContain('2 agents lost a deleted server');
    expect(within(notice).getByText('Sales bot')).toBeTruthy();
    expect(within(notice).getAllByText(/^(Sales|Support) bot$/).map((el) => el.textContent)).toEqual(['Sales bot', 'Support bot']);
    // The list stays after the page reloads its servers.
    await waitFor(() => expect(mcpApi.listInstances).toHaveBeenCalledTimes(2));
    expect(screen.getByTestId('mcp-deleted-unreadable-agents')).toBeTruthy();

    fireEvent.click(within(notice).getByRole('button', { name: 'Dismiss' }));
    expect(screen.queryByTestId('mcp-deleted-unreadable-agents')).toBeNull();
  });

  it('shows no banner when the list reads', async () => {
    mcpApi.listInstances.mockResolvedValue({ instances: [] });
    renderInTheme(<TeamMcpServersPage />);
    await waitFor(() => expect(mcpApi.listInstances).toHaveBeenCalled());
    expect(screen.queryByTestId('stored-settings-banner')).toBeNull();
  });

  it('says the servers are unavailable, not empty or disabled, while the settings store cannot be reached', async () => {
    // A store outage reads as 503, not as the 403 "disabled" the flag's safe value used to answer.
    mcpApi.listInstances.mockRejectedValue({
      type: 'SERVER_ERROR',
      message: 'x',
      statusCode: 503,
      originalError: { response: { status: 503, data: { detail: "The settings store couldn't be reached." } } },
    });
    renderInTheme(<TeamMcpServersPage />);

    const notice = await screen.findByTestId('mcp-store-unavailable');
    expect(within(notice).getByText(/temporarily unavailable/)).toBeTruthy();
    expect(screen.queryByTestId('stored-settings-banner')).toBeNull();
    expect(screen.queryByText(/disabled/i)).toBeNull();
  });
});

describe('the personal MCP servers page, when a stored server cannot be read', () => {
  it('tells a member, in one note, to ask an admin, with no toast and no "no servers" empty state', async () => {
    useUserStore.setState({ isInitialized: true, profile: { userId: 'u-m', isAdmin: false } } as never);
    useToastStore.setState({ toasts: [] } as never);
    const failure = { ...unreadable };
    mcpApi.getMyMcpServers.mockRejectedValue(failure);
    renderInTheme(<PersonalMcpServersPage />);

    const banner = await screen.findByTestId('stored-settings-banner');
    expect(banner.textContent).toContain('Ask your admin');
    expect(screen.queryByTestId('stored-settings-replace')).toBeNull();
    expect(screen.queryByText('No MCP servers available')).toBeNull();
    expect(isStoredSettingsErrorShownInline(failure)).toBe(true);
    expect(useToastStore.getState().toasts).toEqual([]);
  });

  it('says the servers are unavailable, not empty, while the settings store cannot be reached', async () => {
    useToastStore.setState({ toasts: [] } as never);
    mcpApi.getMyMcpServers.mockRejectedValue({
      type: 'SERVER_ERROR',
      message: 'x',
      statusCode: 503,
      originalError: { response: { status: 503, data: { detail: "The settings store couldn't be reached." } } },
    });
    renderInTheme(<PersonalMcpServersPage />);

    await screen.findByTestId('mcp-store-unavailable');
    expect(screen.queryByText('No MCP servers available')).toBeNull();
    expect(useToastStore.getState().toasts).toEqual([]);
  });
});
