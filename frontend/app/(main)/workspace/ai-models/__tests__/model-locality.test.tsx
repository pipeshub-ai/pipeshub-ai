/**
 * The model form's "Runs on this network (local)" checkbox: it maps to `locality: "local"` on the
 * single, edit and batch saves, and a `LOCALITY_NOT_PRIVATE` refusal is shown at the checkbox.
 */
import { en } from '@/lib/__tests__/test-i18n';
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import type { SSEStreamingOptions } from '@/lib/api/streaming';
import { StreamError } from '@/lib/api/stream-errors';
import { ErrorType } from '@/lib/api/api-error';
import type { AIModelProvider, ConfiguredModel } from '../types';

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
  warning: vi.fn(),
}));
vi.mock('@/lib/store/toast-store', () => ({ toast: toastMock }));
vi.mock('@/lib/hooks/use-secret-reveal-available', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/hooks/use-secret-reveal-available')>();
  return { ...actual, useSecretRevealAvailable: () => false };
});

import { ModelConfigDialog } from '../components/model-config-dialog';

const L = en.workspace.aiModels.locality;

const PROVIDER = {
  providerId: 'openAICompatible',
  name: 'OpenAI compatible',
  description: '',
  capabilities: ['text_generation'],
  iconPath: '',
  color: '#000',
  discovery: { mode: 'manual', requiredFields: [] },
  fields: {
    text_generation: [
      { name: 'endpoint', displayName: 'Endpoint', fieldType: 'URL', required: true, placeholder: 'Endpoint' },
      { name: 'model', displayName: 'model', fieldType: 'TEXT', required: true, placeholder: 'Model id' },
    ],
  },
} as unknown as AIModelProvider;

const EDIT_MODEL: ConfiguredModel = {
  modelKey: 'llm-1',
  provider: 'openAICompatible',
  modelType: 'llm',
  configuration: { endpoint: 'http://10.0.0.5:8080/v1', model: 'qwen' },
  isDefault: true,
  locality: 'local',
};

function renderDialog(props: Partial<React.ComponentProps<typeof ModelConfigDialog>> = {}) {
  const onClose = vi.fn();
  render(
    <Theme>
      <ModelConfigDialog
        open
        mode="add"
        provider={PROVIDER}
        capability="text_generation"
        editModel={null}
        onClose={onClose}
        onSaved={vi.fn()}
        {...props}
      />
    </Theme>,
  );
  return { onClose };
}

function addModelIds(ids: string[]) {
  const input = screen.getByRole('combobox', { name: 'model' });
  for (const id of ids) {
    fireEvent.change(input, { target: { value: id } });
    fireEvent.keyDown(input, { key: 'Enter' });
  }
}

const localBox = () => within(screen.getByTestId('ai-model-locality')).getByRole('checkbox');

beforeEach(() => {
  for (const mock of Object.values(api)) mock.mockReset();
  for (const mock of Object.values(toastMock)) mock.mockClear();
  Element.prototype.scrollIntoView = vi.fn();
});
afterEach(cleanup);

describe('Runs on this network (local)', () => {
  it('sends locality "local" when checked and nothing when not', async () => {
    api.addProvider.mockResolvedValue({});
    renderDialog();
    fireEvent.change(screen.getByPlaceholderText('Endpoint'), { target: { value: 'http://10.0.0.5:8080/v1' } });
    addModelIds(['qwen']);
    expect(screen.getByText(L.label)).toBeTruthy();
    expect(localBox().getAttribute('aria-checked')).toBe('false');

    fireEvent.click(localBox());
    fireEvent.click(screen.getByRole('button', { name: 'Add model' }));
    await waitFor(() => expect(api.addProvider).toHaveBeenCalledTimes(1));
    expect(api.addProvider.mock.calls[0][0]).toMatchObject({ locality: 'local' });
  });

  it('leaves locality out when the box is not checked', async () => {
    api.addProvider.mockResolvedValue({});
    renderDialog();
    fireEvent.change(screen.getByPlaceholderText('Endpoint'), { target: { value: 'http://10.0.0.5:8080/v1' } });
    addModelIds(['qwen']);
    fireEvent.click(screen.getByRole('button', { name: 'Add model' }));
    await waitFor(() => expect(api.addProvider).toHaveBeenCalledTimes(1));
    expect(api.addProvider.mock.calls[0][0]).not.toHaveProperty('locality');
  });

  it('starts checked for a local model on edit, and unchecking it removes the declaration with null', async () => {
    api.updateProvider.mockResolvedValue({});
    renderDialog({ mode: 'edit', editModel: EDIT_MODEL });
    expect(localBox().getAttribute('aria-checked')).toBe('true');

    fireEvent.click(localBox());
    fireEvent.click(screen.getByRole('button', { name: 'Update model' }));
    await waitFor(() => expect(api.updateProvider).toHaveBeenCalledTimes(1));
    // The server keeps a mark the request leaves out (while the endpoint stays local): only null removes it.
    expect(api.updateProvider.mock.calls[0][2]).toHaveProperty('locality', null);
  });

  it('leaves locality out when an unmarked model is edited without checking the box', async () => {
    api.updateProvider.mockResolvedValue({});
    renderDialog({ mode: 'edit', editModel: { ...EDIT_MODEL, locality: undefined } });
    expect(localBox().getAttribute('aria-checked')).toBe('false');

    fireEvent.click(screen.getByRole('button', { name: 'Update model' }));
    await waitFor(() => expect(api.updateProvider).toHaveBeenCalledTimes(1));
    expect(api.updateProvider.mock.calls[0][2]).not.toHaveProperty('locality');
  });

  it('warns when the server dropped the local mark after an endpoint change', async () => {
    api.updateProvider.mockResolvedValue({
      status: 'success',
      warnings: [{ code: 'LOCALITY_REMOVED', message: 'server words' }],
    });
    renderDialog({ mode: 'edit', editModel: EDIT_MODEL });
    fireEvent.click(screen.getByRole('button', { name: 'Update model' }));
    await waitFor(() => expect(toastMock.warning).toHaveBeenCalledWith(L.removed));
  });

  it('shows LOCALITY_NOT_PRIVATE at the checkbox, not as a generic error', async () => {
    api.addProvider.mockRejectedValue({
      type: ErrorType.VALIDATION_ERROR,
      statusCode: 400,
      code: 'HTTP_BAD_REQUEST',
      message: 'raw text',
      originalError: { response: { status: 400, data: { code: 'LOCALITY_NOT_PRIVATE', message: 'raw text' } } },
    });
    const { onClose } = renderDialog();
    fireEvent.change(screen.getByPlaceholderText('Endpoint'), { target: { value: 'http://203.0.113.9/v1' } });
    addModelIds(['qwen']);
    fireEvent.click(localBox());
    fireEvent.click(screen.getByRole('button', { name: 'Add model' }));

    const field = screen.getByTestId('ai-model-locality');
    expect(await within(field).findByRole('alert')).toBeTruthy();
    expect(within(field).getByText(L.notPrivate)).toBeTruthy();
    expect(screen.queryByTestId('ai-model-config-error')).toBeNull();
    expect(onClose).not.toHaveBeenCalled();

    fireEvent.click(localBox());
    expect(within(field).queryByRole('alert')).toBeNull();
  });

  it('declares every model of a batch local, and shows its refusal at the checkbox', async () => {
    api.batchAddModels.mockImplementation(async (_body: unknown, options: SSEStreamingOptions) => {
      options.onError(
        new StreamError('raw text', 400, 'HTTP_BAD_REQUEST', { body: { error: { code: 'LOCALITY_NOT_PRIVATE', message: 'raw text' } } }),
      );
    });
    renderDialog();
    fireEvent.change(screen.getByPlaceholderText('Endpoint'), { target: { value: 'http://203.0.113.9/v1' } });
    addModelIds(['qwen', 'llama']);
    fireEvent.click(localBox());
    fireEvent.click(screen.getByRole('button', { name: 'Add model' }));

    await waitFor(() => expect(api.batchAddModels).toHaveBeenCalledTimes(1));
    // The batch route takes one declaration for the shared endpoint, at the top level.
    const body = api.batchAddModels.mock.calls[0][0] as { locality?: string; models: { model: string; locality?: string }[] };
    expect(body.locality).toBe('local');
    expect(body.models.map((m) => m.model)).toEqual(['qwen', 'llama']);
    expect(body.models.some((m) => 'locality' in m)).toBe(false);
    expect(await within(screen.getByTestId('ai-model-locality')).findByText(L.notPrivate)).toBeTruthy();
  });
});
