import '@/lib/__tests__/test-i18n';
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import type { AIModelProvider } from '../types';

const api = vi.hoisted(() => ({
  addProvider: vi.fn(),
  batchAddModels: vi.fn(),
  discoverModels: vi.fn(),
  prepareModel: vi.fn(),
  updateProvider: vi.fn(),
}));
vi.mock('../api', () => ({ AIModelsApi: api }));
vi.mock('@/lib/store/toast-store', () => ({
  toast: { loading: vi.fn(() => 't'), update: vi.fn(), dismiss: vi.fn(), success: vi.fn(), error: vi.fn() },
}));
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

// An optional secret (a key is not needed for an ordinary save) and a required one.
const PROVIDER = {
  providerId: 'someProvider',
  name: 'Some Provider',
  description: '',
  capabilities: ['text_generation'],
  iconPath: '',
  color: '#000',
  discovery: { mode: 'manual', requiredFields: [] },
  fields: {
    text_generation: [
      field('apiKey', { fieldType: 'PASSWORD', required: false, isSecret: true, placeholder: 'API key' }),
      field('apiToken', { fieldType: 'PASSWORD', required: true, isSecret: true, placeholder: 'API token' }),
      field('model', { required: true, placeholder: 'Model id' }),
    ],
  },
} as unknown as AIModelProvider;

const renderDialog = (props: Partial<React.ComponentProps<typeof ModelConfigDialog>> = {}) =>
  render(
    <Theme>
      <ModelConfigDialog
        open
        mode="add"
        provider={PROVIDER}
        capability="text_generation"
        editModel={null}
        onClose={vi.fn()}
        onSaved={vi.fn()}
        {...props}
      />
    </Theme>,
  );

const addModelIds = (ids: string[]) => {
  const input = screen.getByRole('combobox', { name: 'model' });
  for (const id of ids) {
    fireEvent.change(input, { target: { value: id } });
    fireEvent.keyDown(input, { key: 'Enter' });
  }
};
const addButton = () => screen.getByRole('button', { name: 'Add model' }) as HTMLButtonElement;

beforeEach(() => {
  for (const mock of Object.values(api)) mock.mockReset();
  Element.prototype.scrollIntoView = vi.fn();
});
afterEach(cleanup);

describe('ModelConfigDialog in replace mode (stored models cannot be read)', () => {
  it('starts with every secret field empty, requires what the registry requires, and says why', async () => {
    renderDialog({ replaceUnreadable: true });
    expect(screen.getByTestId('replace-unreadable-notice')).toBeTruthy();
    expect((screen.getByPlaceholderText('API key') as HTMLInputElement).value).toBe('');
    expect((screen.getByPlaceholderText('API token') as HTMLInputElement).value).toBe('');
    addModelIds(['m1']);
    expect(addButton().disabled).toBe(true);
    // The required secret is enough: the optional one stays optional (as bedrock's keys, an IAM role works), because
    // the server's replacement table requires only the registry's required secret fields.
    fireEvent.change(screen.getByPlaceholderText('API token'), { target: { value: 'tok' } });
    await waitFor(() => expect(addButton().disabled).toBe(false));
    expect(screen.getAllByText('Required to replace the stored settings').length).toBe(1);
  });

  it('saves one model with replaceUnreadable: true', async () => {
    api.addProvider.mockResolvedValue({});
    renderDialog({ replaceUnreadable: true });
    addModelIds(['m1']);
    fireEvent.change(screen.getByPlaceholderText('API token'), { target: { value: 'tok' } });
    fireEvent.change(screen.getByPlaceholderText('API key'), { target: { value: 'sk-new' } });
    fireEvent.click(addButton());
    await waitFor(() => expect(api.addProvider).toHaveBeenCalledTimes(1));
    expect(api.addProvider.mock.calls[0][0]).toMatchObject({
      provider: 'someProvider',
      configuration: { apiKey: 'sk-new', apiToken: 'tok', model: 'm1' },
      replaceUnreadable: true,
    });
  });

  it('saves several models with replaceUnreadable: true', async () => {
    api.batchAddModels.mockResolvedValue(undefined);
    renderDialog({ replaceUnreadable: true });
    addModelIds(['m1', 'm2']);
    fireEvent.change(screen.getByPlaceholderText('API token'), { target: { value: 'tok' } });
    fireEvent.change(screen.getByPlaceholderText('API key'), { target: { value: 'sk-new' } });
    fireEvent.click(addButton());
    await waitFor(() => expect(api.batchAddModels).toHaveBeenCalledTimes(1));
    expect(api.batchAddModels.mock.calls[0][0]).toMatchObject({ replaceUnreadable: true });
  });

  it('an ordinary add keeps the optional secret optional and sends no flag', async () => {
    api.addProvider.mockResolvedValue({});
    renderDialog();
    expect(screen.queryByTestId('replace-unreadable-notice')).toBeNull();
    addModelIds(['m1']);
    fireEvent.change(screen.getByPlaceholderText('API token'), { target: { value: 'tok' } });
    await waitFor(() => expect(addButton().disabled).toBe(false));
    fireEvent.click(addButton());
    await waitFor(() => expect(api.addProvider).toHaveBeenCalledTimes(1));
    expect(api.addProvider.mock.calls[0][0]).not.toHaveProperty('replaceUnreadable');
  });
});
