/**
 * The change-password and change-email dialogs show a refusal themselves, so
 * their calls are quiet: the dialog must say what the server said, and the
 * email dialog must stay open to say it. The backend is faked at the axios
 * adapter, so each failure is the `ProcessedError` the real `apiClient` rejects with.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, renderHook } from '@testing-library/react';
import { installMemoryStorage, jwtExpiringIn } from '@/lib/api/__tests__/sse-response';

installMemoryStorage();

vi.mock('@/config', async () => {
  const auth = await vi.importActual<typeof import('@/lib/store/auth-store')>('@/lib/store/auth-store');
  return { useAuthStore: auth.useAuthStore, logoutAndRedirect: vi.fn() };
});
vi.mock('react-i18next', async (importOriginal) => ({
  ...(await importOriginal<typeof import('react-i18next')>()),
  useTranslation: () => ({
    t: (key: string, opts?: Record<string, unknown>) => (opts?.email ? `${key}:${String(opts.email)}` : key),
  }),
}));

const { useAuthStore } = await import('@/lib/store/auth-store');
const { fakeApi } = await import('@/lib/api/__tests__/fake-api');
const { useToastStore } = await import('@/lib/store/toast-store');
const { useChangePassword } = await import('../use-change-password');
const { useChangeEmail } = await import('../use-change-email');

const refusal = (status: number, message: string) => ({
  status,
  data: { error: { code: 'HTTP_BAD_REQUEST', message, requestId: 'req-8' } },
});

beforeEach(() => {
  useToastStore.getState().clearAll();
  useAuthStore.setState({ accessToken: jwtExpiringIn(3600, { userId: 'user-1', orgId: 'o1' }) });
});
afterEach(() => cleanup());

describe('useChangePassword', () => {
  function setup() {
    const onOpenChange = vi.fn();
    const onSuccess = vi.fn();
    const view = renderHook(() => useChangePassword({ onOpenChange, onSuccess }));
    act(() =>
      view.result.current.setForm({
        currentPassword: 'wrong-Passw0rd!',
        newPassword: 'New-Passw0rd!',
        confirmPassword: 'New-Passw0rd!',
      })
    );
    return { ...view, onOpenChange, onSuccess };
  }

  it('says the current password is wrong, in one place: the dialog, not also a toast', async () => {
    fakeApi({ 'POST /api/v1/userAccount/password/reset': refusal(400, 'Current password is incorrect.') });
    const { result, onOpenChange } = setup();

    await act(async () => {
      await result.current.handleSave();
    });

    expect(result.current.view).toBe('error');
    expect(result.current.apiErrorMessage).toBe('Current password is incorrect. Reference: req-8');
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(useToastStore.getState().toasts).toEqual([]);
  });

  it('keeps the generic sentence when the server words are technical', async () => {
    fakeApi({ 'POST /api/v1/userAccount/password/reset': refusal(400, 'TypeError: hash is undefined') });
    const { result } = setup();

    await act(async () => {
      await result.current.handleSave();
    });

    expect(result.current.apiErrorMessage).toMatch(/changePassword\.defaultError\. Reference: req-8$/);
    expect(result.current.apiErrorMessage).not.toMatch(/TypeError/);
  });

  it('says nothing when the request was cancelled', async () => {
    const { CanceledError } = await import('axios');
    fakeApi({
      'POST /api/v1/userAccount/password/reset': () => {
        throw new CanceledError();
      },
    });
    const { result } = setup();

    await act(async () => {
      await result.current.handleSave();
    });

    expect(result.current.view).not.toBe('error');
    expect(result.current.apiErrorMessage).toBeFalsy();
  });
});

describe('useChangeEmail', () => {
  async function confirmStep() {
    const onOpenChange = vi.fn();
    const onSuccess = vi.fn();
    const view = renderHook(() => useChangeEmail({ userId: 'user-1', onOpenChange, onSuccess }));
    act(() => view.result.current.setNewEmail('new@lab.test'));
    vi.useFakeTimers();
    const validating = act(async () => {
      await view.result.current.handleValidateEmail();
    });
    await vi.advanceTimersByTimeAsync(600);
    await validating;
    vi.useRealTimers();
    expect(view.result.current.view).toBe('valid');
    return { ...view, onOpenChange, onSuccess };
  }

  it('keeps the dialog open with the reason when the server refuses the change', async () => {
    fakeApi({ 'PUT /api/v1/users/user-1': refusal(409, 'That email address is already in use') });
    const { result, onOpenChange, onSuccess } = await confirmStep();

    await act(async () => {
      await result.current.handleSendVerification();
    });

    expect(result.current.sendError).toBe('That email address is already in use. Reference: req-8');
    expect(result.current.view).toBe('valid');
    expect(result.current.isLoading).toBe(false);
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(onSuccess).not.toHaveBeenCalled();
    expect(useToastStore.getState().toasts).toEqual([]);
  });

  it('says so when the server could not mail the link, instead of reporting it sent', async () => {
    fakeApi({
      'PUT /api/v1/users/user-1': { status: 200, data: { meta: { emailChangeMailStatus: 'failed' } } },
    });
    const { result, onOpenChange, onSuccess } = await confirmStep();

    await act(async () => {
      await result.current.handleSendVerification();
    });

    expect(result.current.sendError).toBe('workspace.profile.changeEmail.mailFailed:new@lab.test');
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(onSuccess).not.toHaveBeenCalled();
  });

  it('closes and reports success when the link was sent', async () => {
    fakeApi({ 'PUT /api/v1/users/user-1': { status: 200, data: { meta: { emailChangeMailStatus: 'sent' } } } });
    const { result, onOpenChange, onSuccess } = await confirmStep();

    await act(async () => {
      await result.current.handleSendVerification();
    });

    expect(onSuccess).toHaveBeenCalledTimes(1);
    expect(onOpenChange).toHaveBeenCalledWith(false);
    expect(result.current.sendError).toBeUndefined();
  });
});
