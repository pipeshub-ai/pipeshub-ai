/**
 * The add-model form's extras slot (`AddModelFormExtras` in config.ts): what it is told, and that the request fields it
 * sets go with the single add, every batch run and its retries, never with an edit.
 */
import '@/lib/__tests__/test-i18n';
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import type { SSEStreamingOptions } from '@/lib/api/streaming';
import type { AIModelProvider, ConfiguredModel } from '../types';

const api = vi.hoisted(() => ({
  addProvider: vi.fn(),
  batchAddModels: vi.fn(),
  discoverModels: vi.fn(),
  prepareModel: vi.fn(),
  updateProvider: vi.fn(),
}));
vi.mock('../api', () => ({ AIModelsApi: api }));
vi.mock('@/lib/store/toast-store', () => ({
  toast: { loading: vi.fn(() => 't'), update: vi.fn(), dismiss: vi.fn(), success: vi.fn(), error: vi.fn(), warning: vi.fn() },
}));
vi.mock('@/lib/hooks/use-secret-reveal-available', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/hooks/use-secret-reveal-available')>()),
  useSecretRevealAvailable: () => false,
}));

type ExtrasProps = { modelType: string; becomesDefault: boolean; modelCount: number; disabled: boolean; onChange: (fields: Record<string, unknown>) => void };
const extras = vi.hoisted(() => ({ props: [] as ExtrasProps[] }));
vi.mock('@/config', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/config')>()),
  AddModelFormExtras: (props: ExtrasProps) => {
    extras.props.push(props);
    return (
      <>
        <button type="button" disabled={props.disabled} onClick={() => props.onChange({ extraField: { picked: true } })}>
          Set extra field
        </button>
        <button type="button" disabled={props.disabled} onClick={() => props.onChange({ extraField: { picked: false } })}>
          Change extra field
        </button>
      </>
    );
  },
}));

import { ModelConfigDialog } from '../components/model-config-dialog';

const PROVIDER = {
  providerId: 'openAICompatible',
  name: 'OpenAI compatible',
  description: '',
  capabilities: ['text_generation', 'embedding'],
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
};

function renderDialog(props: Partial<React.ComponentProps<typeof ModelConfigDialog>> = {}) {
  return render(
    <Theme>
      <ModelConfigDialog
        open
        mode="add"
        provider={PROVIDER}
        capability="text_generation"
        editModel={null}
        existingModelsCount={2}
        onClose={vi.fn()}
        onSaved={vi.fn()}
        {...props}
      />
    </Theme>,
  );
}

function fillForm(ids: string[]) {
  fireEvent.change(screen.getByPlaceholderText('Endpoint'), { target: { value: 'http://10.0.0.5:8080/v1' } });
  const input = screen.getByRole('combobox', { name: 'model' });
  for (const id of ids) {
    fireEvent.change(input, { target: { value: id } });
    fireEvent.keyDown(input, { key: 'Enter' });
  }
}

const lastProps = () => extras.props.at(-1);

beforeEach(() => {
  for (const mock of Object.values(api)) mock.mockReset();
  extras.props.length = 0;
  Element.prototype.scrollIntoView = vi.fn();
});
afterEach(cleanup);

describe('AddModelFormExtras', () => {
  it('is told the model type, whether the model becomes the default, and how many models are added', () => {
    renderDialog({ existingModelsCount: 0 });
    expect(lastProps()).toMatchObject({ modelType: 'llm', becomesDefault: true, modelCount: 1, disabled: false });
    fillForm(['qwen', 'llama']);
    expect(lastProps()).toMatchObject({ modelCount: 2 });
    cleanup();
    renderDialog({ existingModelsCount: 3 });
    expect(lastProps()?.becomesDefault).toBe(false);
  });

  it('sends its fields with a single add', async () => {
    api.addProvider.mockResolvedValue({});
    renderDialog();
    fillForm(['qwen']);
    fireEvent.click(screen.getByRole('button', { name: 'Set extra field' }));
    fireEvent.click(screen.getByRole('button', { name: 'Add model' }));
    await waitFor(() => expect(api.addProvider).toHaveBeenCalledTimes(1));
    expect(api.addProvider.mock.calls[0][0]).toMatchObject({ extraField: { picked: true }, modelType: 'llm' });
  });

  it('sends nothing extra when it set no fields', async () => {
    api.addProvider.mockResolvedValue({});
    renderDialog();
    fillForm(['qwen']);
    fireEvent.click(screen.getByRole('button', { name: 'Add model' }));
    await waitFor(() => expect(api.addProvider).toHaveBeenCalledTimes(1));
    expect(api.addProvider.mock.calls[0][0]).not.toHaveProperty('extraField');
  });

  it('sends its fields with a batch, and the retry of a failed model with those of the first run', async () => {
    const connectionId = '7b7c4f62-2f5c-4c55-9a55-1f3f7c1d2f10';
    api.batchAddModels
      .mockImplementationOnce(async (_body: unknown, options: SSEStreamingOptions) => {
        options.onEvent({ event: 'progress', data: { model: 'qwen', status: 'healthy' } });
        options.onEvent({ event: 'progress', data: { model: 'llama', status: 'failed', message: 'not deployed' } });
        options.onEvent({ event: 'done', data: { connectionId, saved: 1, aborted: false } });
      })
      .mockImplementationOnce(async (_body: unknown, options: SSEStreamingOptions) => {
        options.onEvent({ event: 'progress', data: { model: 'llama', status: 'healthy' } });
        options.onEvent({ event: 'done', data: { connectionId, saved: 1, aborted: false } });
      });
    renderDialog();
    fillForm(['qwen', 'llama']);
    fireEvent.click(screen.getByRole('button', { name: 'Set extra field' }));
    fireEvent.click(screen.getByRole('button', { name: 'Add model' }));
    await screen.findByText(/not deployed/);
    expect(api.batchAddModels.mock.calls[0][0]).toMatchObject({ extraField: { picked: true } });

    // The saved model was saved with the first choice; the retry joins it, so the choice can no longer change.
    expect(lastProps()?.disabled).toBe(true);
    expect(screen.getByRole('button', { name: 'Change extra field' }).hasAttribute('disabled')).toBe(true);
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(api.batchAddModels).toHaveBeenCalledTimes(2));
    expect(api.batchAddModels.mock.calls[1][0]).toMatchObject({ extraField: { picked: true }, connectionId });
  });

  it('stays locked while the saved connection is kept, even once every row has failed', async () => {
    const connectionId = '7b7c4f62-2f5c-4c55-9a55-1f3f7c1d2f10';
    api.batchAddModels
      .mockImplementationOnce(async (_body: unknown, options: SSEStreamingOptions) => {
        options.onEvent({ event: 'progress', data: { model: 'qwen', status: 'healthy' } });
        options.onEvent({ event: 'progress', data: { model: 'llama', status: 'failed', message: 'not deployed' } });
        options.onEvent({ event: 'done', data: { connectionId, saved: 1, aborted: false } });
      })
      .mockImplementationOnce(async (_body: unknown, options: SSEStreamingOptions) => {
        options.onError(new Error('network down'));
      });
    renderDialog();
    fillForm(['qwen', 'llama']);
    fireEvent.click(screen.getByRole('button', { name: 'Set extra field' }));
    fireEvent.click(screen.getByRole('button', { name: 'Add model' }));
    await screen.findByText(/not deployed/);
    // qwen is added again beside the failed llama, and the whole run fails on the network.
    fillForm(['qwen']);
    fireEvent.click(screen.getByRole('button', { name: 'Add model' }));
    await waitFor(() => expect(api.batchAddModels).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(lastProps()?.disabled).toBe(true));
    expect(screen.getByRole('button', { name: 'Change extra field' }).hasAttribute('disabled')).toBe(true);
    expect(api.batchAddModels.mock.calls[1][0]).toMatchObject({ connectionId, extraField: { picked: true } });
  });

  it('is shown for a provider that needs no settings', () => {
    const noSettings = {
      ...PROVIDER,
      providerId: 'default',
      modelName: 'built-in',
      fields: { text_generation: [] },
    } as unknown as AIModelProvider;
    renderDialog({ provider: noSettings });
    expect(screen.getByRole('button', { name: 'Set extra field' })).toBeTruthy();
    expect(lastProps()).toMatchObject({ modelType: 'llm' });
  });

  it("is shown after the model's capabilities, not inside the connection settings", () => {
    const withCapability = {
      ...PROVIDER,
      fields: {
        text_generation: [
          ...PROVIDER.fields.text_generation,
          { name: 'trustRemoteCode', displayName: 'Trust remote code', fieldType: 'BOOLEAN', required: false },
        ],
      },
    } as unknown as AIModelProvider;
    renderDialog({ provider: withCapability });
    const extra = screen.getByRole('button', { name: 'Set extra field' });
    const capability = screen.getByRole('switch', { name: 'Trust remote code' });
    expect(capability.compareDocumentPosition(extra) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    const endpoint = screen.getByPlaceholderText('Endpoint');
    let settingsCard = endpoint.parentElement;
    while (settingsCard && !settingsCard.contains(capability)) {
      expect(settingsCard.contains(extra)).toBe(false);
      settingsCard = settingsCard.parentElement;
    }
  });

  it('is not shown on edit, and an edit sends nothing extra', async () => {
    api.updateProvider.mockResolvedValue({});
    renderDialog({ mode: 'edit', editModel: EDIT_MODEL });
    expect(screen.queryByRole('button', { name: 'Set extra field' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Update model' }));
    await waitFor(() => expect(api.updateProvider).toHaveBeenCalledTimes(1));
    expect(api.updateProvider.mock.calls[0][2]).not.toHaveProperty('extraField');
  });

  it('starts empty again on the next opening', async () => {
    api.addProvider.mockResolvedValue({});
    const view = renderDialog();
    fireEvent.click(screen.getByRole('button', { name: 'Set extra field' }));
    const rerender = (open: boolean) =>
      view.rerender(
        <Theme>
          <ModelConfigDialog
            open={open}
            mode="add"
            provider={PROVIDER}
            capability="text_generation"
            editModel={null}
            existingModelsCount={2}
            onClose={vi.fn()}
            onSaved={vi.fn()}
          />
        </Theme>,
      );
    rerender(false);
    rerender(true);
    fillForm(['qwen']);
    fireEvent.click(screen.getByRole('button', { name: 'Add model' }));
    await waitFor(() => expect(api.addProvider).toHaveBeenCalledTimes(1));
    expect(api.addProvider.mock.calls[0][0]).not.toHaveProperty('extraField');
  });
});
