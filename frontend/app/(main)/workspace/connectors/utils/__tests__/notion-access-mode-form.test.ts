/**
 * What the settings form holds for "Who can see synced pages", and so what saving it writes: a connector saved
 * before the setting stays on the workspace option, whatever the default for new connectors is.
 */
import { describe, expect, it } from 'vitest';
import { initializeFormData, mergeConfigWithSchema } from '../config-merge';
import { makeConfig, makeSchema } from '../../__tests__/fixtures';
import type { ConnectorConfig } from '../../types';

const schema = {
  ...makeSchema(),
  sync: {
    supportedStrategies: ['MANUAL' as const],
    customFields: [
      {
        name: 'accessMode',
        displayName: 'Who can see synced pages',
        fieldType: 'SELECT' as const,
        options: ['per_user', 'workspace'],
        defaultValue: 'per_user',
      },
    ],
  },
};

const saved = (sync: Record<string, unknown>) =>
  makeConfig({ config: { auth: {}, sync, filters: {} } } as unknown as Partial<ConnectorConfig>);

const formMode = (config: ConnectorConfig | null) =>
  initializeFormData(mergeConfigWithSchema(config, schema)).sync.customValues.accessMode;

describe('Notion access choice in the form data', () => {
  it.each([
    ['nothing saved', {}],
    ['settings saved without a choice', { selectedStrategy: 'MANUAL', customValues: { batchSize: '10' } }],
    ['an empty value', { customValues: { accessMode: '' } }],
  ])('an existing connector with %s shows the workspace option', (_name, sync) => {
    expect(formMode(saved(sync))).toBe('workspace');
  });

  it.each([
    ['in customValues', { customValues: { accessMode: 'per_user' } }],
    ['flat, beside other values', { accessMode: 'per_user', customValues: { batchSize: '10' } }],
  ])('a saved connected-people choice is kept (%s)', (_name, sync) => {
    expect(formMode(saved(sync))).toBe('per_user');
  });

  it('a connector not created yet starts on connected people only', () => {
    expect(formMode(null)).toBe('per_user');
  });
});
