/**
 * `GET /ai-models` returns the stored document under `models`: lists per model type plus
 * `modelRoles`, `aiMode` and whatever an older document holds. Readers keep the lists only.
 */
import { describe, expect, it } from 'vitest';
import { configuredModelNames, readConfiguredModels } from '../configured-models';
import {
  ALL_SHAPES,
  NO_MODELS,
  ODD_FIELDS,
  ONE_MODEL_SWITCH_OFF,
  SEVERAL_MODELS_WITH_MODE,
  UNKNOWN_MODE,
} from './fixtures/ai-models-response';

describe('readConfiguredModels', () => {
  it.each(Object.entries(ALL_SHAPES))('keeps only lists of objects for %s', (_name, body) => {
    const lists = readConfiguredModels(body.models);
    for (const [key, entries] of Object.entries(lists)) {
      expect(Array.isArray(entries), key).toBe(true);
      for (const entry of entries) expect(entry !== null && typeof entry === 'object' && !Array.isArray(entry), key).toBe(true);
    }
    expect(lists).not.toHaveProperty('modelRoles');
    expect(lists).not.toHaveProperty('aiMode');
  });

  it('reads no models as empty lists', () => {
    const lists = readConfiguredModels(NO_MODELS.models);
    expect(Object.keys(lists).sort()).toEqual(Object.keys(NO_MODELS.models).sort());
    expect(Object.values(lists).every((entries) => entries.length === 0)).toBe(true);
  });

  it('keeps every model of the real shape, with the switch off and with a saved mode', () => {
    expect(readConfiguredModels(ONE_MODEL_SWITCH_OFF.models).llm.map((m) => m.modelKey)).toEqual(['k-cloud']);
    const lists = readConfiguredModels(SEVERAL_MODELS_WITH_MODE.models);
    expect(lists.llm.map((m) => m.modelKey)).toEqual(['k-cloud', 'k-local']);
    expect(lists.embedding.map((m) => m.modelKey)).toEqual(['k-embed']);
  });

  it('drops members and entries that are not models, and never throws', () => {
    const lists = readConfiguredModels(ODD_FIELDS.models);
    expect(Object.keys(lists)).not.toContain('embedding');
    expect(Object.keys(lists)).not.toContain('ocr');
    expect(Object.keys(lists)).not.toContain('customSystemPrompt');
    expect(Object.keys(lists)).not.toContain('somethingNew');
    expect(lists.llm).toHaveLength(3);
  });

  it.each([undefined, null, 'models', 42, [], [[{ modelKey: 'x' }]]])('reads %j as no models', (raw) => {
    expect(readConfiguredModels(raw)).toEqual({});
  });
});

describe('configuredModelNames', () => {
  it('names each model by its friendly name, then its model id, then its key', () => {
    const names = configuredModelNames(SEVERAL_MODELS_WITH_MODE.models);
    expect(names.get('k-local')).toBe('Local Qwen');
    expect(names.get('k-cloud')).toBe('gpt-4o-mini');
    expect(names.get('k-embed')).toBe('Built-in embedder');
    expect(names.size).toBe(3);
  });

  it('names models next to a mode this build does not know', () => {
    expect(configuredModelNames(UNKNOWN_MODE.models).get('k-local')).toBe('Local Qwen');
  });

  it('skips entries without a key and survives a missing configuration', () => {
    const names = configuredModelNames(ODD_FIELDS.models);
    expect([...names.entries()]).toEqual([
      ['k-bare', 'k-bare'],
      ['k-cloud', 'k-cloud'],
    ]);
  });

  it('is empty for no models', () => {
    expect(configuredModelNames(NO_MODELS.models).size).toBe(0);
    expect(configuredModelNames(undefined).size).toBe(0);
  });
});
