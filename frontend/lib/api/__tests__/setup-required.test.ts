import { AxiosError, type AxiosResponse, type InternalAxiosRequestConfig } from 'axios';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({ showErrorToast: vi.fn() }));

vi.mock('@/config', () => ({
  useAuthStore: { getState: () => ({ accessToken: null, currentOrgId: null }) },
  logoutAndRedirect: vi.fn(),
}));
vi.mock('@/lib/api/error-toast', () => ({ showErrorToast: mocks.showErrorToast }));

import { apiClient } from '../axios-instance';
import { noteSettingsSaved, missingSetupOf } from '../setup-required';
import { useSetupRequiredStore } from '@/lib/store/setup-required-store';

/** Every request answers with this status and body, as the server would. */
function answer(status: number, data: unknown) {
  apiClient.defaults.adapter = (config: InternalAxiosRequestConfig) => {
    const response = { data, status, statusText: '', headers: {}, config } as AxiosResponse;
    return Promise.reject(new AxiosError(`Request failed with status code ${status}`, 'ERR_BAD_REQUEST', config, null, response));
  };
}

const refusal = (missing: unknown) => ({
  error: { code: 'SETUP_REQUIRED', message: 'Set up email first.', details: { missing } },
});

describe('setup required', () => {
  beforeEach(() => {
    mocks.showErrorToast.mockReset();
    useSetupRequiredStore.setState({ missing: [], held: null });
  });

  afterEach(() => {
    apiClient.defaults.adapter = undefined;
  });

  it('SR-01 opens the setup card for a SETUP_REQUIRED refusal and shows no toast', async () => {
    answer(424, refusal(['smtp']));

    await expect(apiClient.post('/api/v1/users/bulk/invite', {})).rejects.toBeTruthy();

    expect(useSetupRequiredStore.getState().missing).toEqual(['smtp']);
    expect(mocks.showErrorToast).not.toHaveBeenCalled();

    // Saving email settings with sending turned off sets nothing up.
    noteSettingsSaved('/api/v1/configurationManager/smtpConfig/enabled', '{"enabled":false}');
    expect(useSetupRequiredStore.getState().missing).toEqual(['smtp']);
  });

  it('SR-02 leaves any other refusal to the usual toast', async () => {
    answer(424, { error: { code: 'SOMETHING_ELSE', message: 'no' } });

    await expect(apiClient.get('/api/v1/conversations')).rejects.toBeTruthy();

    expect(useSetupRequiredStore.getState().missing).toEqual([]);
    expect(mocks.showErrorToast).toHaveBeenCalledTimes(1);
  });

  it('SR-03 ignores kinds it does not know, and a refusal that names none', async () => {
    answer(424, refusal(['teleporter']));

    await expect(apiClient.get('/api/v1/conversations')).rejects.toBeTruthy();

    expect(useSetupRequiredStore.getState().missing).toEqual([]);
    expect(mocks.showErrorToast).toHaveBeenCalledTimes(1);
  });

  it('SR-04 reads a stream error, which carries code and details itself', () => {
    expect(missingSetupOf({ code: 'SETUP_REQUIRED', details: { missing: ['llm', 'smtp'] } })).toEqual(['llm', 'smtp']);
    expect(missingSetupOf({ code: 'SETUP_REQUIRED', details: {} })).toBeNull();
    expect(missingSetupOf(null)).toBeNull();
  });

  it('SR-05 reads the refusal from a binary request', async () => {
    answer(424, new TextEncoder().encode(JSON.stringify(refusal(['llm']))).buffer);

    await expect(apiClient.get('/api/v1/files/x', { responseType: 'arraybuffer' })).rejects.toBeTruthy();

    expect(useSetupRequiredStore.getState().missing).toEqual(['llm']);
    expect(mocks.showErrorToast).not.toHaveBeenCalled();
  });
});

describe('a locked setting', () => {
  afterEach(() => {
    apiClient.defaults.adapter = undefined;
  });

  it('is kept with the card, so no action is offered for it', async () => {
    answer(424, { error: { code: 'SETUP_REQUIRED', details: { missing: ['embedding'], locked: ['embedding'] } } });
    await expect(apiClient.post('/api/v1/knowledgeBase/k1/upload', {})).rejects.toBeTruthy();
    expect(useSetupRequiredStore.getState().locked).toEqual(['embedding']);
  });
});
