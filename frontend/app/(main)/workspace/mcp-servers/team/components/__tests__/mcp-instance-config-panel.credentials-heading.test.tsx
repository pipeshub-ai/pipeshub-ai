import React from 'react';
import { describe, it, expect, afterEach, beforeEach, vi } from 'vitest';
import { render, cleanup, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';

const api = vi.hoisted(() => ({
  discoverOAuthMetadata: vi.fn(),
  getOAuthConfig: vi.fn(),
  revealOAuthConfig: vi.fn(),
  updateInstance: vi.fn(),
  updateOAuthConfig: vi.fn(),
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (k: string) => k }),
  initReactI18next: { type: '3rdParty', init: () => undefined },
}));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => false }));
vi.mock('@/lib/store/toast-store', () => ({ useToastStore: () => vi.fn(), toast: { success: vi.fn(), error: vi.fn() } }));
vi.mock('@/lib/api', () => ({ apiClient: { get: vi.fn(), post: vi.fn() }, isProcessedError: () => false,
  fieldErrorsOf: () => ({}),
}));
vi.mock('@/config', () => ({
  isMcpInstanceReadOnly: () => false,
  McpInheritedCallout: () => null,
  McpManageAccess: () => null,
  McpInstanceConfigExtras: () => null,
}));
vi.mock('../../../api', () => ({ McpServersApi: api }));
vi.mock('../../../components', () => ({ McpDisabledCallout: () => null, McpDisconnectDialog: () => null, isMcpInstanceDisabled: () => false }));
vi.mock('../../../../components/workspace-right-panel', () => ({
  useWorkspaceDrawerNestedModalHost: () => null,
  WorkspaceRightPanel: ({ open, children }: { open: boolean; children: React.ReactNode }) =>
    open ? <div>{children}</div> : null,
}));
vi.mock('../../../../components', async () => ({
  useFormValidation: (await import('../../../../components/use-form-validation')).useFormValidation,
  LabeledTextField: (await import('../../../../components/form-field')).LabeledTextField,
  FormFieldTextField: (await import('../../../../components/form-field')).FormFieldTextField,
  FormField: ({ label, children }: { label: string; children: React.ReactNode }) => (
    <div role="group" aria-label={label}>
      {children}
    </div>
  ),
  SelectDropdown: () => null,
  TagInput: () => null,
  ConfirmationDialog: () => null,
}));

import { McpInstanceConfigPanel } from '../mcp-instance-config-panel';

type PanelProps = React.ComponentProps<typeof McpInstanceConfigPanel>;
type Template = NonNullable<PanelProps['state']['prefillTemplate']>;

const HEADING_OPTIONAL = 'workspace.mcpServers.form.credentialsHeading';
const HEADING_REQUIRED = 'workspace.mcpServers.form.credentialsHeadingRequired';
const HINT_REQUIRED = 'workspace.mcpServers.form.credentialsHintRequired';

function template(overrides: Partial<Template>): Template {
  return {
    typeId: 'vendor',
    displayName: 'Vendor',
    description: '',
    transport: 'streamable_http',
    defaultAuthMode: 'oauth',
    supportedAuthModes: ['oauth'],
    args: [],
    requiredEnv: [],
    optionalEnv: [],
    defaultUrl: 'https://mcp.vendor.example/mcp',
    defaultScopes: [],
    supportsDcr: true,
    ...overrides,
  } as Template;
}

function renderCreate(prefillTemplate: Template) {
  const props = {
    state: { open: true, mode: 'create', editingInstance: null, prefillTemplate },
    templates: [prefillTemplate],
    instances: [],
    customStdioAllowed: true,
    onOpenChange: vi.fn(),
    onSaved: vi.fn(),
    onRequestDelete: vi.fn(),
    busyInstanceId: null,
    onAuthenticate: vi.fn(),
    onReauthenticate: vi.fn(),
    onDisconnect: vi.fn(),
  } as PanelProps;
  render(
    <Theme>
      <McpInstanceConfigPanel {...props} />
    </Theme>,
  );
}

beforeEach(() => {
  api.discoverOAuthMetadata.mockResolvedValue({});
  api.getOAuthConfig.mockResolvedValue({ configured: false });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('McpInstanceConfigPanel credentials heading', () => {
  it('does not call the credentials optional when the template always needs an OAuth client', async () => {
    renderCreate(template({ requireOauthClient: true, supportsDcr: false }));

    expect(await screen.findByText(HEADING_REQUIRED)).toBeTruthy();
    expect(screen.getByText(HINT_REQUIRED)).toBeTruthy();
    expect(screen.queryByText(HEADING_OPTIONAL)).toBeNull();
  });

  it('does not call the credentials optional when the provider cannot register a client itself', async () => {
    renderCreate(template({ supportsDcr: false }));

    expect(await screen.findByText(HEADING_REQUIRED)).toBeTruthy();
    expect(screen.queryByText(HEADING_OPTIONAL)).toBeNull();
  });

  it('keeps the optional heading when an API token can be added later', async () => {
    renderCreate(template({ defaultAuthMode: 'api_token', supportedAuthModes: ['api_token'] }));

    expect(await screen.findByText(HEADING_OPTIONAL)).toBeTruthy();
    expect(screen.queryByText(HEADING_REQUIRED)).toBeNull();
  });
});
