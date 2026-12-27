import React from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { cleanup, screen } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { installBrowserShims, renderInTheme } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';
import type { McpMyServerEntry, McpServerTemplate } from '../types';

// These tests cover the default notices, whatever the build's config provides.
// The Enterprise notices these screens show are for admins; render them as an admin would see them.
vi.mock('@/lib/hooks/use-enterprise-prompt', () => ({ useEnterprisePrompt: () => true }));

vi.mock('@/config', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/config')>()),
  EnterpriseFeatureNotice: (await import('@/app/components/ui/enterprise-badge')).EnterpriseFeatureNotice,
  McpAgentApprovalsNotice: (await import('@/app/(main)/agents/agent-builder/components/mcp-agent-approvals-notice'))
    .McpAgentApprovalsNotice,
}));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/app/components/ui/lottie-loader', () => ({ LottieLoader: () => null }));

import { isOfferedForNewServers, replacementFor } from '../catalog-replacement';
import { McpServersLayout } from '../components/mcp-servers-layout';
import { EnterpriseFeatureNotice } from '@/config';
import { McpAddServerDialog } from '../personal/components/mcp-add-server-dialog';

function template(overrides: Partial<McpServerTemplate> = {}): McpServerTemplate {
  return {
    typeId: 'slack',
    displayName: 'Slack (community)',
    description: 'The archived community Slack server.',
    transport: 'stdio',
    defaultAuthMode: 'api_token',
    supportedAuthModes: ['api_token'],
    args: [],
    requiredEnv: [],
    optionalEnv: [],
    defaultScopes: [],
    supportsDcr: false,
    tags: [],
    replacedBy: 'slack_official',
    ...overrides,
  };
}

const OFFICIAL = template({
  typeId: 'slack_official',
  displayName: 'Slack',
  description: "Slack's own hosted server.",
  transport: 'streamable_http',
  defaultAuthMode: 'oauth',
  supportedAuthModes: ['oauth'],
  replacedBy: null,
});

function instance(typeId: string): McpMyServerEntry {
  return {
    _id: `inst-${typeId}`, orgId: 'org-1', createdBy: 'u-1', name: 'Team Slack', typeId, transport: 'stdio',
    authMode: 'api_token', useAdminAuth: false, args: [], requiredEnv: [], optionalEnv: [], scopes: [],
    isCustom: false, createdAt: 1, updatedAt: 1, isAuthenticated: true, tools: [],
  } as McpMyServerEntry;
}

function renderCatalog(templates: McpServerTemplate[], instances: McpMyServerEntry[]) {
  const noop = vi.fn();
  renderInTheme(
    // As the team page draws it.
    <McpServersLayout
      title="MCP servers"
      subtitle=""
      actions={null}
      isLoading={false}
      searchQuery=""
      onSearchChange={noop}
      instances={instances}
      templates={templates}
      catalog={templates.filter(isOfferedForNewServers)}
      catalogDescription=""
      emptyTitle="No MCP servers yet"
      emptyDescription=""
      isAdmin
      busyInstanceId={null}
      onOpen={noop}
      onConnect={noop}
      onReconnect={noop}
      onAdd={noop}
      footer={<EnterpriseFeatureNotice availableIn="enterprise" title="People's own MCP servers" description="" />}
    />
  );
}

beforeEach(() => {
  installBrowserShims();
});

afterEach(() => {
  cleanup();
});

describe('replaced catalog entries', () => {
  it('know their replacement', () => {
    expect(isOfferedForNewServers(template())).toBe(false);
    expect(isOfferedForNewServers(OFFICIAL)).toBe(true);
    expect(replacementFor(template(), [template(), OFFICIAL])).toBe(OFFICIAL);
    expect(replacementFor(OFFICIAL, [template(), OFFICIAL])).toBeNull();
  });

  it('are not offered for setup when nobody uses them', () => {
    renderCatalog([template(), OFFICIAL], []);
    expect(screen.queryByText('Slack (community)')).toBeNull();
    expect(screen.getByText('Slack')).toBeTruthy();
  });

  it('keep the servers made from them listed, named after the entry, while only the replacement is offered', () => {
    renderCatalog([template(), OFFICIAL], [instance('slack')]);
    expect(screen.getByText('Team Slack')).toBeTruthy();
    expect(screen.getByText(/^Slack \(community\) · /)).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Set up' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Add another' })).toBeNull();
  });

  it('offer "Add another" on an entry still offered that is already in use', () => {
    renderCatalog([template(), OFFICIAL], [instance('slack'), instance('slack_official')]);
    expect(screen.getAllByRole('button', { name: 'Add another' })).toHaveLength(1);
  });

  it('are left out of the personal "add server" list', () => {
    renderInTheme(
      <McpAddServerDialog
        open
        onOpenChange={vi.fn()}
        templates={[template({ transport: 'streamable_http' }), OFFICIAL]}
        onPickTemplate={vi.fn()}
        onPickCustom={vi.fn()}
      />
    );
    expect(screen.queryByText('Slack (community)')).toBeNull();
    expect(screen.getByText('Slack')).toBeTruthy();
  });
});

describe('the admin catalog in this edition', () => {
  it("says reviewing people's own servers is in the Enterprise Edition, in place of that list", () => {
    renderCatalog([OFFICIAL], []);
    const notice = screen.getByTestId('enterprise-feature-notice');
    expect(notice.textContent).toContain("People's own MCP servers");
    expect(notice.textContent).toContain('Available in Enterprise');
  });
});
