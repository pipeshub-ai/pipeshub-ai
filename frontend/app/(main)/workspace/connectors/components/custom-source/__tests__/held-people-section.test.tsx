import React from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, screen, waitFor, within } from '@testing-library/react';
import { refused, renderWithCache } from './fixtures';
import { useToastStore } from '@/lib/store/toast-store';

const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), delete: vi.fn() }));
vi.mock('@/lib/api', () => ({ apiClient: http }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));

import { HeldPeopleSection } from '../held-people-section';

const held = {
  data: {
    heldEmails: [
      { email: 'dana@example.com', released: true, seen: 'account-7' },
      { email: 'omar@example.com', released: false, seen: 'account-8' },
    ],
    nextCursor: null,
    hasMore: false,
  },
};

beforeEach(() => {
  http.get.mockReset().mockResolvedValue(held);
  http.post.mockReset();
  useToastStore.setState({ toasts: [] });
});

const confirmDana = () => screen.findByRole('button', { name: 'Confirm dana@example.com' });

describe('HeldPeopleSection', () => {
  it('offers Confirm only for an address that was used before', async () => {
    renderWithCache(<HeldPeopleSection sourceId="src-1" />);
    expect(await confirmDana()).toBeTruthy();
    expect(screen.getByText('Needs confirmation')).toBeTruthy();
    expect(screen.getByText('Waiting to join')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Confirm omar@example.com' })).toBeNull();
  });

  it('asks first, then confirms that address', async () => {
    http.post.mockResolvedValue({ data: { email: 'dana@example.com', result: 'applied' } });
    renderWithCache(<HeldPeopleSection sourceId="src-1" />);

    fireEvent.click(await confirmDana());
    const ask = await screen.findByRole('alertdialog');
    expect(ask.textContent).toContain("You can't undo this.");
    expect(ask.textContent).toContain('the source is asked to send it again');
    // The message is what describes the dialog, and an address in it may break anywhere.
    const message = document.getElementById(ask.getAttribute('aria-describedby') ?? '');
    expect(message?.textContent).toContain('dana@example.com');
    expect(message?.style.overflowWrap).toBe('anywhere');
    expect(http.post).not.toHaveBeenCalled();
    fireEvent.click(within(ask).getByRole('button', { name: 'Confirm' }));

    await waitFor(() =>
      expect(useToastStore.getState().toasts.map((t) => t.title)).toContain('dana@example.com confirmed'),
    );
    expect(http.post).toHaveBeenCalledWith(
      '/api/v1/connectors/src-1/ingest-admin/held-emails/confirm',
      { email: 'dana@example.com', seen: 'account-7' },
      { suppressErrorToast: true },
    );
  });

  it('says when nobody waits', async () => {
    http.get.mockResolvedValue({ data: { heldEmails: [], nextCursor: null, hasMore: false } });
    renderWithCache(<HeldPeopleSection sourceId="src-1" />);
    expect(await screen.findByText('No addresses are waiting.')).toBeTruthy();
  });
});
