import React from 'react';
import { act, renderHook } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { SSEStreamingOptions } from '@/lib/api/streaming';
import type { PickedModel } from '../types';

const api = vi.hoisted(() => ({ batchAddModels: vi.fn() }));
vi.mock('../api', () => ({ AIModelsApi: api }));

import { failUnresolvedRows, useBatchAddModels } from '../hooks/use-batch-add-models';

const picked = (id: string): PickedModel => ({
  id,
  isReasoning: false,
  isMultimodal: false,
  contextLength: null,
});

afterEach(() => {
  api.batchAddModels.mockReset();
});

describe('failUnresolvedRows', () => {
  it('fails rows the stream never finished and leaves finished rows alone', () => {
    const next = failUnresolvedRows([
      { model: 'saved', status: 'healthy' },
      { model: 'checking', status: 'checking' },
      { model: 'waiting', status: 'pending' },
      { model: 'rejected', status: 'failed', message: 'nope' },
    ]);
    expect(next.map((row) => [row.model, row.status, row.message])).toEqual([
      ['saved', 'healthy', undefined],
      ['checking', 'failed', 'interrupted'],
      ['waiting', 'failed', 'interrupted'],
      ['rejected', 'failed', 'nope'],
    ]);
  });
});

describe('useBatchAddModels', () => {
  it('marks rows failed when the stream ends without a terminal event', async () => {
    api.batchAddModels.mockImplementation(async (_body: unknown, options: SSEStreamingOptions) => {
      options.onEvent({ event: 'progress', data: { model: 'gpt-5.6-luna', status: 'checking' } });
    });
    const { result } = renderHook(() => useBatchAddModels());
    let outcome: { rows: { model: string; status: string; message?: string }[] } | undefined;
    await act(async () => {
      outcome = await result.current.run({
        modelType: 'llm',
        provider: 'openAI',
        configuration: { apiKey: 'sk' },
        models: [picked('gpt-5.6-luna'), picked('gpt-5.6-terra')],
      });
    });
    expect(outcome?.rows.map((row) => [row.model, row.status, row.message])).toEqual([
      ['gpt-5.6-luna', 'failed', 'interrupted'],
      ['gpt-5.6-terra', 'failed', 'interrupted'],
    ]);
  });

  it('sends the extra fields an edition adds with the request', async () => {
    api.batchAddModels.mockResolvedValue(undefined);
    const { result } = renderHook(() => useBatchAddModels());
    await act(async () => {
      await result.current.run({
        modelType: 'llm',
        provider: 'openAI',
        configuration: { apiKey: 'sk' },
        models: [picked('gpt-5.6-luna')],
        extraFields: { extraField: { picked: true } },
      });
    });
    expect(api.batchAddModels.mock.calls[0][0]).toMatchObject({ extraField: { picked: true }, modelType: 'llm' });
    expect(api.batchAddModels.mock.calls[0][0]).not.toHaveProperty('extraFields');
  });

  it('sends a retry in the same connection the extra fields its first run was sent with', async () => {
    api.batchAddModels.mockImplementation(async (_body: unknown, options: SSEStreamingOptions) => {
      options.onEvent({ event: 'done', data: { connectionId: 'conn-1', saved: 1, aborted: false } });
    });
    const { result } = renderHook(() => useBatchAddModels());
    const request = {
      modelType: 'llm',
      provider: 'openAI',
      configuration: { apiKey: 'sk' },
      models: [picked('gpt-5.6-luna')],
    };
    await act(async () => {
      await result.current.run({ ...request, extraFields: { extraField: 'first' } });
    });
    await act(async () => {
      await result.current.run({ ...request, extraFields: { extraField: 'changed' } }, { merge: true });
    });
    expect(api.batchAddModels.mock.calls[1][0]).toMatchObject({ connectionId: 'conn-1', extraField: 'first' });
  });

  it('says it keeps a saved connection until reset, whatever its rows say later', async () => {
    api.batchAddModels.mockImplementationOnce(async (_body: unknown, options: SSEStreamingOptions) => {
      options.onEvent({ event: 'progress', data: { model: 'gpt-5.6-luna', status: 'healthy' } });
      options.onEvent({ event: 'done', data: { connectionId: 'conn-1', saved: 1, aborted: false } });
    });
    api.batchAddModels.mockImplementationOnce(async (_body: unknown, options: SSEStreamingOptions) => {
      options.onError(new Error('network down'));
    });
    const { result } = renderHook(() => useBatchAddModels());
    const request = { modelType: 'llm', provider: 'openAI', configuration: { apiKey: 'sk' }, models: [picked('gpt-5.6-luna')] };
    expect(result.current.savedConnection).toBe(false);
    await act(async () => {
      await result.current.run(request);
    });
    expect(result.current.savedConnection).toBe(true);
    await act(async () => {
      await result.current.run(request, { merge: true });
    });
    expect(result.current.rows.every((row) => row.status === 'failed')).toBe(true);
    expect(result.current.savedConnection).toBe(true);
    act(() => result.current.reset());
    expect(result.current.savedConnection).toBe(false);
  });
});
