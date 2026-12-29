import React from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, screen, waitFor } from '@testing-library/react';
import { refused, renderWithCache } from './fixtures';

const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), delete: vi.fn() }));
vi.mock('@/lib/api', () => ({ apiClient: http }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));

const revalidate = vi.hoisted(() => vi.fn());
vi.mock('@/lib/api/swr-cache', async (original) => ({
  ...(await original<typeof import('@/lib/api/swr-cache')>()),
  revalidateSwrNamespace: revalidate,
}));

import { CreateSourceDialog } from '../create-source-dialog';

const onCreated = vi.fn();
const onOpenChange = vi.fn();
const open = () => renderWithCache(<CreateSourceDialog open onOpenChange={onOpenChange} onCreated={onCreated} />);
const submit = () => screen.getByRole('button', { name: 'Create source' }) as HTMLButtonElement;
const type = (value: string) => fireEvent.change(screen.getByLabelText('Name'), { target: { value } });

beforeEach(() => {
  http.post.mockReset();
  onCreated.mockReset();
  onOpenChange.mockReset();
});

describe('CreateSourceDialog', () => {
  it('needs a name', () => {
    open();
    expect(submit().disabled).toBe(true);
    type('   ');
    expect(submit().disabled).toBe(true);
  });

  it('creates the source and hands its id on, without asking for a credential', async () => {
    http.post.mockResolvedValue({ data: { connector: { connectorId: 'src-9' } } });
    open();
    type('  CRM  ');
    fireEvent.click(submit());

    await waitFor(() => expect(onCreated).toHaveBeenCalledWith('src-9'));
    expect(onOpenChange).toHaveBeenCalledWith(false);
    expect(http.post).toHaveBeenCalledTimes(1);
    expect(http.post.mock.calls[0][1]).toMatchObject({ instanceName: 'CRM' });
  });

  it('reads the team list again after a failure: the source may have been made', async () => {
    revalidate.mockClear();
    http.post.mockRejectedValue(refused(500));
    open();
    type('CRM');
    fireEvent.click(submit());
    await screen.findByRole('alert');
    expect(revalidate).toHaveBeenCalledWith('connectors/team-lists');
  });

  it("shows the server's reason and stays open", async () => {
    http.post.mockRejectedValue({ ...refused(400, undefined, 'That name is already in use.'), type: 'VALIDATION_ERROR' });
    open();
    type('CRM');
    fireEvent.click(submit());

    expect((await screen.findByRole('alert')).textContent).toBe('That name is already in use.');
    expect(onCreated).not.toHaveBeenCalled();
    expect(onOpenChange).not.toHaveBeenCalled();
  });

  it('shows its own words for an answer it cannot read, never the internal ones, and raises no second message', async () => {
    http.post.mockResolvedValue({ data: { connector: {} } });
    open();
    type('CRM');
    fireEvent.click(submit());

    expect((await screen.findByRole('alert')).textContent).toBe("Couldn't create the source. Try again.");
    expect(http.post.mock.calls[0][2]).toEqual({ suppressErrorToast: true });
    expect(onCreated).not.toHaveBeenCalled();
  });
});
