import React from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, cleanup, fireEvent, screen, waitFor } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { installBrowserShims, renderInTheme } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';
import { useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import { useUserStore } from '@/lib/store/user-store';
import type { McpMyServerEntry } from '../types';

const router = vi.hoisted(() => ({ replace: vi.fn(), push: vi.fn() }));
const params = vi.hoisted(() => ({ current: new URLSearchParams() }));
const mcpApi = vi.hoisted(() => ({
  getMyMcpServers: vi.fn(),
  getCatalog: vi.fn(),
  listInstances: vi.fn(),
  getInstanceTools: vi.fn(),
  getMyToolRules: vi.fn(),
  removeCredentials: vi.fn(),
}));
vi.mock('next/navigation', () => ({ useRouter: () => router, useSearchParams: () => params.current }));
vi.mock('../api', () => ({ McpServersApi: mcpApi }));
vi.mock('@/app/components/ui/service-gate', () => ({
  ServiceGate: ({ children }: { children: React.ReactNode }) => <>{children}</>,
}));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/app/components/ui/lottie-loader', () => ({ LottieLoader: () => null }));

import PersonalMcpServersPage from '../personal/page';
import TeamMcpServersPage from '../team/page';
import { useToastStore } from '@/lib/store/toast-store';
import { refusal } from '../../__tests__/refusal';

const shownToasts = () =>
  useToastStore
    .getState()
    .toasts.filter((t) => !t.isExiting)
    .map((t) => [t.variant, t.title, t.description]);

function server(name: string, overrides: Partial<McpMyServerEntry> = {}): McpMyServerEntry {
  return {
    _id: `inst-${name}`, orgId: 'org-1', createdBy: 'u-1', name, transport: 'streamable_http',
    authMode: 'none', useAdminAuth: false, args: [], requiredEnv: [], optionalEnv: [], scopes: [],
    isCustom: true, createdAt: 1, updatedAt: 1, isAuthenticated: true, tools: [], ...overrides,
  };
}

beforeEach(() => {
  installBrowserShims();
  params.current = new URLSearchParams();
  useFeatureFlagsStore.setState({ flags: { ENABLE_MCP: true } } as never);
  mcpApi.getCatalog.mockResolvedValue({ templates: [], customStdioAllowed: false });
  mcpApi.getInstanceTools.mockResolvedValue({ tools: [] });
  mcpApi.getMyToolRules.mockResolvedValue({ tools: {} });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('the personal MCP servers page', () => {
  it("says why the list didn't load, under the page's title", async () => {
    useToastStore.getState().clearAll();
    mcpApi.getMyMcpServers.mockRejectedValue(refusal(403, 'Personal MCP servers are turned off for your role'));
    renderInTheme(<PersonalMcpServersPage />);

    await waitFor(() =>
      expect(shownToasts()).toEqual([
        ['error', 'Failed to load MCP servers', 'Personal MCP servers are turned off for your role. Reference: req-e9e'],
      ]),
    );
  });

  it('keeps the newest list when an older load answers last', async () => {
    let answerFirst: (value: { instances: McpMyServerEntry[] }) => void = () => {};
    mcpApi.getMyMcpServers
      .mockReturnValueOnce(new Promise((resolve) => { answerFirst = resolve; }))
      .mockResolvedValueOnce({ instances: [server('Newer')] });

    renderInTheme(<PersonalMcpServersPage />);
    await waitFor(() => expect(mcpApi.getMyMcpServers).toHaveBeenCalledTimes(1));
    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    expect(await screen.findByText('Newer')).toBeTruthy();

    await act(async () => answerFirst({ instances: [server('Older')] }));

    expect(screen.getByText('Newer')).toBeTruthy();
    expect(screen.queryByText('Older')).toBeNull();
  });

  it('opens a server on its own page', async () => {
    mcpApi.getMyMcpServers.mockResolvedValue({ instances: [server('Jira')] });
    renderInTheme(<PersonalMcpServersPage />);

    fireEvent.click(await screen.findByRole('link', { name: 'Jira' }));
    expect(router.push).toHaveBeenCalledWith('/workspace/mcp-servers/personal/?serverId=inst-Jira');
  });

  it('shows the server named in the address, and goes back to the list', async () => {
    params.current = new URLSearchParams('serverId=inst-Jira');
    mcpApi.getMyMcpServers.mockResolvedValue({ instances: [server('Jira'), server('Notion')] });
    renderInTheme(<PersonalMcpServersPage />);

    expect(await screen.findByRole('heading', { name: 'Jira' })).toBeTruthy();
    expect(screen.queryByText('Notion')).toBeNull();
    await waitFor(() => expect(mcpApi.getMyToolRules).toHaveBeenCalledWith('inst-Jira'));

    fireEvent.click(screen.getByRole('button', { name: /MCP servers/ }));
    expect(router.push).toHaveBeenCalledWith('/workspace/mcp-servers/personal/');
  });

  it('says what is left on a server just added, and drops the note from the address when dismissed', async () => {
    params.current = new URLSearchParams('serverId=inst-Jira&added=1');
    mcpApi.getMyMcpServers.mockResolvedValue({ instances: [server('Jira', { authMode: 'oauth', isAuthenticated: false })] });
    renderInTheme(<PersonalMcpServersPage />);

    expect(await screen.findByText('Jira is added. Sign in below so its tools can run.')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Done' }));
    expect(router.replace).toHaveBeenCalledWith('/workspace/mcp-servers/personal/?serverId=inst-Jira');
  });

  it('shows the list when the server in the address is gone', async () => {
    params.current = new URLSearchParams('serverId=inst-Deleted');
    mcpApi.getMyMcpServers.mockResolvedValue({ instances: [server('Jira')] });
    renderInTheme(<PersonalMcpServersPage />);

    expect(await screen.findByRole('link', { name: 'Jira' })).toBeTruthy();
  });
});

describe('the team MCP servers page', () => {
  beforeEach(() => {
    useUserStore.setState({ isInitialized: true, profile: { isAdmin: true } } as never);
    mcpApi.getMyMcpServers.mockResolvedValue({ instances: [] });
  });

  it("says why the list didn't load, under the page's title", async () => {
    useToastStore.getState().clearAll();
    // A 500: a 503 is the settings store being down, which the page shows in place (mcp-delete-unreadable.test.tsx).
    mcpApi.listInstances.mockRejectedValue(refusal(500, 'The MCP gateway is restarting; try again in a minute'));
    renderInTheme(<TeamMcpServersPage />);

    await waitFor(() =>
      expect(shownToasts()).toEqual([
        ['error', 'Failed to load MCP servers', 'The MCP gateway is restarting; try again in a minute. Reference: req-e9e'],
      ]),
    );
  });

  it('says which servers are down or blocked, not Connected', async () => {
    const servers = [server('Up'), server('Down'), server('Blocked')];
    const failure: Record<string, Partial<McpMyServerEntry>> = {
      Down: { toolsErrorCode: 'unreachable', toolsError: "Couldn't reach the server." },
      Blocked: { toolsErrorCode: 'blocked', toolsError: 'This address is blocked.' },
    };
    mcpApi.listInstances.mockResolvedValue({ instances: servers });
    // As the API answers: only a listing with tools connects to the servers, so only it knows.
    mcpApi.getMyMcpServers.mockImplementation(async (includeTools = true) => ({
      instances: servers.map((entry) => ({ ...entry, ...(includeTools ? failure[entry.name] : {}) })),
    }));
    renderInTheme(<TeamMcpServersPage />);

    expect(await screen.findByText("Can't reach server")).toBeTruthy();
    expect(screen.getByText("Couldn't reach the server.")).toBeTruthy();
    expect(screen.getByText('This address is blocked.')).toBeTruthy();
    expect(screen.getAllByText('Connected')).toHaveLength(1);
    expect(screen.getByRole('radio', { name: 'Unavailable (2)' })).toBeTruthy();
  });

  it('lists the servers, and frees the page after a disconnect, while one server does not answer', async () => {
    params.current = new URLSearchParams('serverId=inst-Slow');
    const slow = server('Slow', { authMode: 'api_token' });
    mcpApi.listInstances.mockResolvedValue({ instances: [slow] });
    let answer: (value: { instances: McpMyServerEntry[] }) => void = () => {};
    mcpApi.getMyMcpServers.mockImplementation((includeTools = true) =>
      includeTools ? new Promise((resolve) => { answer = resolve; }) : Promise.resolve({ instances: [slow] }),
    );
    mcpApi.removeCredentials.mockResolvedValue({ success: true });
    renderInTheme(<TeamMcpServersPage />);

    fireEvent.keyDown(await screen.findByRole('button', { name: 'More actions' }), { key: 'Enter' });
    fireEvent.click(await screen.findByRole('menuitem', { name: /Disconnect/ }));
    fireEvent.click(await screen.findByRole('button', { name: 'Disconnect' }));
    await waitFor(() => expect(mcpApi.removeCredentials).toHaveBeenCalledWith('inst-Slow'));

    await waitFor(() => expect(screen.getByRole('button', { name: 'Reauthenticate' })).toHaveProperty('disabled', false));
    await act(async () => answer({ instances: [{ ...slow, toolsErrorCode: 'unreachable', toolsError: 'No answer.' }] }));
    expect(screen.getByText("Can't reach server")).toBeTruthy();
  });

  it('lists every organization server on its own row, and links to the personal page', async () => {
    mcpApi.listInstances.mockResolvedValue({
      instances: [server('Jira — Support', { authMode: 'oauth', isAuthenticated: false }), server('Jira — Sales', { authMode: 'oauth', isAuthenticated: false })],
    });
    renderInTheme(<TeamMcpServersPage />);

    expect(await screen.findByRole('link', { name: 'Jira — Support' })).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Jira — Sales' })).toBeTruthy();
    expect(screen.getByRole('radio', { name: 'Needs action (2)' })).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: /Your MCP servers/ }));
    expect(router.push).toHaveBeenCalledWith('/workspace/mcp-servers/personal/');
  });

  it('shows the server named in the address with its tools listed, not its rules', async () => {
    params.current = new URLSearchParams('serverId=inst-GitHub');
    mcpApi.listInstances.mockResolvedValue({ instances: [server('GitHub')] });
    renderInTheme(<TeamMcpServersPage />);

    expect(await screen.findByRole('heading', { name: 'GitHub' })).toBeTruthy();
    await waitFor(() => expect(mcpApi.getInstanceTools).toHaveBeenCalledWith('inst-GitHub', { cached: true }));
    expect(mcpApi.getMyToolRules).not.toHaveBeenCalled();
  });
});
