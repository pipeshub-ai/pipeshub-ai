/** With the Labs switch off the connectors page shows only the custom sources that exist; with it on, a card like any other connector's. */
import React from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, screen, within } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { source } from './fixtures';

const api = vi.hoisted(() => ({ getRegistryConnectors: vi.fn(), getActiveConnectors: vi.fn() }));
vi.mock('../../../api', () => ({ ConnectorsApi: api }));
const nav = vi.hoisted(() => ({ push: vi.fn(), replace: vi.fn(), params: new URLSearchParams() }));
vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: nav.push, replace: nav.replace }),
  useSearchParams: () => nav.params,
}));
vi.mock('@/app/components/ui/service-gate', () => ({
  ServiceGate: ({ children }: { children: React.ReactNode }) => <>{children}</>,
}));
vi.mock('../../connector-panel', () => ({ ConnectorPanel: () => null }));
vi.mock('../../instance-panel', () => ({ InstanceManagementPanel: () => null }));
vi.mock('../../../demo-data/components', () => ({ DemoDataRemovalNotice: () => null }));
vi.mock('@/config', () => ({
  PermissionLockIcon: () => null,
  EnterpriseFeatureNotice: () => null,
  useUserPermission: () => true,
  TEAM_CONNECTOR_VISIBILITY_WARNINGS: {},
}));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/app/components/ui/ConnectorIcon', () => ({ ConnectorIcon: () => null }));
vi.mock('@/lib/hooks/use-user-directory-entry', () => ({ useUserDirectoryEntry: () => null }));
vi.mock('../custom-source-page', async (original) => ({
  ...(await original<typeof import('../custom-source-page')>()),
  CustomSourcePage: ({ enabled, switchKnown }: { enabled: boolean; switchKnown: boolean }) => (
    <div data-testid="custom-source-page" data-enabled={String(enabled)} data-known={String(switchKnown)} />
  ),
}));

import TeamConnectorsPage from '../../../team/connectorsTeamPage';
import { useConnectorsStore } from '../../../store';
import { clearSessionCache } from '@/lib/api/session-cache';
import { useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import { installDomShims, makeConnector, renderInTheme, signInAs } from '../../../__tests__/fixtures';

const flags = (value: Record<string, boolean> | null, readFailed = false) =>
  useFeatureFlagsStore.setState({ flags: value, readFailed });

beforeEach(() => {
  installDomShims();
  clearSessionCache();
  useConnectorsStore.getState().reset();
  signInAs('admin');
  nav.push.mockReset();
  nav.replace.mockReset();
  nav.params = new URLSearchParams();
  api.getRegistryConnectors.mockReset().mockResolvedValue({ connectors: [makeConnector()] });
  api.getActiveConnectors.mockReset().mockResolvedValue({ connectors: [source()] });
});

const onDeepLink = () => {
  nav.params = new URLSearchParams('connectorType=Custom+Source&sourceId=src-1');
  return renderInTheme(<TeamConnectorsPage />);
};

describe('Team connectors page: custom sources switched off, none exist', () => {
  beforeEach(() => api.getActiveConnectors.mockResolvedValue({ connectors: [] }));

  it('has no card', async () => {
    flags({});
    renderInTheme(<TeamConnectorsPage />);
    expect(await screen.findByTestId('connector-card-Jira')).toBeTruthy();
    expect(screen.queryByTestId('connector-card-Custom Source')).toBeNull();
  });
});

describe('Team connectors page: custom sources switched off, some exist', () => {
  it('keeps the way to them, with nothing that adds one', async () => {
    flags({ ENABLE_CUSTOM_SOURCES: false });
    renderInTheme(<TeamConnectorsPage />);
    const card = await screen.findByTestId('connector-card-Custom Source');
    expect(within(card).queryByTestId('connector-add-instance')).toBeNull();
    // A button, so that the keyboard gets there as well.
    fireEvent.click(within(card).getByRole('button', { name: 'Custom sources: 1 active instance' }));
    expect(nav.push).toHaveBeenCalledExactlyOnceWith('/workspace/connectors/team/?connectorType=Custom%20Source');
  });

  it('tells their page that the switch is off', async () => {
    flags({ ENABLE_CUSTOM_SOURCES: false });
    onDeepLink();
    expect((await screen.findByTestId('custom-source-page')).dataset.enabled).toBe('false');
  });

  it('shows nothing of them while the switch is not loaded', () => {
    flags(null);
    onDeepLink();
    expect(screen.queryByTestId('custom-source-page')).toBeNull();
    expect(screen.queryByTestId('connector-card-Jira')).toBeNull();
    expect(nav.replace).not.toHaveBeenCalled();
  });

  it('treats a switch that could not be read as off', async () => {
    flags({}, true);
    onDeepLink();
    const page = await screen.findByTestId('custom-source-page');
    expect([page.dataset.enabled, page.dataset.known]).toEqual(['false', 'false']);
  });
});

describe('Team connectors page: custom sources switched on', () => {
  beforeEach(() => flags({ ENABLE_CUSTOM_SOURCES: true }));

  describe('before a first source exists', () => {
    beforeEach(() => {
      api.getActiveConnectors.mockResolvedValue({ connectors: [] });
      api.getRegistryConnectors.mockResolvedValue({
        connectors: [makeConnector(), makeConnector({ type: 'Custom Source', name: 'Custom Source' })],
      });
    });

    it('has a card that opens the form for a new source', async () => {
      renderInTheme(<TeamConnectorsPage />);
      const card = await screen.findByTestId('connector-card-Custom Source');
      expect(card.textContent).toContain('Custom sources');
      fireEvent.click(within(card).getByRole('button'));
      expect(await screen.findByRole('dialog', { name: 'New custom source' })).toBeTruthy();
    });

    it('leads to the page that says so when the switch could not be read here', async () => {
      flags({}, true);
      renderInTheme(<TeamConnectorsPage />);
      fireEvent.click(within(await screen.findByTestId('connector-card-Custom Source')).getByRole('button'));
      expect(nav.push).toHaveBeenCalledWith('/workspace/connectors/team/?connectorType=Custom+Source');
      expect(screen.queryByRole('dialog')).toBeNull();
    });
  });

  it('names the card after the type, with a way to add another', async () => {
    renderInTheme(<TeamConnectorsPage />);
    const card = await screen.findByTestId('connector-card-Custom Source');
    expect(card.textContent).toContain('Custom sources');
    expect(within(card).getByTestId('connector-add-instance')).toBeTruthy();
  });

  it('shows their own page for their link', async () => {
    onDeepLink();
    expect((await screen.findByTestId('custom-source-page')).dataset.enabled).toBe('true');
    expect(nav.replace).not.toHaveBeenCalled();
  });
});
