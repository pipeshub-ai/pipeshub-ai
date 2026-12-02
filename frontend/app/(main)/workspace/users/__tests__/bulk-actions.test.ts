/**
 * A bulk action on users is one call per person. Each refusal keeps the
 * server's reason, and the batch is shown as one toast, not one per failure
 * (only one toast shows at a time). The backend is faked at the axios adapter,
 * so every failure here is the `ProcessedError` the real `apiClient` rejects with.
 */
import { describe, it, expect, beforeEach, vi } from 'vitest';
import type { TFunction } from 'i18next';
import { installMemoryStorage, jwtExpiringIn } from '@/lib/api/__tests__/sse-response';

installMemoryStorage();

vi.mock('@/config', async () => {
  const auth = await vi.importActual<typeof import('@/lib/store/auth-store')>('@/lib/store/auth-store');
  return { useAuthStore: auth.useAuthStore, logoutAndRedirect: vi.fn() };
});

const { useAuthStore } = await import('@/lib/store/auth-store');
const { fakeApi } = await import('@/lib/api/__tests__/fake-api');
const { useToastStore } = await import('@/lib/store/toast-store');
const { UsersApi } = await import('../api');
const { describeBulkFailures } = await import('../bulk-failures');
const { default: testI18n } = await import('@/lib/__tests__/test-i18n');

const t = testI18n.t.bind(testI18n) as unknown as TFunction;

const refusal = (message: string, requestId = 'req-1') => ({
  status: 400,
  data: { error: { code: 'HTTP_BAD_REQUEST', message, requestId } },
});

beforeEach(() => {
  useToastStore.getState().clearAll();
  useAuthStore.setState({ accessToken: jwtExpiringIn(3600, { userId: 'admin', orgId: 'o1' }) });
});

describe('UsersApi bulk actions', () => {
  it('returns who failed and the reason the server gave, and toasts nothing itself', async () => {
    fakeApi({
      'DELETE /api/v1/users/u1': { status: 200, data: {} },
      'DELETE /api/v1/users/u2': refusal('Cannot remove the account owner'),
      'DELETE /api/v1/users/u3': { status: 500, data: { message: 'TypeError: x is undefined' } },
    });

    const result = await UsersApi.bulkRemoveUsers(['u1', 'u2', 'u3']);

    expect(result).toEqual({
      succeeded: 1,
      failed: [
        { id: 'u2', message: 'Cannot remove the account owner' },
        { id: 'u3', message: expect.any(String) },
      ],
    });
    expect(result.failed[1].message).not.toMatch(/TypeError/);
    expect(useToastStore.getState().toasts).toEqual([]);
  });

  it('keeps the reason for resend and cancel too', async () => {
    fakeApi({
      'POST /api/v1/users/u1/resend-invite': refusal('SMTP is not configured'),
      'DELETE /api/v1/users/u1': refusal('Invite already accepted'),
    });

    expect((await UsersApi.bulkResendInvites(['u1'])).failed).toEqual([
      { id: 'u1', message: 'SMTP is not configured' },
    ]);
    expect((await UsersApi.bulkCancelInvites(['u1'])).failed).toEqual([
      { id: 'u1', message: 'Invite already accepted' },
    ]);
  });
  it('leaves out a call that was cancelled: nobody is told about it', async () => {
    const { CanceledError } = await import('axios');
    fakeApi({
      'DELETE /api/v1/users/u1': () => {
        throw new CanceledError();
      },
      'DELETE /api/v1/users/u2': refusal('Cannot remove the account owner'),
    });

    expect(await UsersApi.bulkRemoveUsers(['u1', 'u2'])).toEqual({
      succeeded: 0,
      failed: [{ id: 'u2', message: 'Cannot remove the account owner' }],
    });
  });
});

describe('describeBulkFailures', () => {
  const nameOf = (id: string) => `${id}@lab.test`;

  it('names each person with the reason, sharing a reason between people refused for it', () => {
    const text = describeBulkFailures(
      [
        { id: 'ana', message: 'admin access required' },
        { id: 'bo', message: 'Cannot remove the account owner' },
        { id: 'cy', message: 'admin access required' },
      ],
      nameOf,
      t
    );

    expect(text).toBe(
      'ana@lab.test, cy@lab.test: Admin access required. bo@lab.test: Cannot remove the account owner.'
    );
  });

  it('uses the generic sentence when the server gave no readable reason', () => {
    expect(describeBulkFailures([{ id: 'ana', message: '' }], nameOf, t)).toBe(
      `ana@lab.test: ${t('errorToast.somethingWentWrongDescription')}`
    );
  });

  it('stays short when many fail: three names per reason, three reasons, then a count', () => {
    const failures = [
      ...['a', 'b', 'c', 'd', 'e'].map((id) => ({ id, message: 'Reason one' })),
      { id: 'f', message: 'Reason two' },
      { id: 'g', message: 'Reason three' },
      { id: 'h', message: 'Reason four' },
      { id: 'i', message: 'Reason five' },
    ];

    expect(describeBulkFailures(failures, nameOf, t)).toBe(
      'a@lab.test, b@lab.test, c@lab.test and 2 more: Reason one. f@lab.test: Reason two. ' +
        'g@lab.test: Reason three. And 2 more.'
    );
  });

  it('counts the hidden names with the reader\'s plural forms (Czech: 1 and 2-4 are "další")', async () => {
    const { default: cs } = await import('@/lib/i18n/locales/cs-CZ.json');
    testI18n.addResourceBundle('cs-CZ', 'translation', cs);
    const tCs = testI18n.getFixedT('cs-CZ') as unknown as TFunction;
    const failing = (n: number) =>
      Array.from({ length: n }, (_, i) => ({ id: String.fromCharCode(97 + i), message: 'Reason one' }));

    expect(describeBulkFailures(failing(4), nameOf, tCs)).toMatch(/c@lab\.test a 1 další: /);
    expect(describeBulkFailures(failing(5), nameOf, tCs)).toMatch(/c@lab\.test a 2 další: /);
    expect(describeBulkFailures(failing(8), nameOf, tCs)).toMatch(/c@lab\.test a 5 dalších: /);
  });
});
