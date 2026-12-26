/**
 * The storage step's save, refused. The backend is faked at the axios adapter,
 * so the failure is the `ProcessedError` the real `apiClient` rejects with: it
 * was never an `AxiosError`, so the step used to show only its fallback.
 */
import React from 'react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { installMemoryStorage, jwtExpiringIn } from '@/lib/api/__tests__/sse-response';

installMemoryStorage();

vi.mock('@/config', async () => {
  const auth = await vi.importActual<typeof import('@/lib/store/auth-store')>('@/lib/store/auth-store');
  return { useAuthStore: auth.useAuthStore, logoutAndRedirect: vi.fn() };
});

const { i18n } = await import('@/lib/i18n');
const { useAuthStore } = await import('@/lib/store/auth-store');
const { fakeApi } = await import('@/lib/api/__tests__/fake-api');
const { useToastStore } = await import('@/lib/store/toast-store');
const { StepStorage } = await import('../step-storage');
const { useOnboardingStore } = await import('../../store');

const CONFIG = {
  storageType: 's3',
  s3AccessKeyId: 'AKIAEXAMPLE',
  s3SecretAccessKey: 'secret',
  s3Region: 'us-east-1',
  s3BucketName: 'acme-files',
};
const URL = '/api/v1/configurationManager/storageConfig';

const shown = () =>
  useToastStore
    .getState()
    .toasts.filter((t) => !t.isExiting)
    .map((t) => [t.variant, t.title, t.description]);

beforeAll(async () => {
  await i18n.changeLanguage('en-US');
});

beforeEach(() => {
  globalThis.ResizeObserver ??= class { observe() {} unobserve() {} disconnect() {} } as never;
  useToastStore.getState().clearAll();
  useAuthStore.setState({ accessToken: jwtExpiringIn(3600, { userId: 'u1', orgId: 'o1' }) });
});
afterEach(cleanup);

async function save() {
  render(
    <Theme>
      <StepStorage onSuccess={vi.fn()} />
    </Theme>,
  );
  const button = await screen.findByRole('button', { name: i18n.t('onboarding.save') });
  await waitFor(() => expect((button as HTMLButtonElement).disabled).toBe(false));
  fireEvent.click(button);
}

describe('storage step: a refused save', () => {
  it('names the S3 checks that failed inline, and the one toast carries the title over the reason', async () => {
    fakeApi({
      [`GET ${URL}`]: { status: 200, data: CONFIG },
      [`POST ${URL}`]: {
        status: 400,
        data: {
          error: { code: 'HTTP_BAD_REQUEST', message: 'The S3 bucket check failed', requestId: 'req-21' },
          metadata: { s3HealthCheck: [{ capability: 'write', passed: false, error: 'AccessDenied' }] },
        },
      },
    });
    await save();

    expect(await screen.findByText('The S3 bucket check failed (write: AccessDenied)')).toBeTruthy();
    expect(shown()).toEqual([
      ['error', i18n.t('onboarding.stepStorage.saveErrorFallback'), 'The S3 bucket check failed. Reference: req-21'],
    ]);
  });

  it("shows the server's reason inline when there are no checks to name", async () => {
    fakeApi({
      [`GET ${URL}`]: { status: 200, data: CONFIG },
      [`POST ${URL}`]: { status: 403, data: { error: { code: 'HTTP_FORBIDDEN', message: 'Only an admin can change storage' } } },
    });
    await save();

    expect(await screen.findByText('Only an admin can change storage')).toBeTruthy();
  });
});

describe('storage step opened from the setup card', () => {
  for (const choice of ['azureBlob', 'gcs'] as const) {
    it(`offers the ${choice} choice it was opened with, and can go back to it`, async () => {
      useOnboardingStore.getState().setStorage({ providerType: choice });
      fakeApi({ [`GET ${URL}`]: { status: 200, data: { storageType: 'local', confirmPending: true } } });
      render(
        <Theme>
          <StepStorage inSettings onSuccess={vi.fn()} />
        </Theme>,
      );

      const select = (await screen.findByLabelText(
        i18n.t('onboarding.stepStorage.providerTypeLabel'),
      )) as HTMLSelectElement;
      expect(select.value).toBe(choice);
      fireEvent.change(select, { target: { value: 's3' } });
      fireEvent.change(select, { target: { value: choice } });
      expect(select.value).toBe(choice);
    });
  }
});
