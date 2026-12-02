import { act, cleanup, renderHook, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { TFunction } from 'i18next';
import '@/lib/__tests__/test-i18n';

// The real AIModelsApi, SWR cache and hook run; only the HTTP calls are stubbed.
const http = vi.hoisted(() => ({
  getRegistry: vi.fn(),
  getAllModels: vi.fn(),
  setDefault: vi.fn(),
  deleteProvider: vi.fn(),
}));
const toasts = vi.hoisted(() => ({ error: vi.fn(), success: vi.fn() }));
vi.mock('@/lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api')>()),
  apiClient: {
    get: async (url: string, config?: { params?: unknown }) => ({
      data: await (url.endsWith('/ai-models/registry') ? http.getRegistry(config?.params) : http.getAllModels()),
    }),
    put: async () => ({ data: await http.setDefault() }),
    delete: async () => ({ data: await http.deleteProvider() }),
  },
}));
vi.mock('@/lib/store/toast-store', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/store/toast-store')>()),
  toast: toasts,
}));
vi.mock('../components/model-config-dialog', () => ({ ModelConfigDialog: () => null }));
vi.mock('../components/rotate-credentials-dialog', () => ({ RotateCredentialsDialog: () => null }));
vi.mock('../components/identity-forwarding-dialog', () => ({ IdentityForwardingDialog: () => null }));
vi.mock('../components/identity-policy-dialog', () => ({ IdentityPolicyDialog: () => null }));
vi.mock('@/app/(main)/workspace/components', () => ({ DestructiveTypedConfirmationDialog: () => null }));

import { clearSessionCache } from '@/lib/api/session-cache';
import { useAiModelsManager } from '../hooks/use-ai-models-manager';
import { resolveModelConfigSaveError } from '../resolve-model-config-save-error';

/** What the apiClient rejects with: a processed error that keeps the axios response on originalError. */
const apiFailure = (status: number, code: string) => ({
  type: 'SERVER_ERROR',
  message: 'x',
  statusCode: status,
  originalError: { response: { status, data: { error: { code } } } },
});

const mount = () =>
  renderHook(() =>
    useAiModelsManager({ providerErrorKey: 'providers.error', modelsErrorKey: 'models.error' }),
  );

beforeEach(() => {
  // Each test is a new session: nothing cached from another test answers for it.
  clearSessionCache();
});
afterEach(() => {
  cleanup();
  Object.values(http).forEach((fn) => fn.mockReset());
  toasts.error.mockReset();
});

describe('AI models page: stored settings that cannot be read', () => {
  it('503 CONFIG_UNREADABLE on load is reported as such, not as an empty list or a generic load error', async () => {
    http.getRegistry.mockResolvedValue({ providers: [] });
    http.getAllModels.mockRejectedValue(apiFailure(503, 'CONFIG_UNREADABLE'));
    const { result } = mount();
    await waitFor(() => expect(result.current.settingsError).toBe('unreadable'));
    expect(toasts.error.mock.calls.map((call) => call[0])).not.toContain('models.error');
  });

  it('a load error that is not about stored settings keeps the ordinary toast and no banner', async () => {
    http.getRegistry.mockResolvedValue({ providers: [] });
    http.getAllModels.mockRejectedValue(apiFailure(500, 'INTERNAL_ERROR'));
    const { result } = mount();
    await waitFor(() => expect(toasts.error).toHaveBeenCalledWith('models.error', expect.anything()));
    expect(result.current.settingsError).toBeNull();
  });

  it('409 CONFIG_CONFLICT on set-default says someone else changed it, and reloads nothing over it', async () => {
    http.getRegistry.mockResolvedValue({ providers: [] });
    http.getAllModels.mockResolvedValue({ models: {} });
    http.setDefault.mockRejectedValue(apiFailure(409, 'CONFIG_CONFLICT'));
    const { result } = mount();
    await waitFor(() => expect(result.current.modelsLoaded).toBe(true));
    await act(async () => {
      await result.current.handleSetDefault('llm', 'k1');
    });
    expect(result.current.settingsError).toBe('conflict');
    expect(toasts.error).not.toHaveBeenCalled();
    expect(http.getAllModels).toHaveBeenCalledTimes(1);
  });

  it('a later successful load clears the banner', async () => {
    http.getRegistry.mockResolvedValue({ providers: [] });
    http.getAllModels.mockRejectedValueOnce(apiFailure(503, 'CONFIG_UNREADABLE')).mockResolvedValue({ models: {} });
    const { result } = mount();
    await waitFor(() => expect(result.current.settingsError).toBe('unreadable'));
    await act(async () => {
      await result.current.loadModels();
    });
    await waitFor(() => expect(result.current.settingsError).toBeNull());
    expect(http.getAllModels).toHaveBeenCalledTimes(2);
  });

  it('a refresh that fails, then one that returns the same models as before, clears the banner', async () => {
    const same = { models: { llm: [{ modelKey: 'k1', provider: 'openAI' }] } };
    http.getRegistry.mockResolvedValue({ providers: [] });
    http.getAllModels
      .mockResolvedValueOnce(same)
      .mockRejectedValueOnce(apiFailure(503, 'CONFIG_UNREADABLE'))
      .mockResolvedValue(structuredClone(same));
    const { result } = mount();
    await waitFor(() => expect(result.current.modelsLoaded).toBe(true));
    await act(async () => {
      await result.current.loadModels();
    });
    await waitFor(() => expect(result.current.settingsError).toBe('unreadable'));
    await act(async () => {
      await result.current.loadModels();
    });
    await waitFor(() => expect(result.current.settingsError).toBeNull());
    expect(http.getAllModels).toHaveBeenCalledTimes(3);
  });
});

describe('model save dialog errors', () => {
  const t = ((key: string) => key) as TFunction;

  it('names the stored-settings problem instead of the server text', () => {
    expect(resolveModelConfigSaveError(apiFailure(503, 'CONFIG_UNREADABLE'), t)).toBe('storedSettings.unreadable');
    expect(resolveModelConfigSaveError(apiFailure(409, 'CONFIG_CONFLICT'), t)).toBe('storedSettings.conflict');
  });
});
