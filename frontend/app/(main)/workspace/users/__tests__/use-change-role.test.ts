import { beforeEach, describe, expect, it, vi } from 'vitest';
import { renderHook } from '@testing-library/react';
import type { TFunction } from 'i18next';
import testI18n from '@/lib/__tests__/test-i18n';
import de from '@/lib/i18n/locales/de-DE.json';

const updateUser = vi.hoisted(() => vi.fn());
vi.mock('../../profile/api', () => ({ ProfileApi: { updateUser } }));

import { AxiosError, AxiosHeaders } from 'axios';
import { processError } from '@/lib/api/api-error';
import { useChangeRole } from '../use-change-role';
import type { User } from '../types';

// The English strings a user reads; `setup(german)` reads the German ones.
testI18n.addResourceBundle('de-DE', 'translation', de);
const t = testI18n.getFixedT('en-US') as unknown as TFunction;
const tDe = testI18n.getFixedT('de-DE') as unknown as TFunction;

const user = { userId: 'u1', name: 'Dave', email: 'dave@lab.test', role: 'Member' } as unknown as User;

function setup(translate: TFunction = t) {
  const addToast = vi.fn();
  const onChanged = vi.fn();
  const { result } = renderHook(() => useChangeRole({ addToast, t: translate, onChanged }));
  return { change: result.current, addToast, onChanged };
}

beforeEach(() => {
  updateUser.mockReset();
  updateUser.mockResolvedValue(undefined);
});

describe('useChangeRole', () => {
  it('changes the role and offers Undo in the success toast', async () => {
    const { change, addToast, onChanged } = setup();

    await change(user, 'Admin');

    expect(updateUser).toHaveBeenCalledWith('u1', { role: 'admin' }, { suppressErrorToast: true });
    const toast = addToast.mock.calls[0][0];
    expect(toast).toMatchObject({ variant: 'success', title: 'Role updated', action: { label: 'Undo' } });
    expect(onChanged).toHaveBeenCalledTimes(1);
  });

  it('puts the previous role back through the same call when Undo is pressed', async () => {
    const { change, addToast, onChanged } = setup();
    await change(user, 'Admin');
    updateUser.mockClear();

    addToast.mock.calls[0][0].action.onClick();

    await vi.waitFor(() => expect(addToast).toHaveBeenCalledTimes(2));
    expect(updateUser).toHaveBeenCalledWith('u1', { role: 'member' }, { suppressErrorToast: true });
    expect(addToast.mock.calls[1][0]).toMatchObject({ variant: 'success', title: 'Role restored' });
    expect(onChanged).toHaveBeenCalledTimes(2);
  });

  it('restores an admin to admin, not to member', async () => {
    const { change, addToast } = setup();
    await change({ ...user, role: 'Admin' } as User, 'Member');
    updateUser.mockClear();

    addToast.mock.calls[0][0].action.onClick();

    await vi.waitFor(() => expect(updateUser).toHaveBeenCalled());
    expect(updateUser).toHaveBeenCalledWith('u1', { role: 'admin' }, { suppressErrorToast: true });
  });

  it('says so when Undo fails, and keeps the list fresh', async () => {
    const { change, addToast, onChanged } = setup();
    await change(user, 'Admin');
    updateUser.mockRejectedValueOnce(new Error('nope'));

    addToast.mock.calls[0][0].action.onClick();

    await vi.waitFor(() => expect(addToast).toHaveBeenCalledTimes(2));
    expect(addToast.mock.calls[1][0]).toMatchObject({ variant: 'error', title: 'Could not restore the role' });
    expect(onChanged).toHaveBeenCalledTimes(2);
  });

  it('does nothing when the role is unchanged, and offers no Undo for a failed change', async () => {
    const { change, addToast } = setup();
    await change(user, 'Member');
    expect(updateUser).not.toHaveBeenCalled();

    updateUser.mockRejectedValueOnce(new Error('boom'));
    await expect(change(user, 'Admin')).rejects.toThrow('boom');
    expect(addToast.mock.calls[0][0]).toMatchObject({ variant: 'error' });
    expect(addToast.mock.calls[0][0].action).toBeUndefined();
  });

  it('says why Undo failed, and what role the person is left with', async () => {
    const { change, addToast } = setup();
    await change(user, 'Admin');
    updateUser.mockRejectedValueOnce(refusal('An organization must keep at least one admin'));

    addToast.mock.calls[0][0].action.onClick();

    await vi.waitFor(() => expect(addToast).toHaveBeenCalledTimes(2));
    expect(addToast.mock.calls[1][0]).toMatchObject({
      variant: 'error',
      title: 'Could not restore the role',
      description:
        'An organization must keep at least one admin. Dave is still Admin. Change the role again to put it back. Reference: req-9',
    });
  });

  it('labels the Undo failure reference in the reader\'s language, and leaves it out with no request id', async () => {
    const { change, addToast } = setup(tDe);
    await change(user, 'Admin');
    updateUser.mockRejectedValueOnce(refusal('An organization must keep at least one admin'));
    addToast.mock.calls[0][0].action.onClick();
    await vi.waitFor(() => expect(addToast).toHaveBeenCalledTimes(2));
    expect(addToast.mock.calls[1][0].description).toMatch(/ Referenz: req-9$/);
    expect(addToast.mock.calls[1][0].description).not.toMatch(/Reference/);

    updateUser.mockRejectedValueOnce(refusal('An organization must keep at least one admin', null));
    addToast.mock.calls[0][0].action.onClick();
    await vi.waitFor(() => expect(addToast).toHaveBeenCalledTimes(3));
    expect(addToast.mock.calls[2][0].description).not.toMatch(/Referenz|req-/);
  });

  it("shows the server's reason for a failed change, but never technical text", async () => {
    const { change, addToast } = setup();

    updateUser.mockRejectedValueOnce(refusal('You cannot change your own role'));
    await expect(change(user, 'Admin')).rejects.toBeTruthy();
    expect(addToast.mock.calls[0][0]).toMatchObject({
      variant: 'error',
      description: 'You cannot change your own role. Reference: req-9',
    });

    updateUser.mockRejectedValueOnce(refusal('TypeError: Cannot read properties of undefined'));
    await expect(change(user, 'Admin')).rejects.toBeTruthy();
    expect(addToast.mock.calls[1][0].description).not.toMatch(/TypeError/);
  });
});

function refusal(message: string, requestId: string | null = 'req-9') {
  const error = new AxiosError('Request failed with status code 400');
  error.response = {
    status: 400,
    statusText: '',
    data: { error: { code: 'HTTP_BAD_REQUEST', message, ...(requestId ? { requestId } : {}) } },
    headers: new AxiosHeaders(),
    config: { headers: new AxiosHeaders() },
  } as never;
  return processError(error as AxiosError<never>);
}
