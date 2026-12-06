/**
 * A card whose connector is being removed says so in its header, and every action on it is off with the reason
 * announced; any other card keeps its actions.
 */
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';

const rename = vi.fn();
vi.mock('../../api', () => ({
  ConnectorsApi: {
    getDeletionStatus: () => new Promise(() => {}),
    updateConnectorInstanceName: (...a: unknown[]) => rename(...a),
  },
}));
vi.mock('@/config', async () => ({
  PermissionLockIcon: () => <span data-testid="permission-lock" />,
  useUserPermission: () => true,
  useAuthStore: (await import('@/lib/store/auth-store')).useAuthStore,
}));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/app/components/ui/ConnectorIcon', () => ({
  ConnectorIcon: ({ type }: { type: string }) => <span data-testid="connector-logo">{type}</span>,
}));
vi.mock('@/lib/hooks/use-user-directory-entry', () => ({ useUserDirectoryEntry: () => null }));

import { InstanceCard } from '../instance-card';
import { useConnectorsStore } from '../../store';
import { installDomShims, makeInstance, renderInTheme } from '../../__tests__/fixtures';

const REASON = 'This connector is being removed.';

function renderCard(status: string | null) {
  const handlers = { onRefresh: vi.fn(), onChevronClick: vi.fn(), onToggleSyncActive: vi.fn() };
  renderInTheme(
    <InstanceCard instance={makeInstance({ _key: 'c1', name: 'Team Drive', status, isActive: true })} {...handlers} />
  );
  return handlers;
}

const button = (name: string) => screen.getByRole('button', { name }) as HTMLButtonElement;
const describedBy = (el: HTMLElement) =>
  document.getElementById(el.getAttribute('aria-describedby') ?? '')?.textContent;

beforeEach(() => {
  installDomShims();
  useConnectorsStore.getState().reset();
});
afterEach(() => cleanup());

describe('InstanceCard while its connector is being removed', () => {
  it('shows a Removing badge in the header', () => {
    renderCard('DELETING');
    expect(screen.getByText('Removing').closest('[role="status"]')).toBeTruthy();
  });

  it('turns off refresh, manage and the sync switch, each with the reason', () => {
    const handlers = renderCard('DELETING');
    for (const control of [button('Refresh instance details'), button('Manage'), screen.getByRole('switch')]) {
      expect(control.hasAttribute('disabled')).toBe(true);
      expect(describedBy(control)).toBe(REASON);
      fireEvent.click(control);
    }
    expect(handlers.onRefresh).not.toHaveBeenCalled();
    expect(handlers.onChevronClick).not.toHaveBeenCalled();
    expect(handlers.onToggleSyncActive).not.toHaveBeenCalled();
  });

  it('does not offer renaming, and says why', () => {
    renderCard('DELETING');
    const name = screen.getByText('Team Drive').parentElement as HTMLElement;
    expect(name.getAttribute('aria-disabled')).toBe('true');
    expect(name.getAttribute('title')).toBe(REASON);
    fireEvent.click(name);
    expect(screen.queryByRole('textbox')).toBeNull();
  });
});

describe('InstanceCard of a connector that is not being removed', () => {
  it('has no Removing badge and keeps every action', () => {
    const handlers = renderCard(null);
    expect(screen.queryByText('Removing')).toBeNull();
    for (const control of [button('Refresh instance details'), button('Manage'), screen.getByRole('switch')]) {
      expect(control.hasAttribute('disabled')).toBe(false);
      expect(control.getAttribute('aria-describedby')).toBeNull();
    }
    fireEvent.click(button('Manage'));
    expect(handlers.onChevronClick).toHaveBeenCalledOnce();
    fireEvent.click(screen.getByText('Team Drive'));
    expect(screen.getByRole('textbox')).toBeTruthy();
  });
});


describe('InstanceCard when the removal starts during a rename', () => {
  it('drops the open rename without saving it', () => {
    rename.mockReset();
    const instance = makeInstance({ _key: 'c1', name: 'Team Drive', status: null, isActive: true });
    const { rerender } = renderInTheme(<InstanceCard instance={instance} onChevronClick={vi.fn()} />);
    fireEvent.click(screen.getByText('Team Drive'));
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'New name' } });

    rerender(
      <Theme>
        <InstanceCard instance={{ ...instance, status: 'DELETING' }} onChevronClick={vi.fn()} />
      </Theme>
    );

    expect(screen.queryByRole('textbox')).toBeNull();
    expect(rename).not.toHaveBeenCalled();
  });
});
