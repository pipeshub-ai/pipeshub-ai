import React from 'react';
import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';
import { screen, fireEvent, cleanup, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';

const update = vi.fn();
vi.mock('../../../api', () => ({
  ConnectorsApi: { updateRecordsWhenOff: (...a: unknown[]) => update(...a) },
}));

import { RecordsWhenOffSection } from '../records-when-off-section';
import { useConnectorsStore } from '../../../store';
import { installDomShims, renderInTheme, makeInstance, signInAs, signOut } from '../../../__tests__/fixtures';

const keep = () => screen.getByRole('radio', { name: /Keep records searchable/ });
const hide = () => screen.getByRole('radio', { name: /Hide records/ });

beforeEach(() => {
  installDomShims();
  signInAs('admin');
  update.mockReset();
});
afterEach(() => {
  cleanup();
  signOut();
});

describe('RecordsWhenOffSection', () => {
  it('reads a connector made before the setting as keep, and explains both choices with the 24 hour rule', () => {
    renderInTheme(<RecordsWhenOffSection instance={makeInstance({ scope: 'team', type: 'Slack' })} />);
    expect(keep().getAttribute('data-state')).toBe('checked');
    expect(hide().getAttribute('data-state')).toBe('unchecked');
    expect(screen.getByText(/stay searchable for 24 hours/)).toBeTruthy();
    expect(screen.getByText(/Sharing changes in Slack/)).toBeTruthy();
  });

  it('saves a new choice and updates the connector in the store', async () => {
    const instance = makeInstance({ scope: 'team', recordsWhenOff: 'keep' });
    useConnectorsStore.setState({ instances: [instance], selectedInstance: instance });
    update.mockResolvedValue({ success: true });
    renderInTheme(<RecordsWhenOffSection instance={instance} />);

    fireEvent.click(hide());

    await waitFor(() => expect(update).toHaveBeenCalledWith(instance._key, 'hide'));
    await waitFor(() => expect(useConnectorsStore.getState().selectedInstance?.recordsWhenOff).toBe('hide'));
    expect(useConnectorsStore.getState().instances[0].recordsWhenOff).toBe('hide');
  });

  it('updates the connector in the active list too, so a refresh of another connector keeps the saved choice', async () => {
    const instance = makeInstance({ scope: 'personal', recordsWhenOff: 'keep' });
    useConnectorsStore.setState({ instances: [instance], activeConnectors: [instance], selectedInstance: instance });
    update.mockResolvedValue({ success: true });
    renderInTheme(<RecordsWhenOffSection instance={instance} />);

    fireEvent.click(hide());

    await waitFor(() => expect(useConnectorsStore.getState().activeConnectors[0].recordsWhenOff).toBe('hide'));
  });

  it('shows a choice changed elsewhere without being mounted again', () => {
    const { rerender } = renderInTheme(
      <RecordsWhenOffSection instance={makeInstance({ scope: 'team', recordsWhenOff: 'keep' })} />,
    );
    rerender(
      <Theme>
        <RecordsWhenOffSection instance={makeInstance({ scope: 'team', recordsWhenOff: 'hide' })} />
      </Theme>,
    );
    expect(hide().getAttribute('data-state')).toBe('checked');
  });

  it('goes back to the stored choice and says so when the save fails', async () => {
    update.mockRejectedValue(new Error('down'));
    renderInTheme(<RecordsWhenOffSection instance={makeInstance({ scope: 'team', recordsWhenOff: 'hide' })} />);

    fireEvent.click(keep());

    expect(await screen.findByRole('alert')).toBeTruthy();
    expect(hide().getAttribute('data-state')).toBe('checked');
  });

  it('keeps the chosen option enabled and focused while it saves, and starts no second save meanwhile', async () => {
    let settle: (v: unknown) => void = () => {};
    update.mockReturnValue(new Promise((resolve) => { settle = resolve; }));
    renderInTheme(<RecordsWhenOffSection instance={makeInstance({ scope: 'team', recordsWhenOff: 'keep' })} />);

    hide().focus();
    fireEvent.click(hide());
    await waitFor(() => expect(update).toHaveBeenCalledTimes(1));

    expect(hide().hasAttribute('disabled')).toBe(false);
    expect(document.activeElement).toBe(hide());
    fireEvent.click(keep());
    expect(update).toHaveBeenCalledTimes(1);
    expect(hide().getAttribute('data-state')).toBe('checked');

    settle({ success: true });
    await waitFor(() => expect(screen.getByRole('radiogroup').getAttribute('aria-busy')).toBe('false'));
  });

  it('is read-only for a member on a team connector', () => {
    signInAs('member');
    renderInTheme(<RecordsWhenOffSection instance={makeInstance({ scope: 'team', recordsWhenOff: 'hide' })} />);
    expect(hide().hasAttribute('disabled')).toBe(true);
    fireEvent.click(keep());
    expect(update).not.toHaveBeenCalled();
  });
});
