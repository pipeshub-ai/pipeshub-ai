import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useEffect } from 'react';
import { act, cleanup, renderHook } from '@testing-library/react';

// The real AIModelsApi runs (with its cache invalidation); only the HTTP calls are stubbed.
const api = vi.hoisted(() => ({ getRegistry: vi.fn(), getAllModels: vi.fn(), setDefault: vi.fn() }));
const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn() }));
vi.mock('@/lib/api', () => ({
  apiClient: {
    get: async (url: string, config?: { params?: unknown }) => ({
      data: await (url.endsWith('/ai-models/registry') ? api.getRegistry(config?.params) : api.getAllModels()),
    }),
    put: async () => ({ data: await api.setDefault() }),
  },
}));
vi.mock('@/lib/store/toast-store', () => ({ toast }));
vi.mock('react-i18next', async (importOriginal) => ({
  ...(await importOriginal<typeof import('react-i18next')>()),
  useTranslation: () => ({ t: (key: string) => key }),
}));

import { useAiModelsManager } from '../hooks/use-ai-models-manager';
import { clearSessionCache } from '@/lib/api/session-cache';
import { refusal } from '../../__tests__/refusal';
import { SEVERAL_MODELS_WITH_MODE } from './fixtures/ai-models-response';

const REGISTRY = { providers: [{ providerId: 'openAI', name: 'OpenAI' }] };
const MODELS = { models: { llm: [{ modelKey: 'k1', provider: 'openAI' }] } };

async function settle(ms = 20) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

async function mountManager(options: Partial<Parameters<typeof useAiModelsManager>[0]> = {}) {
  const view = renderHook(() => {
    const manager = useAiModelsManager({ providerErrorKey: 'providers.error', modelsErrorKey: 'models.error', ...options });
    // Subscribe to what the pages read.
    return {
      providers: manager.providers,
      configuredModels: manager.configuredModels,
      modelsLoaded: manager.modelsLoaded,
      isLoading: manager.isLoading,
      handleSetDefault: manager.handleSetDefault,
      loadProviders: manager.loadProviders,
      loadModels: manager.loadModels,
    };
  });
  await settle();
  return view;
}

describe('useAiModelsManager cache', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.clearAllMocks();
    clearSessionCache();
    api.getRegistry.mockResolvedValue(REGISTRY);
    api.getAllModels.mockResolvedValue(MODELS);
    api.setDefault.mockResolvedValue({});
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
  });

  it('a revisit of the page makes no registry or models request', async () => {
    (await mountManager()).unmount();
    await settle(3_600_000);
    const view = await mountManager();

    expect(view.result.current.providers).toEqual(REGISTRY.providers);
    expect(view.result.current.isLoading).toBe(false);
    expect(api.getRegistry).toHaveBeenCalledTimes(1);
    expect(api.getAllModels).toHaveBeenCalledTimes(1);
  });

  it('keeps the onboarding and settings registries apart', async () => {
    await mountManager();
    await mountManager({ registryCapability: 'embedding' });

    expect(api.getRegistry).toHaveBeenCalledTimes(2);
    expect(api.getRegistry).toHaveBeenLastCalledWith({ capability: 'embedding' });
  });

  it('setting a default refetches the configured models once and never the registry', async () => {
    const view = await mountManager();

    await act(async () => {
      await view.result.current.handleSetDefault('llm', 'k1');
    });
    await settle();

    expect(api.getAllModels).toHaveBeenCalledTimes(2);
    expect(api.getRegistry).toHaveBeenCalledTimes(1);
  });

  it("a failed default change says why and refetches nothing", async () => {
    api.setDefault.mockRejectedValue(refusal(409, 'That model was removed by another admin'));
    const view = await mountManager();

    await act(async () => {
      await view.result.current.handleSetDefault('llm', 'k1');
    });
    await settle();

    expect(toast.error).toHaveBeenCalledWith('workspace.aiModels.toastDefaultError', {
      description: 'That model was removed by another admin. Reference: req-e9e',
      showCloseButton: true,
    });
    expect(api.getAllModels).toHaveBeenCalledTimes(1);
  });

  it('Refresh rereads the registry and the models', async () => {
    const view = await mountManager();

    await act(async () => {
      await Promise.all([view.result.current.loadProviders(), view.result.current.loadModels()]);
    });

    expect(api.getRegistry).toHaveBeenCalledTimes(2);
    expect(api.getAllModels).toHaveBeenCalledTimes(2);
  });

  it('reports a registry failure once, with an empty provider list', async () => {
    api.getRegistry.mockRejectedValue(refusal(403, 'Only an admin can list AI providers'));
    const onProvidersLoaded = vi.fn();

    const view = await mountManager({ onProvidersLoaded });
    await settle(100);

    expect(toast.error).toHaveBeenCalledTimes(1);
    expect(toast.error).toHaveBeenCalledWith('providers.error', {
      description: 'Only an admin can list AI providers. Reference: req-e9e',
      showCloseButton: true,
    });
    expect(onProvidersLoaded).toHaveBeenCalledTimes(1);
    expect(onProvidersLoaded).toHaveBeenCalledWith([]);
    expect(view.result.current.providers).toEqual([]);
  });

  it('reports the providers of each visit to onboarding, also from the cache', async () => {
    const onProvidersLoaded = vi.fn();
    (await mountManager({ onProvidersLoaded })).unmount();
    await mountManager({ onProvidersLoaded });

    expect(onProvidersLoaded).toHaveBeenCalledTimes(2);
    expect(api.getRegistry).toHaveBeenCalledTimes(1);
  });

  it('after a models failure: loaded, empty, and stable for effects that depend on it', async () => {
    api.getAllModels.mockRejectedValue(new Error('down'));
    const effectRuns = vi.fn();
    const view = renderHook(() => {
      const { configuredModels, modelsLoaded } = useAiModelsManager({ providerErrorKey: 'p', modelsErrorKey: 'm' });
      useEffect(() => {
        effectRuns();
      }, [configuredModels]);
      return modelsLoaded;
    });
    await settle(100);
    view.rerender();
    view.rerender();

    expect(view.result.current).toBe(true);
    expect(toast.error).toHaveBeenCalledWith('m', expect.objectContaining({ showCloseButton: true }));
    expect(effectRuns).toHaveBeenCalledTimes(1);
  });

  it('hands the pages only the model lists of the real response, the same object on every render', async () => {
    // GET /ai-models sends the stored document: `modelRoles` and `aiMode` sit beside the lists.
    api.getAllModels.mockResolvedValue(SEVERAL_MODELS_WITH_MODE);
    const effectRuns = vi.fn();
    const view = renderHook(() => {
      const { configuredModels } = useAiModelsManager({ providerErrorKey: 'p', modelsErrorKey: 'm' });
      useEffect(() => {
        effectRuns();
      }, [configuredModels]);
      return configuredModels;
    });
    await settle(100);
    view.rerender();
    view.rerender();

    const lists = view.result.current;
    expect(lists).not.toHaveProperty('modelRoles');
    expect(lists).not.toHaveProperty('aiMode');
    expect(Object.values(lists).every((entries) => Array.isArray(entries))).toBe(true);
    expect(lists.llm.map((m) => m.modelKey)).toEqual(['k-cloud', 'k-local']);
    // Once for the empty start, once for the response; never again for the same data.
    expect(effectRuns).toHaveBeenCalledTimes(2);
  });
});
