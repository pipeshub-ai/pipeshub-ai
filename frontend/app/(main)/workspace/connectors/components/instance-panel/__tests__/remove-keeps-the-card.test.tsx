/**
 * A removal the server accepted keeps the card, marked DELETING, so it can follow the removal until the connector is
 * gone; the toast says it started, not that it is done.
 */
import React from 'react';
import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';
import { act, cleanup, fireEvent, screen, waitFor } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';

const deleteConnectorInstance = vi.fn();
vi.mock('@/config', async () => ({
  PermissionLockIcon: () => null,
  useUserPermission: () => true,
  // lib/utils/jwt reads the signed-in account through @/config.
  useAuthStore: (await import('@/lib/store/auth-store')).useAuthStore,
}));
vi.mock('next/navigation', () => ({ usePathname: () => '/workspace/connectors/team' }));
vi.mock('../../../api', () => ({
  ConnectorsApi: { deleteConnectorInstance: (...a: unknown[]) => deleteConnectorInstance(...a) },
}));
vi.mock('../../../utils/fetch-instance-stats', () => ({ fetchInstanceStats: vi.fn().mockResolvedValue(undefined) }));
vi.mock('../../../utils/electron-local-sync', () => ({ removeElectronLocalSync: vi.fn().mockResolvedValue(undefined) }));
vi.mock('../overview-tab', () => ({ OverviewTab: () => null }));
vi.mock('../settings-tab', () => ({
  SettingsTab: ({ onRequestRemoveConnector }: { onRequestRemoveConnector?: () => void }) => (
    <button onClick={onRequestRemoveConnector}>request remove</button>
  ),
}));

import { InstanceManagementPanel } from '..';
import { useConnectorsStore } from '../../../store';
import { useToastStore } from '@/lib/store/toast-store';
import { useAuthStore } from '@/lib/store/auth-store';
import { removalStarted } from '../../instance-card/deletion-progress';
import { installDomShims, makeInstance, renderInTheme } from '../../../__tests__/fixtures';

beforeEach(() => {
  installDomShims();
  useAuthStore.setState({ accessToken: `h.${btoa(JSON.stringify({ userId: 'u1' })).replace(/=+$/, '')}.s`, user: null });
  useToastStore.setState({ toasts: [] });
});
afterEach(() => {
  cleanup();
  act(() => useConnectorsStore.setState({ isInstancePanelOpen: false, selectedInstance: null, deletedInstanceIds: [] } as never));
});

describe('InstanceManagementPanel: remove', () => {
  it('keeps the card as DELETING after the server accepts the removal', async () => {
    const instance = makeInstance({ _key: 'c1', name: 'Team Drive', isActive: false });
    deleteConnectorInstance.mockResolvedValue({ _key: 'c1', type: 'Jira', status: 'DELETING' });
    act(() => {
      useConnectorsStore.setState({
        isInstancePanelOpen: true,
        selectedInstance: instance,
        instances: [instance],
        activeConnectors: [instance],
        instancePanelTab: 'settings',
      } as never);
    });
    renderInTheme(<InstanceManagementPanel />);

    fireEvent.click(screen.getByRole('button', { name: 'request remove' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Remove connector' }));

    await waitFor(() => expect(deleteConnectorInstance).toHaveBeenCalledWith('c1'));
    await waitFor(() => expect(useConnectorsStore.getState().instances[0]?.status).toBe('DELETING'));
    const state = useConnectorsStore.getState();
    expect(state.instances).toHaveLength(1);
    expect(state.deletedInstanceIds).toEqual([]);
    expect(useToastStore.getState().toasts.map((t) => t.title)).toContain('Removing Team Drive');
    expect(removalStarted.has('c1')).toBe(true);
  });
});
