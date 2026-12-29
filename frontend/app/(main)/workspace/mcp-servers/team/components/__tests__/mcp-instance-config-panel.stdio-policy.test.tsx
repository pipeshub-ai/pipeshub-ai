import React from 'react';
import { describe, it, expect, afterEach, vi } from 'vitest';
import { render, cleanup, fireEvent, screen, within } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';

// The error toasts import the app's i18n setup, which needs initReactI18next.
vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (k: string) => k }), initReactI18next: { type: '3rdParty', init: () => undefined } }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => false }));
vi.mock('@/lib/store/toast-store', () => ({ useToastStore: () => vi.fn(), toast: { success: vi.fn(), error: vi.fn() } }));
vi.mock('@/lib/api', () => ({ apiClient: { post: vi.fn() }, isProcessedError: () => false, fieldErrorsOf: () => ({}) }));
vi.mock('@/config', () => ({
  isMcpInstanceReadOnly: () => false,
  McpInheritedCallout: () => null,
  McpManageAccess: () => null,
  McpInstanceConfigExtras: () => null,
}));
vi.mock('../../../api', () => ({
  McpServersApi: { discoverOAuthMetadata: vi.fn(), getOAuthConfig: vi.fn() },
}));
vi.mock('../../../components', () => ({ McpDisabledCallout: () => null, McpDisconnectDialog: () => null, isMcpInstanceDisabled: () => false }));
vi.mock('../../../../components/workspace-right-panel', () => ({
  WorkspaceRightPanel: ({
    open,
    children,
    primaryDisabled,
  }: {
    open: boolean;
    children: React.ReactNode;
    primaryDisabled?: boolean;
  }) =>
    open ? (
      <div>
        {children}
        <button type="button" disabled={primaryDisabled}>
          save
        </button>
      </div>
    ) : null,
  useWorkspaceDrawerNestedModalHost: () => null,
}));
// Native controls so the test can read the selected transport and the offered options.
vi.mock('../../../../components', async () => ({
  // The real wrapper: the panel's fields read the mocked FormField's ids through it.
  FormFieldTextField: (await vi.importActual<typeof import('../../../../components/form-field')>('../../../../components/form-field')).FormFieldTextField,
  // The real hook and input: they only read the FormField context this mock leaves empty.
  useFormValidation: (await import('../../../../components/use-form-validation')).useFormValidation,
  LabeledTextField: (await import('../../../../components/form-field')).LabeledTextField,
  FormField: ({ label, children }: { label: string; children: React.ReactNode }) => (
    <div role="group" aria-label={label}>
      {children}
    </div>
  ),
  SelectDropdown: ({
    value,
    onChange,
    options,
  }: {
    value: string;
    onChange: (v: string) => void;
    options: { value: string; label: string }[];
  }) => (
    <select value={value} onChange={(e) => onChange(e.target.value)}>
      {options.map((o) => (
        <option key={o.value} value={o.value}>
          {o.label}
        </option>
      ))}
    </select>
  ),
  TagInput: () => null,
  ConfirmationDialog: () => null,
}));

import { McpInstanceConfigPanel } from '../mcp-instance-config-panel';
import { useMcpDeploymentStore } from '../../../hub/deployment';

const createCustom = { open: true, mode: 'create' as const, editingInstance: null, prefillTemplate: null };

function panel(customStdioAllowed: boolean) {
  return (
    <Theme>
      <McpInstanceConfigPanel
        state={createCustom}
        templates={[]}
        instances={[]}
        customStdioAllowed={customStdioAllowed}
        onOpenChange={vi.fn()}
        onSaved={vi.fn()}
      />
    </Theme>
  );
}

const field = (label: string) => within(screen.getByRole('group', { name: label }));
const transportSelect = () => field('workspace.mcpServers.form.transport').getByRole('combobox') as HTMLSelectElement;
const offeredTransports = () => Array.from(transportSelect().options).map((o) => o.value);
const textInput = (label: string) => field(label).getByRole('textbox') as HTMLInputElement;

afterEach(() => {
  cleanup();
  useMcpDeploymentStore.setState({ hub: false, stdioRunners: false });
});

describe('McpInstanceConfigPanel custom STDIO setting', () => {
  it('keeps what the admin typed when the setting arrives after the drawer opened', () => {
    const { rerender } = render(panel(false));
    expect(transportSelect().value).toBe('streamable_http');
    expect(offeredTransports()).toEqual(['streamable_http']);

    fireEvent.change(textInput('workspace.mcpServers.form.name'), { target: { value: 'Internal tools' } });
    fireEvent.change(textInput('workspace.mcpServers.form.url'), { target: { value: 'https://mcp.example.com' } });

    rerender(panel(true));

    expect(textInput('workspace.mcpServers.form.name').value).toBe('Internal tools');
    expect(textInput('workspace.mcpServers.form.url').value).toBe('https://mcp.example.com');
    expect(transportSelect().value).toBe('streamable_http');
    expect(offeredTransports()).toEqual(['stdio', 'streamable_http']);
    expect(screen.queryByText('workspace.mcpServers.stdioPolicy.unavailableHint')).toBeNull();
  });

  it('starts a new custom server on STDIO, with the warning, when the setting is on', () => {
    render(panel(true));
    expect(transportSelect().value).toBe('stdio');
    expect(screen.getByText('workspace.mcpServers.stdioPolicy.enabledWarning')).toBeTruthy();
  });

  it('keeps a STDIO form readable but unsavable if the setting turns off while it is open', () => {
    const { rerender } = render(panel(true));
    fireEvent.change(textInput('workspace.mcpServers.form.name'), { target: { value: 'Local files' } });

    rerender(panel(false));

    expect(textInput('workspace.mcpServers.form.name').value).toBe('Local files');
    expect(transportSelect().value).toBe('stdio');
    expect(offeredTransports()).toContain('stdio');
    expect(screen.getByText('workspace.mcpServers.stdioPolicy.unavailableHint')).toBeTruthy();
    expect((screen.getByText('save') as HTMLButtonElement).disabled).toBe(true);
  });
});

describe('McpInstanceConfigPanel hosts a custom STDIO server reaches', () => {
  it('asks for them only where STDIO servers run in runners', () => {
    const { rerender } = render(panel(true));
    expect(screen.queryByRole('group', { name: 'workspace.mcpServers.form.egressHosts' })).toBeNull();

    useMcpDeploymentStore.setState({ stdioRunners: true });
    rerender(panel(true));

    expect(screen.getByRole('group', { name: 'workspace.mcpServers.form.egressHosts' })).toBeTruthy();
    expect(screen.getByText('workspace.mcpServers.form.egressHostsHint')).toBeTruthy();
  });
});

describe('Okta catalog URL', () => {
  it('asks for a URL on the Okta card and keeps GitHub locked', () => {
    const okta = {
      typeId: 'okta',
      displayName: 'Okta',
      description: 'Your Okta org',
      transport: 'streamable_http' as const,
      defaultAuthMode: 'oauth' as const,
      supportedAuthModes: ['oauth' as const],
      args: [],
      requiredEnv: [],
      optionalEnv: [],
      defaultScopes: [],
      supportsDcr: false,
      urlEditable: true,
      requireOauthClient: true,
      authHint: { label: 'Okta OAuth', helpText: 'Paste your org MCP URL.' },
      tags: [],
    };
    render(
      <Theme>
        <McpInstanceConfigPanel
          state={{ open: true, mode: 'create', editingInstance: null, prefillTemplate: okta }}
          templates={[okta]}
          instances={[]}
          customStdioAllowed={false}
          onOpenChange={vi.fn()}
          onSaved={vi.fn()}
        />
      </Theme>
    );

    expect(textInput('workspace.mcpServers.form.url')).toBeTruthy();
    expect(screen.getByText('Paste your org MCP URL.')).toBeTruthy();
    expect(screen.queryByRole('group', { name: 'workspace.mcpServers.form.transport' })).toBeNull();
    expect(screen.queryByRole('group', { name: 'workspace.mcpServers.form.scopes' })).toBeNull();
  });
});
