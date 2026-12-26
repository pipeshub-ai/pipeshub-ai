/**
 * The storage step after a save. It stays mounted, so what it keeps (the stored key pair it
 * offers to keep) must be read again, or the next save would try to keep a pair that is gone.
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
const { CONFIG_SECRET_PLACEHOLDER } = await import('@/lib/constants/config-secret-placeholder');
const { StepStorage } = await import('../step-storage');
const { useOnboardingStore } = await import('../../store');

const URL = '/api/v1/configurationManager/storageConfig';
const WITH_PAIR = {
  storageType: 's3',
  s3Region: 'us-east-1',
  s3BucketName: 'acme-files',
  useIamRole: false,
  s3AccessKeyId: CONFIG_SECRET_PLACEHOLDER,
  s3SecretAccessKey: CONFIG_SECRET_PLACEHOLDER,
};
const ON_IAM_ROLE = { storageType: 's3', s3Region: 'us-east-1', s3BucketName: 'acme-files', useIamRole: true };

beforeAll(async () => {
  await i18n.changeLanguage('en-US');
});
beforeEach(() => {
  globalThis.ResizeObserver ??= class { observe() {} unobserve() {} disconnect() {} } as never;
  useAuthStore.setState({ accessToken: jwtExpiringIn(3600, { userId: 'u1', orgId: 'o1' }) });
});
afterEach(cleanup);

describe('storage step: after a save', () => {
  it('reads the stored settings again, so it no longer offers a pair the save removed', async () => {
    const api = fakeApi({
      [`GET ${URL}`]: [{ status: 200, data: WITH_PAIR }, { status: 200, data: ON_IAM_ROLE }],
      [`POST ${URL}`]: { status: 200, data: {} },
    });
    render(
      <Theme>
        <StepStorage onSuccess={vi.fn()} />
      </Theme>,
    );

    fireEvent.click(await screen.findByRole('radio', { name: i18n.t('onboarding.stepStorage.credentialsUseIamRole') }));
    fireEvent.click(screen.getByRole('button', { name: i18n.t('onboarding.save') }));

    await waitFor(() => expect(api.count(`GET ${URL}`)).toBe(2));
    await waitFor(() =>
      expect(screen.queryByRole('radio', { name: i18n.t('onboarding.stepStorage.credentialsKeepStored') })).toBeNull(),
    );
    expect(screen.getByText(i18n.t('onboarding.stepStorage.credentialsHint'))).toBeTruthy();
  });

  it('blocks the next save when the settings cannot be read after a save', async () => {
    fakeApi({
      [`GET ${URL}`]: [{ status: 200, data: WITH_PAIR }, { status: 500, data: {} }],
      [`POST ${URL}`]: { status: 200, data: {} },
    });
    render(
      <Theme>
        <StepStorage onSuccess={vi.fn()} />
      </Theme>,
    );

    const save = await screen.findByRole('button', { name: i18n.t('onboarding.save') });
    await waitFor(() => expect((save as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(save);

    expect(await screen.findByText(i18n.t('onboarding.stepStorage.reloadFailed'))).toBeTruthy();
    await waitFor(() =>
      expect((screen.getByRole('button', { name: i18n.t('onboarding.save') }) as HTMLButtonElement).disabled).toBe(true),
    );
  });
});

describe('storage step: storage nobody has chosen yet', () => {
  it('keeps the provider picked in the wizard over the boot default', async () => {
    useOnboardingStore.getState().setStorage({ providerType: 's3' });
    fakeApi({ [`GET ${URL}`]: { status: 200, data: { storageType: 'local', confirmPending: true } } });
    render(
      <Theme>
        <StepStorage onSuccess={vi.fn()} />
      </Theme>,
    );

    expect(await screen.findByText(i18n.t('onboarding.stepStorage.bucketLabel'))).toBeTruthy();
  });
});
