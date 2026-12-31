import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, screen } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { installBrowserShims, renderInTheme } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';
import type { McpMyServerEntry } from '../../../types';

vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
// The organization server's rules section a build configures; null is this build's (the tab's own markup).
const slot = vi.hoisted(() => ({
  section: null as null | ((props: { instanceId: string; tools: { name: string }[] | null }) => React.ReactNode),
}));
vi.mock('@/config', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/config')>()),
  get McpOrgToolRulesSection() {
    return slot.section;
  },
}));

import { McpToolsApprovalsTab, type McpToolsLoad } from '../mcp-tools-approvals-tab';

const noAuth: McpMyServerEntry = {
  _id: 'inst-1',
  orgId: 'org-1',
  createdBy: 'u-1',
  name: 'Sentry',
  transport: 'streamable_http',
  authMode: 'none',
  useAdminAuth: false,
  requiredEnv: [],
  optionalEnv: [],
  isCustom: true,
  createdAt: 1,
  updatedAt: 1,
  isAuthenticated: true,
  tools: [],
};

const asksForSignIn: McpToolsLoad = {
  status: 'error',
  code: 'reauth',
  message: "This server asks for a sign-in, but it's set to No authentication.",
};

function renderTab(props: Partial<React.ComponentProps<typeof McpToolsApprovalsTab>> = {}) {
  const handlers = { onRefresh: vi.fn(), onAuthenticate: vi.fn(), onReauthenticate: vi.fn(), onEditServer: vi.fn() };
  renderInTheme(
    <McpToolsApprovalsTab instance={noAuth} state="needs_auth_mode" load={asksForSignIn} editor={null} isBusy={false} {...handlers} {...props} />,
  );
  return handlers;
}

beforeEach(() => {
  installBrowserShims();
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  slot.section = null;
});

describe("McpToolsApprovalsTab, an organization server's rules (no editor of the person's own)", () => {
  const ready: McpToolsLoad = { status: 'ready', tools: [{ name: 'create_issue', description: 'Files an issue' }] };

  it('lists the tools when the build configures no section', () => {
    renderTab({ state: 'ready', load: ready });

    expect(screen.getByTestId('mcp-tool-list')).toBeTruthy();
    expect(screen.queryByTestId('org-rules-section')).toBeNull();
  });

  it('renders the configured section in their place, with the server and its tools', () => {
    const seen: unknown[] = [];
    slot.section = (props) => {
      seen.push(props);
      return <div data-testid="org-rules-section" />;
    };
    renderTab({ state: 'ready', load: ready });

    expect(screen.getByTestId('org-rules-section')).toBeTruthy();
    expect(screen.queryByTestId('mcp-tool-list')).toBeNull();
    expect(seen.at(-1)).toEqual({ instanceId: 'inst-1', tools: [expect.objectContaining({ name: 'create_issue' })] });
  });

  it('gives the section no tools while the list is not known', () => {
    const seen: unknown[] = [];
    slot.section = (props) => {
      seen.push(props);
      return null;
    };
    renderTab();

    expect(seen.at(-1)).toEqual({ instanceId: 'inst-1', tools: null });
  });
});

describe('McpToolsApprovalsTab, a server set to No authentication that asks for a sign-in', () => {
  it('says so, and Edit server opens its settings instead of asking for a sign-in', () => {
    const handlers = renderTab();

    expect(screen.getByText('This server asks for a sign-in')).toBeTruthy();
    expect(screen.queryByText(/No sign-in needed/)).toBeNull();
    // The generic "Couldn't load the tool list" box would only repeat it.
    expect(screen.queryByText("Couldn't load the tool list")).toBeNull();
    expect(screen.queryByRole('button', { name: /Reconnect|Reauthenticate|Connect/ })).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'Edit server' }));
    expect(handlers.onEditServer).toHaveBeenCalledOnce();
    expect(handlers.onReauthenticate).not.toHaveBeenCalled();
  });

  it('offers no Edit server to someone who cannot change it', () => {
    renderTab({ onEditServer: undefined });

    expect(screen.getByText('This server asks for a sign-in')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Edit server' })).toBeNull();
  });

  it('a server set to No authentication that answers still says no sign-in is needed', () => {
    renderTab({ state: 'ready', load: { status: 'ready', tools: [] } });

    expect(screen.getByText(/No sign-in needed/)).toBeTruthy();
    expect(screen.queryByText('This server asks for a sign-in')).toBeNull();
  });

  it('still shows a later failure that is not the sign-in request, with Try again', () => {
    const handlers = renderTab({ load: { status: 'error', code: 'unreachable', message: "Couldn't load this MCP server's tools." } });

    expect(screen.getByText("Couldn't load the tool list")).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: /Try again/ }));
    expect(handlers.onRefresh).toHaveBeenCalledOnce();
  });
});

describe('McpToolsApprovalsTab, a sign-in the server refused', () => {
  it('says so once, in the sign-in card, not again as a failed tool list', () => {
    renderTab({
      instance: { ...noAuth, authMode: 'oauth', isAuthenticated: true },
      state: 'needs_reconnect',
      load: { status: 'error', code: 'reauth', message: 'Reconnect needed' },
    });

    expect(screen.getByText('Sign-in expired')).toBeTruthy();
    expect(screen.queryByText("Couldn't load the tool list")).toBeNull();
  });
});
