import { afterEach, describe, expect, it, vi } from 'vitest';
import { act, renderHook } from '@testing-library/react';
import { en } from '@/lib/__tests__/test-i18n';
import { refusal } from '../../__tests__/refusal';

const api = vi.hoisted(() => ({ discoverModels: vi.fn() }));
vi.mock('../api', () => ({ AIModelsApi: api }));

import { useModelDiscovery } from '../hooks/use-model-discovery';

const generic = en.errorToast.somethingWentWrongDescription;

async function discover() {
  const view = renderHook(() => useModelDiscovery());
  await act(async () => {
    await view.result.current.fetchModels({ provider: 'openAI', capability: 'llm', configuration: { apiKey: 'k' } });
  });
  return view.result.current;
}

afterEach(() => api.discoverModels.mockReset());

describe('useModelDiscovery: what the model hint says when the list cannot load', () => {
  it("shows the provider's reason when the check names one", async () => {
    api.discoverModels.mockResolvedValue({
      supported: true,
      models: [],
      errorCode: 'auth_error',
      message: 'The provider rejected the API key.',
    });
    expect((await discover()).error).toBe('The provider rejected the API key.');
  });

  it('never shows the bare error code', async () => {
    api.discoverModels.mockResolvedValue({ supported: true, models: [], errorCode: 'auth_error' });
    expect((await discover()).error).toBe(generic);
  });

  it('never shows technical text the server passed on as the reason', async () => {
    // A ValueError the discovery service returned as `message` (service.py's ValueError branch).
    api.discoverModels.mockResolvedValue({
      supported: true,
      models: [],
      errorCode: 'unreachable',
      message: "KeyError: 'data' in strategies.py",
    });
    expect((await discover()).error).toBe(generic);
  });

  it("shows the server's reason and reference when the call is refused, not 'discovery_failed'", async () => {
    api.discoverModels.mockRejectedValue(refusal(403, 'Only an admin can list provider models'));
    const state = await discover();
    expect(state.error).toBe('Only an admin can list provider models. Reference: req-e9e');
    expect(state.models).toEqual([]);
  });

  it('falls back to a sentence for a technical failure', async () => {
    api.discoverModels.mockRejectedValue(refusal(500, 'TypeError: fetch failed'));
    expect((await discover()).error).toBe(`${generic} Reference: req-e9e`);
  });
});
