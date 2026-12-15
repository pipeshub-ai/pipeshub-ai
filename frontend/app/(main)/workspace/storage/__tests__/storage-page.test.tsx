/**
 * Workspace settings > Storage. The backend is faked at the axios adapter, so each
 * test reads the exact body the page posts.
 */
import React from 'react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { installMemoryStorage, jwtExpiringIn } from '@/lib/api/__tests__/sse-response';

installMemoryStorage();

const { user, replace } = vi.hoisted(() => ({
  user: { isAdmin: true as boolean | null, isProfileInitialized: true },
  replace: vi.fn(),
}));

vi.mock('@/config', async () => {
  const auth = await vi.importActual<typeof import('@/lib/store/auth-store')>('@/lib/store/auth-store');
  return { useAuthStore: auth.useAuthStore, logoutAndRedirect: vi.fn() };
});
vi.mock('next/navigation', () => ({ useRouter: () => ({ replace, push: vi.fn() }) }));
vi.mock('@/lib/store/user-store', () => ({
  useUserStore: (selector: (s: typeof user) => unknown) => selector(user),
  selectIsAdmin: (s: typeof user) => s.isAdmin,
  selectIsProfileInitialized: (s: typeof user) => s.isProfileInitialized,
}));
vi.mock('@/lib/hooks/use-is-mobile', async (importOriginal) => ({ ...(await importOriginal<object>()), useIsMobile: () => false }));

const { i18n } = await import('@/lib/i18n');
const { useAuthStore } = await import('@/lib/store/auth-store');
const { fakeApi } = await import('@/lib/api/__tests__/fake-api');
const { useToastStore } = await import('@/lib/store/toast-store');
const { CONFIG_SECRET_PLACEHOLDER } = await import('@/lib/constants/config-secret-placeholder');
const { default: StoragePage } = await import('../page');

const URL = '/api/v1/configurationManager/storageConfig';
const t = (key: string, opts?: Record<string, unknown>) => i18n.t(key, opts);

const S3_WITH_KEYS = {
  storageType: 's3',
  s3Region: 'us-east-1',
  s3BucketName: 'acme-files',
  useIamRole: false,
  s3AccessKeyId: CONFIG_SECRET_PLACEHOLDER,
  s3SecretAccessKey: CONFIG_SECRET_PLACEHOLDER,
};
const LOCAL = { storageType: 'local', mountName: 'PipesHub', baseUrl: 'http://localhost:3000/files' };

beforeAll(async () => {
  await i18n.changeLanguage('en-US');
});

beforeEach(() => {
  globalThis.ResizeObserver ??= class { observe() {} unobserve() {} disconnect() {} } as never;
  useToastStore.getState().clearAll();
  useAuthStore.setState({ accessToken: jwtExpiringIn(3600, { userId: 'u1', orgId: 'o1' }) });
  user.isAdmin = true;
  user.isProfileInitialized = true;
  replace.mockReset();
});
afterEach(cleanup);

function renderPage() {
  return render(
    <Theme>
      <StoragePage />
    </Theme>,
  );
}

const field = (labelKey: string) => screen.getByLabelText(t(labelKey)) as HTMLInputElement | HTMLSelectElement;
const saveButton = () => screen.getByRole('button', { name: t('workspace.storage.save') }) as HTMLButtonElement;
const posted = (api: ReturnType<typeof fakeApi>) => api.sent.filter((r) => r.method === 'POST').map((r) => r.body);

describe('Workspace storage settings', () => {
  it('shows the current S3 storage and never puts a stored key in the page', async () => {
    fakeApi({ [`GET ${URL}`]: { status: 200, data: S3_WITH_KEYS } });
    renderPage();

    expect(await screen.findByText('acme-files')).toBeTruthy();
    expect(screen.getByText(t('workspace.storage.summary.accessKeyPair'))).toBeTruthy();
    expect((screen.getByRole('radio', { name: t('onboarding.stepStorage.credentialsKeepStored') }) as HTMLButtonElement).getAttribute('aria-checked')).toBe('true');
    expect(screen.queryByLabelText(t('onboarding.stepStorage.secretKeyLabel'))).toBeNull();
    expect(document.body.innerHTML).not.toContain(CONFIG_SECRET_PLACEHOLDER);

    fireEvent.click(screen.getByRole('radio', { name: t('onboarding.stepStorage.credentialsEnterNew') }));
    expect((field('onboarding.stepStorage.accessKeyLabel') as HTMLInputElement).value).toBe('');
    expect((field('onboarding.stepStorage.secretKeyLabel') as HTMLInputElement).value).toBe('');
  });

  it('is for admins only: a member is sent back and nothing is fetched', async () => {
    user.isAdmin = false;
    const api = fakeApi({ [`GET ${URL}`]: { status: 200, data: S3_WITH_KEYS } });
    const { container } = renderPage();

    await waitFor(() => expect(replace).toHaveBeenCalledWith('/workspace/general'));
    expect(api.sent).toHaveLength(0);
    expect(container.textContent).toBe('');
  });

  it('saves new S3 keys as typed', async () => {
    const api = fakeApi({ [`GET ${URL}`]: { status: 200, data: S3_WITH_KEYS }, [`POST ${URL}`]: { status: 200, data: {} } });
    renderPage();
    await screen.findByText('acme-files');

    fireEvent.click(screen.getByRole('radio', { name: t('onboarding.stepStorage.credentialsEnterNew') }));
    fireEvent.change(field('onboarding.stepStorage.accessKeyLabel'), { target: { value: 'AKIANEW' } });
    fireEvent.change(field('onboarding.stepStorage.secretKeyLabel'), { target: { value: 'new-secret' } });
    fireEvent.click(saveButton());

    await waitFor(() => expect(posted(api)).toHaveLength(1));
    expect(posted(api)[0]).toEqual({
      storageType: 's3',
      s3AccessKeyId: 'AKIANEW',
      s3SecretAccessKey: 'new-secret',
      s3Region: 'us-east-1',
      s3BucketName: 'acme-files',
    });
  });

  it('keeps the stored key pair without ever holding it', async () => {
    const api = fakeApi({ [`GET ${URL}`]: { status: 200, data: S3_WITH_KEYS }, [`POST ${URL}`]: { status: 200, data: {} } });
    renderPage();
    await screen.findByText('acme-files');

    fireEvent.click(saveButton());

    await waitFor(() => expect(posted(api)).toHaveLength(1));
    expect(posted(api)[0]).toMatchObject({ s3AccessKeyId: CONFIG_SECRET_PLACEHOLDER, s3SecretAccessKey: CONFIG_SECRET_PLACEHOLDER });
  });

  it('sends no keys when the IAM role is chosen', async () => {
    const api = fakeApi({ [`GET ${URL}`]: { status: 200, data: S3_WITH_KEYS }, [`POST ${URL}`]: { status: 200, data: {} } });
    renderPage();
    await screen.findByText('acme-files');

    fireEvent.click(screen.getByRole('radio', { name: t('onboarding.stepStorage.credentialsUseIamRole') }));
    fireEvent.click(saveButton());

    await waitFor(() => expect(posted(api)).toHaveLength(1));
    expect(posted(api)[0]).toEqual({ storageType: 's3', s3Region: 'us-east-1', s3BucketName: 'acme-files' });
  });

  it('says that blank keys mean the IAM role when no pair is stored', async () => {
    const api = fakeApi({ [`GET ${URL}`]: { status: 200, data: { ...S3_WITH_KEYS, useIamRole: true, s3AccessKeyId: undefined, s3SecretAccessKey: undefined } }, [`POST ${URL}`]: { status: 200, data: {} } });
    renderPage();
    await screen.findByText('acme-files');

    expect(screen.getByText(t('workspace.storage.summary.iamRole'))).toBeTruthy();
    expect(screen.getByText(t('onboarding.stepStorage.credentialsHint'))).toBeTruthy();
    fireEvent.click(saveButton());
    await waitFor(() => expect(posted(api)).toHaveLength(1));
    expect(posted(api)[0]).toEqual({ storageType: 's3', s3Region: 'us-east-1', s3BucketName: 'acme-files' });
  });

  it('will not save a new access key without its secret', async () => {
    fakeApi({ [`GET ${URL}`]: { status: 200, data: S3_WITH_KEYS } });
    renderPage();
    await screen.findByText('acme-files');

    fireEvent.click(screen.getByRole('radio', { name: t('onboarding.stepStorage.credentialsEnterNew') }));
    fireEvent.change(field('onboarding.stepStorage.accessKeyLabel'), { target: { value: 'AKIANEW' } });

    // With a stored pair the way back to the IAM role is the radio, not blank fields.
    expect(screen.getByRole('alert').textContent).toBe(t('onboarding.stepStorage.credentialsNewPairPartialError'));
    expect(saveButton().disabled).toBe(true);
  });

  it('asks for the keys again when the bucket changes, and keeps no pair for another bucket', async () => {
    const api = fakeApi({ [`GET ${URL}`]: { status: 200, data: S3_WITH_KEYS }, [`POST ${URL}`]: { status: 200, data: {} } });
    renderPage();
    await screen.findByText('acme-files');

    fireEvent.change(field('onboarding.stepStorage.bucketLabel'), { target: { value: 'other-bucket' } });

    const keep = screen.getByRole('radio', { name: t('onboarding.stepStorage.credentialsKeepStored') });
    expect(keep.hasAttribute('disabled') || keep.getAttribute('data-disabled') !== null).toBe(true);
    expect(screen.getByText(t('onboarding.stepStorage.credentialsKeptOnlyForSameBucket'))).toBeTruthy();
    expect(saveButton().disabled).toBe(true);

    fireEvent.change(field('onboarding.stepStorage.accessKeyLabel'), { target: { value: 'AKIANEW' } });
    fireEvent.change(field('onboarding.stepStorage.secretKeyLabel'), { target: { value: 'new-secret' } });
    fireEvent.click(saveButton());
    fireEvent.click(await screen.findByRole('button', { name: t('workspace.storage.switchDialog.confirm') }));

    await waitFor(() => expect(posted(api)).toHaveLength(1));
    expect(posted(api)[0]).toMatchObject({ s3AccessKeyId: 'AKIANEW', s3SecretAccessKey: 'new-secret', s3BucketName: 'other-bucket' });
    expect(JSON.stringify(posted(api)[0])).not.toContain(CONFIG_SECRET_PLACEHOLDER);
  });

  it('keeps the new pair once keys are typed, even when the bucket is set back', async () => {
    const api = fakeApi({ [`GET ${URL}`]: { status: 200, data: S3_WITH_KEYS }, [`POST ${URL}`]: { status: 200, data: {} } });
    renderPage();
    await screen.findByText('acme-files');

    fireEvent.change(field('onboarding.stepStorage.bucketLabel'), { target: { value: 'other-bucket' } });
    fireEvent.change(field('onboarding.stepStorage.accessKeyLabel'), { target: { value: 'AKIANEW' } });
    fireEvent.change(field('onboarding.stepStorage.secretKeyLabel'), { target: { value: 'new-secret' } });
    fireEvent.change(field('onboarding.stepStorage.bucketLabel'), { target: { value: 'acme-files' } });
    fireEvent.click(saveButton());

    await waitFor(() => expect(posted(api)).toHaveLength(1));
    expect(posted(api)[0]).toMatchObject({ s3AccessKeyId: 'AKIANEW', s3SecretAccessKey: 'new-secret', s3BucketName: 'acme-files' });
  });

  it('keeps the fields read-only while the settings reload, so a reload never drops an edit', async () => {
    let release: (reply: { status: number; data: unknown }) => void = () => undefined;
    let gets = 0;
    fakeApi({
      [`GET ${URL}`]: () => {
        gets += 1;
        if (gets === 1) return { status: 200, data: LOCAL };
        if (gets === 2) return { status: 500, data: {} };
        return new Promise((resolve) => { release = resolve; });
      },
      [`POST ${URL}`]: { status: 200, data: {} },
    });
    renderPage();
    await screen.findByText('http://localhost:3000/files');

    fireEvent.change(field('onboarding.stepStorage.baseUrlLabel'), { target: { value: 'https://files.example.com' } });
    fireEvent.click(saveButton());
    fireEvent.click(await screen.findByRole('button', { name: t('workspace.storage.retry') }));

    expect((field('onboarding.stepStorage.baseUrlLabel') as HTMLInputElement).disabled).toBe(true);
    await waitFor(() => expect(gets).toBe(3));
    release({ status: 200, data: LOCAL });
    await waitFor(() => expect((field('onboarding.stepStorage.baseUrlLabel') as HTMLInputElement).disabled).toBe(false));
  });

  it('takes a region that is not in the suggestions', async () => {
    const api = fakeApi({ [`GET ${URL}`]: { status: 200, data: LOCAL }, [`POST ${URL}`]: { status: 200, data: {} } });
    renderPage();
    await screen.findByText('http://localhost:3000/files');

    fireEvent.change(field('onboarding.stepStorage.providerTypeLabel'), { target: { value: 's3' } });
    fireEvent.change(field('onboarding.stepStorage.bucketLabel'), { target: { value: 'nordic-files' } });
    fireEvent.change(field('onboarding.stepStorage.regionLabel'), { target: { value: 'eu-north-1' } });
    fireEvent.click(saveButton());
    fireEvent.click(await screen.findByRole('button', { name: t('workspace.storage.switchDialog.confirm') }));

    await waitFor(() => expect(posted(api)).toHaveLength(1));
    expect(posted(api)[0]).toEqual({ storageType: 's3', s3Region: 'eu-north-1', s3BucketName: 'nordic-files' });
  });

  it('warns before switching away from the current storage, and saves only once confirmed', async () => {
    const api = fakeApi({ [`GET ${URL}`]: { status: 200, data: LOCAL }, [`POST ${URL}`]: { status: 200, data: {} } });
    renderPage();
    await screen.findByText('http://localhost:3000/files');

    fireEvent.change(field('onboarding.stepStorage.providerTypeLabel'), { target: { value: 's3' } });
    fireEvent.change(field('onboarding.stepStorage.bucketLabel'), { target: { value: 'new-bucket' } });
    fireEvent.change(field('onboarding.stepStorage.regionLabel'), { target: { value: 'eu-west-1' } });
    fireEvent.click(saveButton());

    expect(await screen.findByText(t('workspace.storage.switchDialog.message'))).toBeTruthy();
    expect(posted(api)).toHaveLength(0);

    fireEvent.click(screen.getByRole('button', { name: t('workspace.storage.switchDialog.confirm') }));
    await waitFor(() => expect(posted(api)).toHaveLength(1));
    expect(posted(api)[0]).toEqual({ storageType: 's3', s3Region: 'eu-west-1', s3BucketName: 'new-bucket' });
  });

  it('saves a change that keeps files where they are without asking', async () => {
    const api = fakeApi({ [`GET ${URL}`]: { status: 200, data: LOCAL }, [`POST ${URL}`]: { status: 200, data: {} } });
    renderPage();
    await screen.findByText('http://localhost:3000/files');

    fireEvent.change(field('onboarding.stepStorage.baseUrlLabel'), { target: { value: 'https://files.example.com' } });
    fireEvent.click(saveButton());

    await waitFor(() => expect(posted(api)).toHaveLength(1));
    expect(screen.queryByText(t('workspace.storage.switchDialog.message'))).toBeNull();
  });

  it('shows the server reason inline when a save is refused', async () => {
    fakeApi({
      [`GET ${URL}`]: { status: 200, data: S3_WITH_KEYS },
      [`POST ${URL}`]: { status: 400, data: { error: { code: 'HTTP_BAD_REQUEST', message: 'The S3 bucket check failed' } } },
    });
    renderPage();
    await screen.findByText('acme-files');

    fireEvent.click(saveButton());

    expect(await screen.findByText('The S3 bucket check failed')).toBeTruthy();
  });

  it('shows an error with a retry when the settings cannot be loaded', async () => {
    const api = fakeApi({ [`GET ${URL}`]: [{ status: 500, data: {} }, { status: 200, data: LOCAL }] });
    renderPage();

    expect(await screen.findByText(t('workspace.storage.loadFailed'))).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: t('workspace.storage.retry') }));
    expect(await screen.findByText('http://localhost:3000/files')).toBeTruthy();
    expect(api.count(`GET ${URL}`)).toBe(2);
  });
});
