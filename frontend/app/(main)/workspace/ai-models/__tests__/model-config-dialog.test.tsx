import '@/lib/__tests__/test-i18n';
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import type { SSEStreamingOptions } from '@/lib/api/streaming';
import type { AIModelProvider, ConfiguredModel } from '../types';
import { ErrorType } from '@/lib/api/api-error';

const api = vi.hoisted(() => ({
  addProvider: vi.fn(),
  batchAddModels: vi.fn(),
  discoverModels: vi.fn(),
  prepareModel: vi.fn(),
  updateProvider: vi.fn(),
}));
vi.mock('../api', () => ({ AIModelsApi: api }));

const toastMock = vi.hoisted(() => ({
  loading: vi.fn(() => 'toast-1'),
  update: vi.fn(),
  dismiss: vi.fn(),
  success: vi.fn(),
  error: vi.fn(),
}));
vi.mock('@/lib/store/toast-store', () => ({ toast: toastMock }));
vi.mock('@/lib/hooks/use-secret-reveal-available', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/hooks/use-secret-reveal-available')>();
  return { ...actual, useSecretRevealAvailable: () => false };
});

import { ModelConfigDialog } from '../components/model-config-dialog';

const field = (name: string, extra: Record<string, unknown>) => ({
  name,
  displayName: name,
  fieldType: 'TEXT',
  required: false,
  ...extra,
});

const MANUAL_PROVIDER = {
  providerId: 'azureAI',
  name: 'Azure AI Foundry',
  description: '',
  capabilities: ['text_generation'],
  iconPath: '',
  color: '#000',
  discovery: { mode: 'manual', requiredFields: [] },
  fields: {
    text_generation: [
      field('modelFriendlyName', { placeholder: 'Friendly name' }),
      field('apiKey', { fieldType: 'PASSWORD', required: true, placeholder: 'API key' }),
      field('model', { required: true, placeholder: 'Model id' }),
      field('contextLength', { fieldType: 'NUMBER', displayName: 'Context Length', placeholder: 'e.g. 128000' }),
      field('isReasoning', { fieldType: 'BOOLEAN', displayName: 'Reasoning', defaultValue: true }),
      field('isMultimodal', { fieldType: 'BOOLEAN', displayName: 'Multimodal', defaultValue: true }),
    ],
  },
} as unknown as AIModelProvider;

const LOCAL_EMBEDDING_PROVIDER = {
  providerId: 'sentenceTransformers',
  name: 'Sentence Transformers',
  description: '',
  capabilities: ['embedding'],
  iconPath: '',
  color: '#000',
  discovery: { mode: 'manual', requiredFields: [] },
  fields: {
    embedding: [field('model', { required: true, placeholder: 'Model id' })],
  },
} as unknown as AIModelProvider;

function renderDialog(
  onClose = vi.fn(),
  onSaved = vi.fn(),
  props: Partial<React.ComponentProps<typeof ModelConfigDialog>> = {},
) {
  render(
    <Theme>
      <ModelConfigDialog
        open
        mode="add"
        provider={MANUAL_PROVIDER}
        capability="text_generation"
        editModel={null}
        onClose={onClose}
        onSaved={onSaved}
        {...props}
      />
    </Theme>,
  );
  return { onClose, onSaved };
}

function addModelIds(ids: string[]) {
  const input = screen.getByRole('combobox', { name: 'model' });
  for (const id of ids) {
    fireEvent.change(input, { target: { value: id } });
    fireEvent.keyDown(input, { key: 'Enter' });
  }
}

// jsdom has no layout, so it does not implement scrollIntoView.
const scrollIntoView = vi.fn();

beforeEach(() => {
  for (const mock of Object.values(api)) mock.mockReset();
  for (const mock of Object.values(toastMock)) mock.mockClear();
  scrollIntoView.mockClear();
  Element.prototype.scrollIntoView = scrollIntoView;
});

afterEach(cleanup);

describe('ModelConfigDialog without a model list', () => {
  it('saves one typed model through the single-model path with the form flags', async () => {
    api.addProvider.mockResolvedValue({});
    const { onClose } = renderDialog();

    expect(
      screen.getByText('Type a model name and press Enter. Add several to save them together.'),
    ).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Fetch models' })).toBeNull();

    fireEvent.change(screen.getByPlaceholderText('API key'), { target: { value: 'sk-1' } });
    addModelIds(['gpt-4o-2024']);
    fireEvent.click(screen.getAllByRole('switch')[0]);
    fireEvent.click(screen.getByRole('button', { name: 'Add model' }));

    await waitFor(() => expect(api.addProvider).toHaveBeenCalledTimes(1));
    expect(toastMock.loading).toHaveBeenCalledWith('Checking gpt-4o-2024 with Azure AI Foundry…', {
      description: 'Each model gets a short test call. This usually takes under a minute.',
    });
    await waitFor(() => expect(toastMock.dismiss).toHaveBeenCalledWith('toast-1'));
    await waitFor(() => expect(scrollIntoView).toHaveBeenCalled());
    expect(api.addProvider.mock.calls[0][0]).toMatchObject({
      provider: 'azureAI',
      configuration: { apiKey: 'sk-1', model: 'gpt-4o-2024' },
      isReasoning: false,
      isMultimodal: true,
    });
    expect(api.batchAddModels).not.toHaveBeenCalled();
    await waitFor(() => expect(onClose).toHaveBeenCalled());
  });

  it('keeps the typed model when more ids are added and sends per-model flags', async () => {
    api.batchAddModels.mockImplementation(
      async (body: { models: { model: string }[] }, options: SSEStreamingOptions) => {
        for (const item of body.models) {
          options.onEvent({ event: 'progress', data: { model: item.model, status: 'healthy' } });
        }
        options.onEvent({
          event: 'done',
          data: { connectionId: '7b7c4f62-2f5c-4c55-9a55-1f3f7c1d2f10', saved: body.models.length, aborted: false },
        });
      },
    );
    const { onClose, onSaved } = renderDialog();

    fireEvent.change(screen.getByPlaceholderText('API key'), { target: { value: 'sk-1' } });
    fireEvent.change(screen.getByPlaceholderText('Friendly name'), { target: { value: 'Model A' } });
    addModelIds(['model-a']);
    fireEvent.click(screen.getAllByRole('switch')[0]);

    addModelIds(['model-b']);

    expect(screen.queryByPlaceholderText('Friendly name')).toBeNull();
    expect(screen.getByRole('switch', { name: 'Reasoning for model-a' }).getAttribute('aria-checked')).toBe('false');
    expect(screen.getByRole('switch', { name: 'Multimodal for model-a' }).getAttribute('aria-checked')).toBe('true');

    fireEvent.click(screen.getByRole('switch', { name: 'Reasoning for model-b' }));
    fireEvent.change(screen.getByLabelText('Context Length for model-b'), { target: { value: '64000' } });
    fireEvent.click(screen.getByRole('button', { name: 'Add model' }));

    await waitFor(() => expect(api.batchAddModels).toHaveBeenCalledTimes(1));
    const body = api.batchAddModels.mock.calls[0][0];
    expect(body.configuration).toEqual({ apiKey: 'sk-1' });
    expect(body.models).toEqual([
      expect.objectContaining({ model: 'model-a', modelFriendlyName: 'Model A', isReasoning: false, isMultimodal: true }),
      expect.objectContaining({ model: 'model-b', isReasoning: true, isMultimodal: true, contextLength: 64000 }),
    ]);
    expect(body.defaultModel).toBe('model-a');
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(onSaved).toHaveBeenCalledTimes(1);
  });

  it('keeps the failed model selected and retries it alone in the same connection', async () => {
    const connectionId = '7b7c4f62-2f5c-4c55-9a55-1f3f7c1d2f10';
    api.batchAddModels
      .mockImplementationOnce(async (_body: unknown, options: SSEStreamingOptions) => {
        options.onEvent({ event: 'progress', data: { model: 'model-a', status: 'healthy' } });
        options.onEvent({ event: 'progress', data: { model: 'model-b', status: 'failed', message: 'not deployed' } });
        options.onEvent({ event: 'done', data: { connectionId, saved: 1, aborted: false } });
      })
      .mockImplementationOnce(async (_body: unknown, options: SSEStreamingOptions) => {
        options.onEvent({ event: 'progress', data: { model: 'model-b', status: 'healthy' } });
        options.onEvent({ event: 'done', data: { connectionId, saved: 1, aborted: false } });
      });
    const { onClose } = renderDialog();

    fireEvent.change(screen.getByPlaceholderText('API key'), { target: { value: 'sk-1' } });
    addModelIds(['model-a', 'model-b']);
    fireEvent.click(screen.getByRole('button', { name: 'Add model' }));

    await screen.findByText(/not deployed/);
    expect(onClose).not.toHaveBeenCalled();
    expect(screen.queryByRole('button', { name: 'Remove model-a' })).toBeNull();
    expect(screen.getByRole('button', { name: 'Remove model-b' })).toBeTruthy();
    // One model left, so it is edited in the regular form again.
    expect(screen.getByPlaceholderText('Friendly name')).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(api.batchAddModels).toHaveBeenCalledTimes(2));
    const retry = api.batchAddModels.mock.calls[1][0];
    expect(retry.models.map((item: { model: string }) => item.model)).toEqual(['model-b']);
    expect(retry.connectionId).toBe(connectionId);
    await waitFor(() => expect(onClose).toHaveBeenCalled());
  });

  it('does not ask a retry to become the default when the type already has models', async () => {
    const connectionId = '7b7c4f62-2f5c-4c55-9a55-1f3f7c1d2f10';
    api.batchAddModels
      .mockImplementationOnce(async (_body: unknown, options: SSEStreamingOptions) => {
        options.onEvent({ event: 'progress', data: { model: 'model-a', status: 'failed', message: 'not deployed' } });
        options.onEvent({ event: 'progress', data: { model: 'model-b', status: 'healthy' } });
        options.onEvent({ event: 'done', data: { connectionId, saved: 1, aborted: false } });
      })
      .mockImplementationOnce(async (_body: unknown, options: SSEStreamingOptions) => {
        options.onEvent({ event: 'progress', data: { model: 'model-a', status: 'healthy' } });
        options.onEvent({ event: 'done', data: { connectionId, saved: 1, aborted: false } });
      });
    renderDialog(vi.fn(), vi.fn(), { existingModelsCount: 2 });

    fireEvent.change(screen.getByPlaceholderText('API key'), { target: { value: 'sk-1' } });
    addModelIds(['model-a', 'model-b']);
    fireEvent.click(screen.getByRole('button', { name: 'Add model' }));

    await screen.findByText(/not deployed/);
    expect(api.batchAddModels.mock.calls[0][0].defaultModel).toBeUndefined();
    expect(toastMock.loading).toHaveBeenCalledWith('Checking 2 models with Azure AI Foundry…', expect.anything());
    expect(toastMock.update).toHaveBeenLastCalledWith('toast-1', expect.objectContaining({
      variant: 'error',
      title: "1 of 2 models didn't pass the check",
    }));

    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(api.batchAddModels).toHaveBeenCalledTimes(2));
    const retry = api.batchAddModels.mock.calls[1][0];
    expect(retry.models.map((item: { model: string }) => item.model)).toEqual(['model-a']);
    expect(retry.defaultModel).toBeUndefined();
  });

  it('shows the save error when a retry request fails', async () => {
    const connectionId = '7b7c4f62-2f5c-4c55-9a55-1f3f7c1d2f10';
    api.batchAddModels
      .mockImplementationOnce(async (_body: unknown, options: SSEStreamingOptions) => {
        options.onEvent({ event: 'progress', data: { model: 'model-a', status: 'failed', message: 'not deployed' } });
        options.onEvent({ event: 'progress', data: { model: 'model-b', status: 'healthy' } });
        options.onEvent({ event: 'done', data: { connectionId, saved: 1, aborted: false } });
      })
      .mockRejectedValueOnce(new Error('network down'));
    renderDialog();

    fireEvent.change(screen.getByPlaceholderText('API key'), { target: { value: 'sk-1' } });
    addModelIds(['model-a', 'model-b']);
    fireEvent.click(screen.getByRole('button', { name: 'Add model' }));
    await screen.findByText(/not deployed/);

    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(await screen.findByText('Failed to save model configuration')).toBeTruthy();
  });

  it('prepares every picked local embedding model before the batch health checks', async () => {
    const order: string[] = [];
    api.prepareModel.mockImplementation(async (modelName: string) => {
      order.push(`prepare:${modelName}`);
      return { status: 'ready' };
    });
    api.batchAddModels.mockImplementation(async (body: { models: { model: string }[] }) => {
      order.push(`batch:${body.models.map((item) => item.model).join(',')}`);
    });
    renderDialog(vi.fn(), vi.fn(), { provider: LOCAL_EMBEDDING_PROVIDER, capability: 'embedding' });

    addModelIds(['BAAI/bge-small-en-v1.5', 'BAAI/bge-base-en-v1.5']);
    fireEvent.click(screen.getByRole('button', { name: 'Add model' }));

    await waitFor(() => expect(api.batchAddModels).toHaveBeenCalledTimes(1));
    expect(order).toEqual([
      'prepare:BAAI/bge-small-en-v1.5',
      'prepare:BAAI/bge-base-en-v1.5',
      'batch:BAAI/bge-small-en-v1.5,BAAI/bge-base-en-v1.5',
    ]);
  });

  it('keeps Azure OpenAI to one model per deployment and drops a pasted comma list', async () => {
    api.addProvider.mockResolvedValue({});
    const azure = {
      ...MANUAL_PROVIDER,
      providerId: 'azureOpenAI',
      fields: {
        text_generation: [
          ...MANUAL_PROVIDER.fields.text_generation,
          field('deploymentName', { required: true, placeholder: 'Deployment' }),
        ],
      },
    } as unknown as AIModelProvider;
    renderDialog(vi.fn(), vi.fn(), { provider: azure });

    fireEvent.change(screen.getByPlaceholderText('API key'), { target: { value: 'sk-1' } });
    fireEvent.change(screen.getByPlaceholderText('Deployment'), { target: { value: 'prod-gpt' } });
    addModelIds(['gpt-5.6-luna, extra', 'gpt-5.6-nova']);
    expect(screen.queryByRole('button', { name: 'Remove gpt-5.6-luna' })).toBeNull();
    expect(screen.getByRole('button', { name: 'Remove gpt-5.6-nova' })).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: 'Add model' }));
    await waitFor(() => expect(api.addProvider).toHaveBeenCalledTimes(1));
    expect(api.addProvider.mock.calls[0][0].configuration).toMatchObject({
      model: 'gpt-5.6-nova',
      deploymentName: 'prod-gpt',
    });
    expect(api.batchAddModels).not.toHaveBeenCalled();
  });

  const AZURE_MANUAL_PROVIDER = {
    ...MANUAL_PROVIDER,
    providerId: 'azureOpenAI',
    fields: {
      text_generation: [
        ...MANUAL_PROVIDER.fields.text_generation,
        field('deploymentName', { required: true, placeholder: 'Deployment' }),
      ],
    },
  } as unknown as AIModelProvider;

  it('keeps a typed Azure deployment name that matches the picked model when the model changes', () => {
    renderDialog(vi.fn(), vi.fn(), { provider: AZURE_MANUAL_PROVIDER });
    const deployment = screen.getByPlaceholderText('Deployment') as HTMLInputElement;

    fireEvent.change(deployment, { target: { value: 'gpt-6-luna' } });
    addModelIds(['gpt-6-luna']);
    addModelIds(['gpt-5.4-mini']);
    expect(deployment.value).toBe('gpt-6-luna');
  });

  it('fills the Azure deployment name from the model until the user types their own', async () => {
    api.addProvider.mockResolvedValue({});
    renderDialog(vi.fn(), vi.fn(), { provider: AZURE_MANUAL_PROVIDER });
    const deployment = screen.getByPlaceholderText('Deployment') as HTMLInputElement;

    addModelIds(['gpt-6-luna']);
    expect(deployment.value).toBe('gpt-6-luna');
    addModelIds(['gpt-5.4-mini']);
    expect(deployment.value).toBe('gpt-5.4-mini');

    fireEvent.change(deployment, { target: { value: 'prod-mini' } });
    addModelIds(['gpt-6-luna']);
    expect(deployment.value).toBe('prod-mini');

    fireEvent.change(screen.getByPlaceholderText('API key'), { target: { value: 'sk-1' } });
    fireEvent.click(screen.getByRole('button', { name: 'Add model' }));
    await waitFor(() => expect(api.addProvider).toHaveBeenCalledTimes(1));
    expect(api.addProvider.mock.calls[0][0].configuration).toMatchObject({
      model: 'gpt-6-luna',
      deploymentName: 'prod-mini',
    });
  });
});

const LISTING_PROVIDER = {
  ...MANUAL_PROVIDER,
  providerId: 'openAI',
  name: 'OpenAI',
  discovery: { mode: 'list', requiredFields: ['apiKey'] },
} as unknown as AIModelProvider;

describe('ModelConfigDialog with a model list', () => {
  it('loads models once the API key is filled and fills the form from the picked model', async () => {
    api.discoverModels.mockResolvedValue({
      success: true,
      supported: true,
      models: [
        {
          id: 'gpt-5-mini',
          displayName: 'gpt-5-mini',
          capabilities: ['llm'],
          contextLength: 272000,
          isReasoning: true,
          isMultimodal: false,
        },
      ],
    });
    api.addProvider.mockResolvedValue({});
    renderDialog(vi.fn(), vi.fn(), { provider: LISTING_PROVIDER });

    expect(
      screen.getByText('Fill in the connection details above to load the model list, or type a model name.'),
    ).toBeTruthy();
    fireEvent.change(screen.getByPlaceholderText('API key'), { target: { value: 'sk-1' } });

    await waitFor(() => expect(api.discoverModels).toHaveBeenCalledTimes(1));
    expect(api.discoverModels.mock.calls[0][0]).toMatchObject({
      provider: 'openAI',
      capability: 'text_generation',
      configuration: { apiKey: 'sk-1' },
    });
    expect(await screen.findByText('1 model available. Search, or type any model name.')).toBeTruthy();

    fireEvent.focus(screen.getByRole('combobox', { name: 'model' }));
    fireEvent.click(screen.getByRole('option', { name: /gpt-5-mini/ }));
    expect((screen.getByPlaceholderText('e.g. 128000') as HTMLInputElement).value).toBe('272000');

    fireEvent.click(screen.getByRole('button', { name: 'Add model' }));
    await waitFor(() => expect(api.addProvider).toHaveBeenCalledTimes(1));
    expect(api.addProvider.mock.calls[0][0]).toMatchObject({
      configuration: { apiKey: 'sk-1', model: 'gpt-5-mini' },
      isReasoning: true,
      isMultimodal: false,
      contextLength: 272000,
    });
  });
});

const LISTED_MODELS = [
  {
    id: 'gpt-5-mini',
    displayName: 'gpt-5-mini',
    capabilities: ['llm'],
    contextLength: 272000,
    isReasoning: true,
    isMultimodal: false,
  },
  {
    id: 'gpt-5.4',
    displayName: 'gpt-5.4',
    capabilities: ['llm'],
    contextLength: 128000,
    isReasoning: false,
    isMultimodal: true,
  },
];

function configuredModel(overrides: Partial<ConfiguredModel> = {}): ConfiguredModel {
  return {
    modelKey: 'llm-1',
    provider: 'openAI',
    modelType: 'llm',
    configuration: { model: 'gpt-5-mini' },
    configuredFields: ['apiKey', 'model'],
    isDefault: true,
    isMultimodal: false,
    isReasoning: true,
    contextLength: 128000,
    modelFriendlyName: 'Mini',
    ...overrides,
  };
}

/** Listing only needs the endpoint here, but the form asks for an API key as well. */
function endpointProvider(apiKeyRequired: boolean) {
  return {
    ...MANUAL_PROVIDER,
    providerId: 'openAICompatible',
    name: 'OpenAI Compatible',
    discovery: { mode: 'list', requiredFields: ['endpoint'] },
    fields: {
      text_generation: [
        field('endpoint', { fieldType: 'URL', required: true, placeholder: 'Endpoint' }),
        ...MANUAL_PROVIDER.fields.text_generation.map((f) =>
          f.name === 'apiKey' ? { ...f, required: apiKeyRequired } : f,
        ),
      ],
    },
  } as unknown as AIModelProvider;
}

describe('ModelConfigDialog listing models from an endpoint', () => {
  const settle = () => new Promise((done) => setTimeout(done, 700));
  const type = (placeholder: string, value: string) =>
    fireEvent.change(screen.getByPlaceholderText(placeholder), { target: { value } });

  it('waits for the API key the form requires before listing', async () => {
    api.discoverModels.mockResolvedValue({ success: true, supported: true, models: LISTED_MODELS });
    renderDialog(vi.fn(), vi.fn(), { provider: endpointProvider(true) });

    type('Endpoint', 'https://llm.example.com/v1');
    await settle();
    expect(api.discoverModels).not.toHaveBeenCalled();
    expect(
      screen.getByText('Fill in the connection details above to load the model list, or type a model name.'),
    ).toBeTruthy();

    type('API key', 'sk-1');
    await waitFor(() => expect(api.discoverModels).toHaveBeenCalledTimes(1));
    expect(api.discoverModels.mock.calls[0][0].configuration).toMatchObject({
      endpoint: 'https://llm.example.com/v1',
      apiKey: 'sk-1',
    });
    expect(await screen.findByText('2 models available. Search, or type any model name.')).toBeTruthy();
  });

  it('lists again with the corrected key and drops the list when the key is cleared', async () => {
    api.discoverModels.mockResolvedValueOnce({
      success: false,
      supported: true,
      models: [],
      errorCode: 'auth_error',
      message: 'The provider rejected these credentials.',
    });
    api.discoverModels.mockResolvedValue({ success: true, supported: true, models: LISTED_MODELS });
    renderDialog(vi.fn(), vi.fn(), { provider: endpointProvider(true) });

    type('Endpoint', 'https://llm.example.com/v1');
    type('API key', 'sk-wrong');
    expect(await screen.findByText(/The provider rejected these credentials/)).toBeTruthy();

    type('API key', 'sk-right');
    await waitFor(() => expect(api.discoverModels).toHaveBeenCalledTimes(2));
    expect(api.discoverModels.mock.calls[1][0].configuration).toMatchObject({ apiKey: 'sk-right' });
    expect(await screen.findByText('2 models available. Search, or type any model name.')).toBeTruthy();
    expect(screen.queryByText(/The provider rejected these credentials/)).toBeNull();

    type('API key', '');
    expect(screen.queryByText('2 models available. Search, or type any model name.')).toBeNull();
    await settle();
    expect(api.discoverModels).toHaveBeenCalledTimes(2);
  });

  it('lists without an optional API key and lists again once one is added', async () => {
    api.discoverModels.mockResolvedValue({ success: true, supported: true, models: LISTED_MODELS });
    renderDialog(vi.fn(), vi.fn(), { provider: endpointProvider(false) });

    type('Endpoint', 'http://localhost:1234/v1');
    await waitFor(() => expect(api.discoverModels).toHaveBeenCalledTimes(1));
    expect(api.discoverModels.mock.calls[0][0].configuration).not.toHaveProperty('apiKey');

    type('API key', 'sk-1');
    await waitFor(() => expect(api.discoverModels).toHaveBeenCalledTimes(2));
    expect(api.discoverModels.mock.calls[1][0].configuration).toMatchObject({ apiKey: 'sk-1' });
  });

  it('lists a saved model from its stored key and again when the key is replaced', async () => {
    api.discoverModels.mockResolvedValue({ success: true, supported: true, models: LISTED_MODELS });
    renderDialog(vi.fn(), vi.fn(), {
      mode: 'edit',
      provider: endpointProvider(true),
      editModel: configuredModel({
        provider: 'openAICompatible',
        configuredFields: ['endpoint', 'apiKey', 'model'],
      }),
    });
    await waitFor(() => expect(api.discoverModels).toHaveBeenCalledTimes(1));
    expect(api.discoverModels.mock.calls[0][0].configuration).not.toHaveProperty('apiKey');

    const [, apiKey] = screen.getAllByPlaceholderText('Saved — leave blank to keep');
    fireEvent.change(apiKey, { target: { value: 'sk-new' } });
    await waitFor(() => expect(api.discoverModels).toHaveBeenCalledTimes(2));
    expect(api.discoverModels.mock.calls[1][0].configuration).toMatchObject({ apiKey: 'sk-new' });
  });

  it('shows a fixed list without waiting for the API key, and does not reload it for the key', async () => {
    api.discoverModels.mockResolvedValue({ success: true, supported: true, models: LISTED_MODELS });
    renderDialog(vi.fn(), vi.fn(), {
      provider: { ...MANUAL_PROVIDER, discovery: { mode: 'list', requiredFields: [] } } as unknown as AIModelProvider,
    });
    await waitFor(() => expect(api.discoverModels).toHaveBeenCalledTimes(1));

    type('API key', 'sk-1');
    await settle();
    expect(api.discoverModels).toHaveBeenCalledTimes(1);
  });

  it('lists Bedrock models again when the secret key changes', async () => {
    api.discoverModels.mockResolvedValue({ success: true, supported: true, models: LISTED_MODELS });
    renderDialog(vi.fn(), vi.fn(), {
      provider: {
        ...MANUAL_PROVIDER,
        providerId: 'bedrock',
        discovery: { mode: 'list', requiredFields: ['region'] },
        fields: {
          text_generation: [
            field('region', { required: true, placeholder: 'Region' }),
            field('awsAccessKeyId', { placeholder: 'Access key' }),
            field('awsAccessSecretKey', { fieldType: 'PASSWORD', placeholder: 'Secret key' }),
            field('model', { required: true, placeholder: 'Model id' }),
          ],
        },
      } as unknown as AIModelProvider,
    });
    type('Region', 'us-east-1');
    type('Access key', 'AKIA1');
    await waitFor(() => expect(api.discoverModels).toHaveBeenCalledTimes(1));

    type('Secret key', 'shh');
    await waitFor(() => expect(api.discoverModels).toHaveBeenCalledTimes(2));
    expect(api.discoverModels.mock.calls[1][0].configuration).toMatchObject({ awsAccessSecretKey: 'shh' });
  });
});

describe('ModelConfigDialog on edit with a model list', () => {
  it('loads the same model list from stored credentials and keeps the current model selected', async () => {
    api.discoverModels.mockResolvedValue({ success: true, supported: true, models: LISTED_MODELS });
    renderDialog(vi.fn(), vi.fn(), {
      mode: 'edit',
      provider: LISTING_PROVIDER,
      editModel: configuredModel(),
    });

    expect(screen.getByRole('button', { name: 'Remove gpt-5-mini' })).toBeTruthy();
    await waitFor(() => expect(api.discoverModels).toHaveBeenCalledTimes(1));
    expect(api.discoverModels.mock.calls[0][0]).toMatchObject({
      provider: 'openAI',
      capability: 'text_generation',
      modelKey: 'llm-1',
    });
    expect(await screen.findByText('2 models available. Search, or type any model name.')).toBeTruthy();

    fireEvent.focus(screen.getByRole('combobox', { name: 'model' }));
    expect(screen.getByRole('option', { name: /gpt-5-mini/ })).toBeTruthy();
    expect(screen.getByRole('option', { name: /gpt-5.4/ })).toBeTruthy();
    expect((screen.getByPlaceholderText('e.g. 128000') as HTMLInputElement).value).toBe('128000');
  });

  function renderAzureEdit() {
    api.discoverModels.mockResolvedValue({ success: true, supported: true, models: LISTED_MODELS });
    api.updateProvider.mockResolvedValue({});
    const azure = {
      ...LISTING_PROVIDER,
      providerId: 'azureOpenAI',
      name: 'Azure OpenAI',
      discovery: { mode: 'list', requiredFields: ['apiKey', 'endpoint'] },
      fields: {
        text_generation: [
          ...LISTING_PROVIDER.fields.text_generation,
          field('endpoint', { required: true, placeholder: 'Endpoint' }),
          field('deploymentName', { required: true, placeholder: 'Deployment' }),
        ],
      },
    } as unknown as AIModelProvider;
    renderDialog(vi.fn(), vi.fn(), {
      mode: 'edit',
      provider: azure,
      editModel: configuredModel({
        provider: 'azureOpenAI',
        configuration: { model: 'gpt-5-mini' },
        configuredFields: ['apiKey', 'endpoint', 'model', 'deploymentName'],
      }),
    });
  }

  function pickListed(name: RegExp) {
    fireEvent.focus(screen.getByRole('combobox', { name: 'model' }));
    fireEvent.click(screen.getByRole('option', { name }));
  }

  async function savedConfiguration(): Promise<Record<string, unknown>> {
    fireEvent.click(screen.getByRole('button', { name: 'Update model' }));
    await waitFor(() => expect(api.updateProvider).toHaveBeenCalledTimes(1));
    return (api.updateProvider.mock.calls[0][2] as { configuration: Record<string, unknown> }).configuration;
  }

  it('moves the Azure deployment to a newly picked model instead of keeping the old model\'s', async () => {
    renderAzureEdit();

    await waitFor(() => expect(api.discoverModels).toHaveBeenCalledTimes(1));
    expect(api.discoverModels.mock.calls[0][0]).toMatchObject({
      provider: 'azureOpenAI',
      modelKey: 'llm-1',
    });
    expect(screen.queryByPlaceholderText('Deployment')).toBeNull();

    pickListed(/gpt-5.4/);
    expect(screen.getByRole('button', { name: 'Remove gpt-5.4' })).toBeTruthy();

    const configuration = await savedConfiguration();
    expect(configuration).toMatchObject({ model: 'gpt-5.4', deploymentName: 'gpt-5.4' });
    expect(configuration).not.toHaveProperty('apiKey');
  });

  it('keeps the stored Azure deployment when the stored model is picked back', async () => {
    renderAzureEdit();
    await waitFor(() => expect(api.discoverModels).toHaveBeenCalledTimes(1));

    pickListed(/gpt-5.4/);
    pickListed(/gpt-5-mini/);

    const configuration = await savedConfiguration();
    expect(configuration).toMatchObject({ model: 'gpt-5-mini' });
    expect(configuration).not.toHaveProperty('deploymentName');
  });
});

describe('ModelConfigDialog when the health check rejects an edit', () => {
  it("shows the provider's reason and scrolls it into view", async () => {
    api.discoverModels.mockResolvedValue({ success: true, supported: true, models: LISTED_MODELS });
    const reason =
      'OpenAI turned down the test call for gpt-5.4 because of a rate limit or an exhausted quota. ' +
      'OpenAI said: "You exceeded your current quota, please check your plan and billing details."';
    api.updateProvider.mockRejectedValue({ type: ErrorType.VALIDATION_ERROR, message: reason, statusCode: 400 });
    renderDialog(vi.fn(), vi.fn(), {
      mode: 'edit',
      provider: LISTING_PROVIDER,
      editModel: configuredModel(),
    });
    await waitFor(() => expect(api.discoverModels).toHaveBeenCalledTimes(1));

    fireEvent.click(screen.getByRole('button', { name: 'Update model' }));

    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toBe(reason);
    await waitFor(() => expect(scrollIntoView.mock.contexts).toContain(alert));
  });
});

describe('ModelConfigDialog while the model list is loading', () => {
  function deferredDiscovery() {
    let resolve: (value: unknown) => void = () => undefined;
    api.discoverModels.mockReturnValue(new Promise((done) => { resolve = done; }));
    return (models: unknown[]) => resolve({ success: true, supported: true, models });
  }

  it('does not turn a half-typed search into a model when the field loses focus', async () => {
    deferredDiscovery();
    renderDialog(vi.fn(), vi.fn(), { provider: LISTING_PROVIDER });
    fireEvent.change(screen.getByPlaceholderText('API key'), { target: { value: 'sk-1' } });

    const input = screen.getByRole('combobox', { name: 'model' });
    fireEvent.focus(input);
    fireEvent.change(input, { target: { value: 'gpt' } });
    fireEvent.blur(input);
    expect(screen.queryByRole('button', { name: 'Remove gpt' })).toBeNull();

    await waitFor(() => expect(api.discoverModels).toHaveBeenCalledTimes(1));
    fireEvent.blur(input);
    expect(screen.queryByRole('button', { name: 'Remove gpt' })).toBeNull();
  });

  it('fills a model typed before the list arrives from what the provider reports', async () => {
    const resolve = deferredDiscovery();
    renderDialog(vi.fn(), vi.fn(), { provider: LISTING_PROVIDER });
    fireEvent.change(screen.getByPlaceholderText('API key'), { target: { value: 'sk-1' } });
    addModelIds(['gpt-5-mini']);
    await waitFor(() => expect(api.discoverModels).toHaveBeenCalledTimes(1));
    expect(screen.getByRole('switch', { name: 'Multimodal' }).getAttribute('aria-checked')).toBe('true');

    resolve([
      {
        id: 'gpt-5-mini',
        displayName: 'gpt-5-mini',
        capabilities: ['llm'],
        contextLength: 272000,
        isReasoning: true,
        isMultimodal: false,
      },
    ]);

    await waitFor(() =>
      expect((screen.getByPlaceholderText('e.g. 128000') as HTMLInputElement).value).toBe('272000'),
    );
    expect(screen.getByRole('switch', { name: 'Multimodal' }).getAttribute('aria-checked')).toBe('false');
  });

  it('keeps settings changed in the form before the id was added', async () => {
    const resolve = deferredDiscovery();
    renderDialog(vi.fn(), vi.fn(), { provider: LISTING_PROVIDER });
    fireEvent.change(screen.getByPlaceholderText('API key'), { target: { value: 'sk-1' } });
    fireEvent.click(screen.getByRole('switch', { name: 'Multimodal' }));
    fireEvent.change(screen.getByPlaceholderText('e.g. 128000'), { target: { value: '16000' } });
    addModelIds(['gpt-5-mini']);
    await waitFor(() => expect(api.discoverModels).toHaveBeenCalledTimes(1));

    resolve([
      { id: 'gpt-5-mini', displayName: 'gpt-5-mini', capabilities: ['llm'], contextLength: 272000, isMultimodal: true },
    ]);
    expect(await screen.findByText('1 model available. Search, or type any model name.')).toBeTruthy();

    expect(screen.getByRole('switch', { name: 'Multimodal' }).getAttribute('aria-checked')).toBe('false');
    expect((screen.getByPlaceholderText('e.g. 128000') as HTMLInputElement).value).toBe('16000');
  });

  it('does not keep a search as a model for a search provider between searches', async () => {
    api.discoverModels.mockResolvedValue({ success: true, supported: true, models: [] });
    const searching = {
      ...MANUAL_PROVIDER,
      providerId: 'huggingFace',
      discovery: { mode: 'search', requiredFields: [] },
    } as unknown as AIModelProvider;
    renderDialog(vi.fn(), vi.fn(), { provider: searching });
    await waitFor(() => expect(api.discoverModels).toHaveBeenCalledTimes(1));

    const input = screen.getByRole('combobox', { name: 'model' });
    fireEvent.focus(input);
    fireEvent.change(input, { target: { value: 'bge' } });
    fireEvent.blur(input);

    expect(screen.queryByRole('button', { name: 'Remove bge' })).toBeNull();
  });
});

// The provider's own per-minute limits for an embedding model (`configuration.rateLimit`).
describe('ModelConfigDialog rate limit inputs', () => {
  const REMOTE_EMBEDDING_PROVIDER = {
    providerId: 'openAI',
    name: 'OpenAI',
    description: '',
    capabilities: ['embedding'],
    iconPath: '',
    color: '#000',
    discovery: { mode: 'manual', requiredFields: [] },
    fields: {
      embedding: [
        field('apiKey', { fieldType: 'PASSWORD', required: true, placeholder: 'API key' }),
        field('model', { required: true, placeholder: 'Model id' }),
      ],
    },
  } as unknown as AIModelProvider;

  const stored = (rateLimit?: unknown): ConfiguredModel => ({
    modelKey: 'emb-1',
    provider: 'openAI',
    modelType: 'embedding',
    isDefault: true,
    configuration: { model: 'text-embedding-3-small', ...(rateLimit === undefined ? {} : { rateLimit }) },
    configuredFields: ['apiKey', 'model'],
  });

  const renderEdit = (rateLimit?: unknown, provider: AIModelProvider = REMOTE_EMBEDDING_PROVIDER) =>
    renderDialog(vi.fn(), vi.fn(), {
      mode: 'edit',
      provider,
      capability: 'embedding',
      editModel: stored(rateLimit),
    });

  const rpm = () => screen.getByLabelText('Requests per minute (RPM)') as HTMLInputElement;
  const tpm = () => screen.getByLabelText('Tokens per minute (TPM)') as HTMLInputElement;
  const type = (input: HTMLInputElement, text: string) => fireEvent.change(input, { target: { value: text } });
  const update = async () => {
    fireEvent.click(screen.getByRole('button', { name: 'Update model' }));
    await waitFor(() => expect(api.updateProvider).toHaveBeenCalledTimes(1));
    return (api.updateProvider.mock.calls[0][2] as { configuration: Record<string, unknown> }).configuration;
  };

  beforeEach(() => api.updateProvider.mockResolvedValue({}));

  it('pre-fills both inputs from the stored limit', () => {
    renderEdit({ requestsPerMinute: 3000, tokensPerMinute: 1000000 });
    expect(rpm().value).toBe('3000');
    expect(tpm().value).toBe('1000000');
  });

  it('leaves rateLimit out of the update when neither input was touched', async () => {
    renderEdit({ requestsPerMinute: 3000, tokensPerMinute: 1000000 });
    expect(await update()).not.toHaveProperty('rateLimit');
  });

  it('sends both keys when one input is touched', async () => {
    renderEdit({ requestsPerMinute: 3000, tokensPerMinute: 1000000 });
    type(rpm(), '5000');
    expect((await update()).rateLimit).toEqual({ requestsPerMinute: 5000, tokensPerMinute: 1000000 });
  });

  it('sends null for a key that was emptied while the other stays', async () => {
    renderEdit({ requestsPerMinute: 3000, tokensPerMinute: 1000000 });
    type(tpm(), '');
    expect((await update()).rateLimit).toEqual({ requestsPerMinute: 3000, tokensPerMinute: null });
  });

  it('sends null, which clears the limit, when both inputs are emptied', async () => {
    renderEdit({ requestsPerMinute: 3000, tokensPerMinute: 1000000 });
    type(rpm(), '');
    type(tpm(), '');
    expect((await update()).rateLimit).toBeNull();
  });

  it('sends a first limit on a model that had none', async () => {
    renderEdit();
    expect(rpm().value).toBe('');
    type(tpm(), '2000000');
    expect((await update()).rateLimit).toEqual({ requestsPerMinute: null, tokensPerMinute: 2000000 });
  });

  it.each([['fast'], [3000], [true], [[1, 2]], [{ requestsPerMinute: 'many', tokensPerMinute: 1.5 }]])(
    'renders empty inputs for a malformed stored value (%j) and keeps it out of the update',
    async (bad) => {
      renderEdit(bad);
      expect(rpm().value).toBe('');
      expect(tpm().value).toBe('');
      expect(await update()).not.toHaveProperty('rateLimit');
    },
  );

  it('sends rateLimit shared with the connection when several models are added at once', async () => {
    api.batchAddModels.mockImplementation(async (body: { models: { model: string }[] }, options: SSEStreamingOptions) => {
      for (const item of body.models) options.onEvent({ event: 'progress', data: { model: item.model, status: 'healthy' } });
      options.onEvent({ event: 'done', data: { connectionId: '7b7c4f62-2f5c-4c55-9a55-1f3f7c1d2f10', saved: 2, aborted: false } });
    });
    renderDialog(vi.fn(), vi.fn(), { provider: REMOTE_EMBEDDING_PROVIDER, capability: 'embedding' });
    fireEvent.change(screen.getByPlaceholderText('API key'), { target: { value: 'sk-1' } });
    addModelIds(['emb-a', 'emb-b']);
    type(rpm(), '3000');
    fireEvent.click(screen.getByRole('button', { name: 'Add model' }));
    await waitFor(() => expect(api.batchAddModels).toHaveBeenCalledTimes(1));
    expect(api.batchAddModels.mock.calls[0][0].configuration).toEqual({
      apiKey: 'sk-1',
      rateLimit: { requestsPerMinute: 3000, tokensPerMinute: null },
    });
  });

  it('does not retry a failed model while the rate limit inputs hold something that is not a number', async () => {
    api.batchAddModels.mockImplementationOnce(async (_body: unknown, options: SSEStreamingOptions) => {
      options.onEvent({ event: 'progress', data: { model: 'emb-a', status: 'healthy' } });
      options.onEvent({ event: 'progress', data: { model: 'emb-b', status: 'failed', message: 'not deployed' } });
      options.onEvent({ event: 'done', data: { connectionId: '7b7c4f62-2f5c-4c55-9a55-1f3f7c1d2f10', saved: 1, aborted: false } });
    });
    renderDialog(vi.fn(), vi.fn(), { provider: REMOTE_EMBEDDING_PROVIDER, capability: 'embedding' });
    fireEvent.change(screen.getByPlaceholderText('API key'), { target: { value: 'sk-1' } });
    addModelIds(['emb-a', 'emb-b']);
    type(rpm(), '3000');
    fireEvent.click(screen.getByRole('button', { name: 'Add model' }));
    await screen.findByText(/not deployed/);
    type(rpm(), 'abc');
    const retry = screen.getByRole('button', { name: 'Retry' }) as HTMLButtonElement;
    expect(retry.disabled).toBe(true);
    fireEvent.click(retry);
    expect(api.batchAddModels).toHaveBeenCalledTimes(1); // the half-typed limit was not sent as "no limit"
  });

  it('sends rateLimit when adding one model, and leaves it out when untouched', async () => {
    renderDialog(vi.fn(), vi.fn(), { provider: REMOTE_EMBEDDING_PROVIDER, capability: 'embedding' });
    fireEvent.change(screen.getByPlaceholderText('API key'), { target: { value: 'sk-1' } });
    addModelIds(['emb-a']);
    fireEvent.click(screen.getByRole('button', { name: 'Add model' }));
    await waitFor(() => expect(api.addProvider).toHaveBeenCalledTimes(1));
    expect(api.addProvider.mock.calls[0][0].configuration).not.toHaveProperty('rateLimit');
  });

  it('does not render the inputs for a text model, or for a built-in embedding provider', () => {
    renderDialog(vi.fn(), vi.fn(), { mode: 'edit', provider: MANUAL_PROVIDER, capability: 'text_generation', editModel: stored() });
    expect(screen.queryByLabelText('Requests per minute (RPM)')).toBeNull();
    cleanup();
    renderEdit(undefined, LOCAL_EMBEDDING_PROVIDER);
    expect(screen.queryByLabelText('Requests per minute (RPM)')).toBeNull();
    expect(screen.queryByLabelText('Tokens per minute (TPM)')).toBeNull();
  });

  describe('a very low limit', () => {
    it('shows a warning below 60 requests per minute, and saving still works', async () => {
      renderEdit({ requestsPerMinute: 3000, tokensPerMinute: 1000000 });
      expect(screen.queryByTestId('ai-model-rate-limit-warning')).toBeNull();
      type(rpm(), '30');
      expect(screen.getByTestId('ai-model-rate-limit-warning').textContent).toContain('Below 60 requests per minute');
      expect((screen.getByRole('button', { name: 'Update model' }) as HTMLButtonElement).disabled).toBe(false);
      expect((await update()).rateLimit).toEqual({ requestsPerMinute: 30, tokensPerMinute: 1000000 });
    });

    it('shows a warning below 10,000 tokens per minute naming the largest chunk, and saving still works', async () => {
      renderEdit();
      type(tpm(), '8000');
      const warning = screen.getByTestId('ai-model-rate-limit-warning').textContent ?? '';
      expect(warning).toContain('Below 10,000 tokens per minute');
      // 60 seconds of 85% of 8000 tokens per minute = 6800
      expect(warning).toContain('about 6,800 tokens');
      expect(warning).toContain('60 seconds');
      expect((await update()).rateLimit).toEqual({ requestsPerMinute: null, tokensPerMinute: 8000 });
    });

    it('shows no warning at the floor itself', () => {
      renderEdit();
      type(rpm(), '60');
      type(tpm(), '10000');
      expect(screen.queryByTestId('ai-model-rate-limit-warning')).toBeNull();
    });
  });

  it.each([['0'], ['-5'], ['1.5'], ['abc'], ['1000000001'], ['1e3']])(
    'refuses to save %s, and says why',
    (text) => {
      renderEdit();
      type(rpm(), text);
      expect(screen.getByRole('alert').textContent).toContain('Enter a whole number from 1 to 1,000,000,000');
      expect((screen.getByRole('button', { name: 'Update model' }) as HTMLButtonElement).disabled).toBe(true);
    },
  );
});

describe('adding several models with a sign-in that takes no key', () => {
  const provider = {
    ...MANUAL_PROVIDER,
    fields: {
      text_generation: [
        field('authMethod', { defaultValue: 'apiKey', placeholder: 'Sign-in' }),
        field('apiKey', {
          fieldType: 'PASSWORD',
          isSecret: true,
          placeholder: 'API key',
          showWhen: { field: 'authMethod', equals: 'apiKey' },
        }),
        field('model', { required: true, placeholder: 'Model id' }),
      ],
    },
  } as unknown as AIModelProvider;

  it('leaves out the key typed before the sign-in was changed', async () => {
    api.batchAddModels.mockImplementation(async (body: { models: { model: string }[] }, options: SSEStreamingOptions) => {
      for (const item of body.models) options.onEvent({ event: 'progress', data: { model: item.model, status: 'healthy' } });
      options.onEvent({ event: 'done', data: { connectionId: '7b7c4f62-2f5c-4c55-9a55-1f3f7c1d2f10', saved: 2, aborted: false } });
    });
    renderDialog(vi.fn(), vi.fn(), { provider });
    fireEvent.change(screen.getByPlaceholderText('API key'), { target: { value: 'sk-1' } });
    fireEvent.change(screen.getByPlaceholderText('Sign-in'), { target: { value: 'entraId' } });
    addModelIds(['model-a', 'model-b']);
    fireEvent.click(screen.getByRole('button', { name: 'Add model' }));

    await waitFor(() => expect(api.batchAddModels).toHaveBeenCalledTimes(1));
    expect(api.batchAddModels.mock.calls[0][0].configuration).toEqual({ authMethod: 'entraId' });
  });
});

describe('ModelConfigDialog default reasoning effort', () => {
  const effortField = field('defaultReasoningEffort', {
    fieldType: 'SELECT',
    displayName: 'Default reasoning effort',
    placeholder: 'from the server',
    options: [
      { value: 'low', label: 'from the server' },
      { value: 'medium', label: 'Medium' },
    ],
    showWhen: { field: 'isReasoning', equals: 'true' },
  });
  const provider = {
    ...MANUAL_PROVIDER,
    fields: { text_generation: [...MANUAL_PROVIDER.fields.text_generation, effortField] },
  } as unknown as AIModelProvider;
  const effort = () => screen.queryByRole('combobox', { name: /Default reasoning effort/ });
  const saved = (defaultReasoningEffort: string) =>
    ({
      modelKey: 'k1',
      provider: 'azureAI',
      modelType: 'llm',
      isDefault: false,
      isReasoning: true,
      configuration: { model: 'm1', defaultReasoningEffort },
      configuredFields: ['apiKey', 'model', 'defaultReasoningEffort'],
    }) as unknown as ConfiguredModel;
  const pick = async (label: string, select = effort()!) => {
    fireEvent.keyDown(select, { key: 'Enter' });
    const option = await screen.findByRole('option', { name: label });
    fireEvent.keyDown(option, { key: 'Enter' });
  };
  const configurationSent = async () => {
    fireEvent.click(screen.getByRole('button', { name: 'Update model' }));
    await waitFor(() => expect(api.updateProvider).toHaveBeenCalledTimes(1));
    return api.updateProvider.mock.calls[0][2].configuration;
  };

  beforeEach(() => api.updateProvider.mockResolvedValue({}));

  it('shows with Reasoning on only', () => {
    renderDialog(vi.fn(), vi.fn(), { provider });
    expect(effort()!.textContent).toBe('Platform default');
    fireEvent.click(screen.getByRole('switch', { name: 'Reasoning' }));
    expect(effort()).toBeNull();
  });

  it('keeps an effort chosen before the model, for every model added', async () => {
    renderDialog(vi.fn(), vi.fn(), { provider });
    await pick('Low');
    addModelIds(['model-a']);
    expect(effort()!.textContent).toBe('Low');
    addModelIds(['model-b']);
    for (const id of ['model-a', 'model-b']) {
      expect(screen.getByRole('combobox', { name: `Default reasoning effort for ${id}` }).textContent).toBe('Low');
    }
  });

  it('sets the effort of each model when several are added', async () => {
    api.batchAddModels.mockResolvedValue(undefined);
    renderDialog(vi.fn(), vi.fn(), { provider });
    fireEvent.change(screen.getByPlaceholderText('API key'), { target: { value: 'sk-1' } });
    await pick('Low');
    addModelIds(['model-a', 'model-b', 'model-c']);
    const row = (id: string) => screen.queryByRole('combobox', { name: `Default reasoning effort for ${id}` });
    await pick('Medium', row('model-b')!);
    await pick('Platform default', row('model-c')!);
    fireEvent.click(screen.getByRole('switch', { name: 'Reasoning for model-a' }));
    expect(row('model-a')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Add model' }));
    await waitFor(() => expect(api.batchAddModels).toHaveBeenCalledTimes(1));
    const body = api.batchAddModels.mock.calls[0][0];
    expect(body.configuration).toEqual({ apiKey: 'sk-1' });
    expect(body.models[1].configuration).toEqual({ defaultReasoningEffort: 'medium' });
    expect(body.models[2].configuration?.defaultReasoningEffort).toBeUndefined();
  });

  it('saves the chosen effort', async () => {
    renderDialog(vi.fn(), vi.fn(), { provider, mode: 'edit', editModel: saved('') });
    await pick('Medium');
    expect((await configurationSent()).defaultReasoningEffort).toBe('medium');
  });

  it('shows the saved effort and can go back to the platform default', async () => {
    renderDialog(vi.fn(), vi.fn(), { provider, mode: 'edit', editModel: saved('low') });
    expect(effort()!.textContent).toBe('Low');
    await pick('Platform default');
    expect((await configurationSent()).defaultReasoningEffort).toBe('');
  });

  describe('typed by the admin', () => {
    const custom = {
      ...provider,
      fields: {
        text_generation: [
          ...provider.fields.text_generation!,
          field('customReasoningEffort', { displayName: 'Custom reasoning effort', showWhen: { field: 'isReasoning', equals: 'true' } }),
        ],
      },
    } as unknown as AIModelProvider;
    const typed = (id?: string) =>
      screen.queryByRole<HTMLInputElement>('textbox', { name: id ? `Custom reasoning effort for ${id}` : 'Custom reasoning effort' });
    const type = (value: string, id?: string) => fireEvent.change(typed(id)!, { target: { value } });
    const editing = (configuration: Record<string, unknown>) => ({
      provider: custom,
      mode: 'edit' as const,
      editModel: { ...saved(''), configuration: { model: 'm1', ...configuration } } as unknown as ConfiguredModel,
    });
    const update = () => screen.getByRole<HTMLButtonElement>('button', { name: 'Update model' });
    const effortsOf = ({ defaultReasoningEffort, customReasoningEffort }: Record<string, unknown>) => [defaultReasoningEffort, customReasoningEffort];

    it('is not offered where the provider has no such setting', async () => {
      renderDialog(vi.fn(), vi.fn(), { provider });
      fireEvent.keyDown(effort()!, { key: 'Enter' });
      await screen.findByRole('option', { name: 'Low' });
      expect(screen.queryByRole('option', { name: 'Custom' })).toBeNull();
    });

    it('is sent trimmed, in place of a level', async () => {
      renderDialog(vi.fn(), vi.fn(), editing({ defaultReasoningEffort: 'low' }));
      expect(typed()).toBeNull();
      await pick('Custom');
      type(' xhigh ');
      expect(effortsOf(await configurationSent())).toEqual(['', 'xhigh']);
    });

    it('waits for a valid value, and only while Reasoning is on', async () => {
      renderDialog(vi.fn(), vi.fn(), editing({}));
      expect(effort()!.textContent).toBe('Platform default');
      await pick('Custom');
      expect(update().disabled).toBe(true);
      for (const wrong of ['very high', 'None', 'x'.repeat(33)]) {
        type(wrong);
        expect(update().disabled).toBe(true);
        expect(typed()!.getAttribute('aria-invalid')).toBe('true');
      }
      fireEvent.click(screen.getByRole('switch', { name: 'Reasoning' }));
      expect(effortsOf(await configurationSent())).toEqual(['', '']);
    });

    it('opens on the saved value, and another choice replaces it', async () => {
      renderDialog(vi.fn(), vi.fn(), editing({ customReasoningEffort: 'xhigh' }));
      expect(effort()!.textContent).toBe('Custom');
      expect(typed()!.value).toBe('xhigh');
      await pick('Low');
      expect(typed()).toBeNull();
      expect(effortsOf(await configurationSent())).toEqual(['low', '']);
    });

    it('is set for each model when several are added', async () => {
      api.batchAddModels.mockResolvedValue(undefined);
      renderDialog(vi.fn(), vi.fn(), { provider: custom });
      fireEvent.change(screen.getByPlaceholderText('API key'), { target: { value: 'sk-1' } });
      await pick('Custom');
      type('xhigh');
      addModelIds(['model-a']);
      expect(typed()!.value).toBe('xhigh');
      addModelIds(['model-b', 'model-c', 'model-d']);
      const row = (id: string) => screen.getByRole('combobox', { name: `Default reasoning effort for ${id}` });
      await pick('Low', row('model-b'));
      await pick('Platform default', row('model-c'));
      type('', 'model-d');
      const add = () => screen.getByRole<HTMLButtonElement>('button', { name: 'Add model' });
      expect(add().disabled).toBe(true);
      type('minimal', 'model-d');
      fireEvent.click(add());
      await waitFor(() => expect(api.batchAddModels).toHaveBeenCalledTimes(1));
      const body = api.batchAddModels.mock.calls[0][0];
      expect(body.configuration).toEqual({ apiKey: 'sk-1' });
      expect(body.models.map((model: { configuration?: unknown }) => model.configuration ?? {})).toEqual([
        { customReasoningEffort: 'xhigh' },
        { defaultReasoningEffort: 'low' },
        {},
        { customReasoningEffort: 'minimal' },
      ]);
    });
  });
});
