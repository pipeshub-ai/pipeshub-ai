/**
 * Saving what an off connector's records do keeps the section mounted, so a keyboard user's focus stays on the option
 * they chose.
 */
import React from 'react';
import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';
import { act, cleanup, fireEvent, screen, waitFor } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';

const update = vi.fn();
vi.mock('../../../api', () => ({
  ConnectorsApi: { updateRecordsWhenOff: (...a: unknown[]) => update(...a) },
}));

import { SettingsTab } from '../settings-tab';
import { useConnectorsStore } from '../../../store';
import { installDomShims, renderInTheme, makeInstance, signInAs, signOut } from '../../../__tests__/fixtures';

// As the instance panel renders it: the connector comes from the store, which a save patches.
function FromStore() {
  const instance = useConnectorsStore((s) => s.selectedInstance);
  return instance ? <SettingsTab instance={instance} /> : null;
}

beforeEach(() => {
  installDomShims();
  signInAs('admin');
  update.mockReset();
});
afterEach(() => {
  cleanup();
  signOut();
  act(() => useConnectorsStore.setState({ selectedInstance: null, instances: [], activeConnectors: [] } as never));
});

describe('SettingsTab: what an off connector records do', () => {
  it('keeps focus on the chosen option after the save', async () => {
    const instance = makeInstance({ _key: 'c1', scope: 'team', recordsWhenOff: 'keep' });
    act(() => useConnectorsStore.setState({ instances: [instance], selectedInstance: instance } as never));
    update.mockResolvedValue({ success: true });
    renderInTheme(<FromStore />);

    const hide = screen.getByRole('radio', { name: /Hide records/ });
    hide.focus();
    fireEvent.click(hide);

    await waitFor(() => expect(useConnectorsStore.getState().selectedInstance?.recordsWhenOff).toBe('hide'));
    await waitFor(() => expect(screen.getByRole('radio', { name: /Hide records/ }).getAttribute('data-state')).toBe('checked'));
    expect(document.activeElement).toBe(hide);
    expect(hide.isConnected).toBe(true);
  });
});
