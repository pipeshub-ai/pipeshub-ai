import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';
import { ConfigSuccessDialog } from '../config-success-dialog';
import { useConnectorsStore } from '../../store';

afterEach(() => {
  cleanup();
  useConnectorsStore.setState({ autoStartingId: null, newlyConfiguredConnectorId: null });
});

function renderDialog(props: Partial<React.ComponentProps<typeof ConfigSuccessDialog>> = {}) {
  const onDoLater = vi.fn();
  const onStartSyncing = vi.fn();
  render(
    <Theme>
      <ConfigSuccessDialog open connectorName="Drive" onStartSyncing={onStartSyncing} onDoLater={onDoLater} {...props} />
    </Theme>,
  );
  return { onDoLater, onStartSyncing };
}

describe('ConfigSuccessDialog', () => {
  it('is a dialog named by its title', () => {
    renderDialog();
    expect(screen.getByRole('dialog', { name: 'Instance is configured and ready to sync!' })).toBeTruthy();
  });

  it('shows extra content above the buttons', () => {
    renderDialog({ children: <p>Before you start</p> });
    const extra = screen.getByText('Before you start');
    const start = screen.getByRole('button', { name: 'Start syncing now' });
    expect(extra.compareDocumentPosition(start) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it('starts by itself, once and unseen, for a connector the save had switched off', () => {
    useConnectorsStore.setState({ autoStartingId: 'a', newlyConfiguredConnectorId: 'a' });
    const { onStartSyncing } = renderDialog();
    expect(onStartSyncing).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole('dialog')).toBeNull();

    // Another connector, off before, is saved while the first one starts.
    act(() => useConnectorsStore.setState({ autoStartingId: null, newlyConfiguredConnectorId: 'b' }));
    expect(screen.getByRole('dialog')).toBeTruthy();
    expect(onStartSyncing).toHaveBeenCalledTimes(1);
  });

  it('also starts a second connector that is saved while the first one starts', () => {
    useConnectorsStore.setState({ autoStartingId: 'a', newlyConfiguredConnectorId: 'a' });
    const { onStartSyncing } = renderDialog();
    act(() => useConnectorsStore.setState({ autoStartingId: 'b', newlyConfiguredConnectorId: 'b' }));
    expect(onStartSyncing).toHaveBeenCalledTimes(2);
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('shows itself with the reason when the start it made by itself fails', () => {
    useConnectorsStore.setState({ autoStartingId: 'a', newlyConfiguredConnectorId: 'a' });
    renderDialog({ error: 'Could not reach Drive.' });
    expect(screen.getByRole('alert').textContent).toBe('Could not reach Drive.');
    expect(screen.getByRole('button', { name: 'Start syncing now' })).toBeTruthy();
  });

  it('treats Escape as doing it later', () => {
    const { onDoLater, onStartSyncing } = renderDialog();
    fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape' });
    expect(onDoLater).toHaveBeenCalledTimes(1);
    expect(onStartSyncing).not.toHaveBeenCalled();
  });

  it('gives focus to the page heading when it closes', async () => {
    function Page() {
      const [open, setOpen] = React.useState(true);
      return (
        <Theme>
          <h1>Web</h1>
          <ConfigSuccessDialog open={open} connectorName="Drive" onStartSyncing={() => {}} onDoLater={() => setOpen(false)} />
        </Theme>
      );
    }
    render(<Page />);
    fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    await waitFor(() => expect(document.activeElement).toBe(screen.getByRole('heading', { name: 'Web' })));
  });

  it('says why the last start failed and keeps the start button to try again', () => {
    const { onStartSyncing } = renderDialog({ error: 'Check the server address.' });
    expect(screen.getByRole('alert').textContent).toBe('Check the server address.');
    fireEvent.click(screen.getByRole('button', { name: 'Start syncing now' }));
    expect(onStartSyncing).toHaveBeenCalledTimes(1);
  });

  it('shows no alert without an error', () => {
    renderDialog();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('renders nothing while closed', () => {
    renderDialog({ open: false });
    expect(screen.queryByRole('dialog')).toBeNull();
  });
});

describe('ConfigSuccessDialog: while the sync is starting', () => {
  it('shows the start button as busy', () => {
    const { onStartSyncing } = renderDialog({ isStarting: true });
    const start = screen.getByRole('button', { name: /Start syncing now/ });
    expect(start.hasAttribute('disabled')).toBe(true);
    fireEvent.click(start);
    expect(onStartSyncing).not.toHaveBeenCalled();
  });

  it('can still be closed with "I\'ll do it later"', () => {
    const { onDoLater } = renderDialog({ isStarting: true });
    fireEvent.click(screen.getByRole('button', { name: "I'll do it later" }));
    expect(onDoLater).toHaveBeenCalledTimes(1);
  });

  it('can still be closed with Escape', () => {
    const { onDoLater } = renderDialog({ isStarting: true });
    fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape' });
    expect(onDoLater).toHaveBeenCalledTimes(1);
  });
});
