import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, screen } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { installBrowserShims, renderInTheme } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';
import type { UnavailableTool } from '../../../unavailable-tools';
import { nodeError, serverRefusal } from '@/lib/api/__tests__/server-refusal';
import { ErrorType } from '@/lib/api/api-error';

const toolsetsApi = vi.hoisted(() => ({
  findMyToolsetByInstanceId: vi.fn(),
  getInstanceOAuthAuthorizationUrl: vi.fn(),
}));
const mcpApi = vi.hoisted(() => ({ getMyMcpServers: vi.fn(), getOAuthAuthorizationUrl: vi.fn(), authenticate: vi.fn() }));
const chat = vi.hoisted(() => ({
  streamMessageForSlot: vi.fn(),
  buildStreamChatRequestForSlot: vi.fn((slotId: string, query: string) => ({ slotId, query })),
}));
vi.mock('@/app/(main)/toolsets/api', () => ({ ToolsetsApi: toolsetsApi }));
vi.mock('@/app/(main)/workspace/mcp-servers/api', () => ({ McpServersApi: mcpApi }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/app/(main)/agents/agent-builder/components/user-toolset-config-dialog', () => ({
  UserToolsetConfigDialog: ({ toolset, onSuccess }: { toolset: { displayName: string }; onSuccess: () => void }) => (
    <button type="button" onClick={onSuccess}>{`Save ${toolset.displayName}`}</button>
  ),
}));
vi.mock('../../../streaming', () => ({ streamMessageForSlot: chat.streamMessageForSlot }));
vi.mock('../../../runtime', () => ({ buildStreamChatRequestForSlot: chat.buildStreamChatRequestForSlot }));
vi.mock('../../../store', () => ({ useChatStore: { getState: () => ({ activeSlotId: 'slot-1' }) } }));

import { ConnectToolsCard } from '../connect-tools-card';
import { UnavailableToolsNotice } from '../unavailable-tools-notice';

const QUESTION = 'Summarise my unread email';

const GMAIL: UnavailableTool = {
  kind: 'toolset', instanceId: 'ts-gmail', displayName: 'Gmail', problem: 'not_authenticated',
  sharedCredential: false, userCanConnect: true,
};
const JIRA: UnavailableTool = {
  kind: 'toolset', instanceId: 'ts-jira', displayName: 'Jira', problem: 'not_configured',
  sharedCredential: false, userCanConnect: true,
};
const SEARCH: UnavailableTool = {
  kind: 'mcp', instanceId: 'mcp-search', displayName: 'Search', problem: 'not_authenticated', authMode: 'api_token',
  sharedCredential: true, userCanConnect: false,
};
const OLD: UnavailableTool = {
  kind: 'mcp', instanceId: 'mcp-old', displayName: 'Old Jira', problem: 'not_found', sharedCredential: false, userCanConnect: false,
};

function toolsetRow(overrides: Record<string, unknown> = {}) {
  return { name: 'gmail', displayName: 'Gmail', instanceId: 'ts-gmail', authType: 'OAUTH', isAuthenticated: false, ...overrides };
}

function fakePopup() {
  const popup = { closed: false, focus: vi.fn(), close: vi.fn() };
  popup.close.mockImplementation(() => {
    popup.closed = true;
  });
  return popup;
}

beforeEach(() => {
  installBrowserShims();
  toolsetsApi.getInstanceOAuthAuthorizationUrl.mockResolvedValue({ success: true, authorizationUrl: 'https://accounts.example.com/o' });
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.clearAllMocks();
});

describe('ConnectToolsCard', () => {
  it('lists toolsets and MCP servers with what each needs', () => {
    renderInTheme(
      <ConnectToolsCard items={[GMAIL, SEARCH, OLD]} serviceAccount={false} question={QUESTION} blocked={false} />,
    );

    expect(screen.getByText("This answer couldn't use some tools")).toBeTruthy();
    expect(screen.getByText('Gmail')).toBeTruthy();
    expect(screen.getAllByRole('button', { name: 'Connect' })).toHaveLength(1);
    expect(screen.getByText('Waiting for an admin to add the shared credential')).toBeTruthy();
    expect(screen.getByText("Removed. Ask the agent's owner to update it.")).toBeTruthy();
  });

  it('signs in to an OAuth toolset through the sign-in dialog, then asks the question again', async () => {
    toolsetsApi.findMyToolsetByInstanceId.mockResolvedValue(toolsetRow());
    renderInTheme(<ConnectToolsCard items={[GMAIL]} serviceAccount={false} question={QUESTION} blocked={false} />);

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Connect' }));
    });
    expect(toolsetsApi.getInstanceOAuthAuthorizationUrl).not.toHaveBeenCalled();
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Save Gmail' }));

    expect(screen.getByText('Connected')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    expect(chat.streamMessageForSlot).toHaveBeenCalledWith('slot-1', QUESTION, { slotId: 'slot-1', query: QUESTION });
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
  });

  it('opens the credentials dialog for a toolset that does not use OAuth', async () => {
    toolsetsApi.findMyToolsetByInstanceId.mockResolvedValue(toolsetRow({ instanceId: 'ts-jira', displayName: 'Jira', authType: 'API_TOKEN' }));
    renderInTheme(<ConnectToolsCard items={[JIRA]} serviceAccount={false} question={QUESTION} blocked />);

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Connect' }));
    });
    fireEvent.click(screen.getByRole('button', { name: 'Save Jira' }));

    expect(screen.getByText('Connected')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Try again' })).toBeTruthy();
  });

  it('says where to connect a toolset it cannot find', async () => {
    toolsetsApi.findMyToolsetByInstanceId.mockResolvedValue(undefined);
    renderInTheme(<ConnectToolsCard items={[GMAIL]} serviceAccount={false} question={QUESTION} blocked />);

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Connect' }));
    });

    expect(screen.getByRole('alert').textContent).toMatch(/Workspace → Actions/);
  });

  it("says why a toolset could not be looked up, in the server's words, not that it cannot be found", async () => {
    toolsetsApi.findMyToolsetByInstanceId.mockRejectedValue(
      serverRefusal(403, nodeError('HTTP_FORBIDDEN', 'Your admin has turned off personal toolsets')),
    );
    renderInTheme(<ConnectToolsCard items={[GMAIL]} serviceAccount={false} question={QUESTION} blocked />);

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Connect' }));
    });

    expect(screen.getByRole('alert').textContent).toContain('Your admin has turned off personal toolsets');
    expect(screen.getByRole('alert').textContent).not.toMatch(/Workspace → Actions/);
  });

  it('looks the toolset up quietly, so its reason shows once, on the card', async () => {
    toolsetsApi.findMyToolsetByInstanceId.mockResolvedValue(undefined);
    renderInTheme(<ConnectToolsCard items={[GMAIL]} serviceAccount={false} question={QUESTION} blocked />);
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Connect' }));
    });
    expect(toolsetsApi.findMyToolsetByInstanceId).toHaveBeenCalledWith('ts-gmail', { quiet: true });
  });

  it("says why an MCP server could not be looked up, from a quiet call, in the server's words", async () => {
    const TOKEN_MCP: UnavailableTool = { ...SEARCH, instanceId: 'mcp-token', sharedCredential: false, userCanConnect: true };
    mcpApi.getMyMcpServers.mockRejectedValue(serverRefusal(403, nodeError('HTTP_FORBIDDEN', 'Your admin has turned off MCP servers')));
    renderInTheme(<ConnectToolsCard items={[TOKEN_MCP]} serviceAccount={false} question={QUESTION} blocked />);
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Connect' }));
    });
    expect(mcpApi.getMyMcpServers).toHaveBeenCalledWith(false, { quiet: true });
    expect(screen.getByRole('alert').textContent).toContain('Your admin has turned off MCP servers');
  });

  it.each(['toolset', 'mcp'] as const)('a cancelled %s lookup says nothing on the card', async (kind) => {
    const cancelled = { type: ErrorType.REQUEST_CANCELLED, message: 'Request was cancelled.' };
    const item: UnavailableTool =
      kind === 'toolset' ? GMAIL : { ...SEARCH, instanceId: 'mcp-token', sharedCredential: false, userCanConnect: true };
    toolsetsApi.findMyToolsetByInstanceId.mockRejectedValue(cancelled);
    mcpApi.getMyMcpServers.mockRejectedValue(cancelled);
    renderInTheme(<ConnectToolsCard items={[item]} serviceAccount={false} question={QUESTION} blocked />);
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Connect' }));
    });
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.queryByText(/cancelled/i)).toBeNull();
    expect((screen.getByRole('button', { name: 'Connect' }) as HTMLButtonElement).disabled).toBe(false);
  });

  it('a stopped run offers no retry while something only an admin can fix is missing', async () => {
    toolsetsApi.findMyToolsetByInstanceId.mockResolvedValue(toolsetRow({ instanceId: 'ts-jira', displayName: 'Jira', authType: 'API_TOKEN' }));
    renderInTheme(<ConnectToolsCard items={[JIRA, SEARCH]} serviceAccount={false} question={QUESTION} blocked />);

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Connect' }));
    });
    fireEvent.click(screen.getByRole('button', { name: 'Save Jira' }));

    expect(screen.getByText('Connected')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
  });

  it("someone else's personal action offers no Connect and sends the asker to the agent's owner", () => {
    renderInTheme(
      <ConnectToolsCard
        items={[{ ...JIRA, userCanConnect: false, scope: 'personal' }, GMAIL]}
        serviceAccount={false}
        question={QUESTION}
        blocked
      />,
    );

    expect(screen.getByText("Personal action. Ask the agent's owner to switch it.")).toBeTruthy();
    expect(screen.queryByText('Ask an admin to connect it')).toBeNull();
    // Only the org action the asker can connect has a button.
    expect(screen.getAllByRole('button', { name: 'Connect' })).toHaveLength(1);
  });

  it('an action whose owner could not be checked offers no Connect, names no admin and says to try again', () => {
    renderInTheme(
      <ConnectToolsCard
        items={[{ ...JIRA, userCanConnect: false, scope: 'unknown' }]}
        serviceAccount={false}
        question={QUESTION}
        blocked
      />,
    );

    expect(screen.getByText("Couldn't check who can connect this. Try again in a moment.")).toBeTruthy();
    expect(screen.queryByText('Ask an admin to connect it')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Connect' })).toBeNull();
  });

  it('a service account agent asks an admin and connects nothing here', () => {
    renderInTheme(
      <ConnectToolsCard
        items={[{ ...GMAIL, userCanConnect: false }]}
        agentId="sa-1"
        serviceAccount
        question={QUESTION}
        blocked
      />,
    );

    expect(screen.getByText("This agent's tools aren't connected")).toBeTruthy();
    expect(screen.getByText('Ask an admin to connect it')).toBeTruthy();
    expect(screen.getByText(/Ask an admin to connect Gmail in Agent Builder/)).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Connect' })).toBeNull();
    expect(screen.getByRole('link', { name: 'Open Agent Builder' }).getAttribute('href')).toBe('/agents/edit?agentKey=sa-1');
  });
});

describe('UnavailableToolsNotice', () => {
  it('says nothing when the answer called no tool it lacks', () => {
    renderInTheme(<UnavailableToolsNotice items={[]} question={QUESTION} />);

    expect(screen.queryByTestId('connect-tools')).toBeNull();
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('shows the card at once for each tool the answer called, and for no other', () => {
    renderInTheme(
      <UnavailableToolsNotice items={[{ ...GMAIL, needed: true }, { ...JIRA, needed: true }]} question={QUESTION} />,
    );

    expect(screen.getByTestId('connect-tools')).toBeTruthy();
    expect(screen.getByText('Gmail')).toBeTruthy();
    expect(screen.getByText('Jira')).toBeTruthy();
    expect(screen.getAllByRole('button', { name: 'Connect' })).toHaveLength(2);
  });

  it('leaves out a tool of the list the answer did not call, and a list saved before the stubs', () => {
    renderInTheme(<UnavailableToolsNotice items={[{ ...GMAIL, needed: true }, JIRA]} question={QUESTION} />);
    expect(screen.getByText('Gmail')).toBeTruthy();
    expect(screen.queryByText('Jira')).toBeNull();
    cleanup();

    renderInTheme(<UnavailableToolsNotice items={[GMAIL, JIRA]} question={QUESTION} />);
    expect(screen.queryByTestId('connect-tools')).toBeNull();
  });

  it('someone who did not ask is told nothing of the tools: they are the asker\'s own connections', () => {
    renderInTheme(
      <UnavailableToolsNotice
        items={[{ ...GMAIL, needed: true }, { ...JIRA, needed: true }]}
        question={QUESTION}
        readOnlyFor={{ agentName: 'Mail Helper' }}
      />,
    );

    expect(screen.queryByTestId('tools-unavailable-line')).toBeNull();
    expect(screen.queryByText(/Gmail|Jira/)).toBeNull();
    expect(screen.queryByRole('button')).toBeNull();
  });
});
