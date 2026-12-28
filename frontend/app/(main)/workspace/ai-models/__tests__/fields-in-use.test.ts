import { describe, expect, it } from 'vitest';
import { fieldsInUse, signInDropsSavedKey } from '../components/model-config-dialog';
import type { AIModelProviderField } from '../types';

const field = (name: string, extra: Partial<AIModelProviderField> = {}): AIModelProviderField => ({
  name,
  displayName: name,
  fieldType: 'TEXT',
  required: true,
  ...extra,
});

const fields = [
  field('authMethod', { fieldType: 'SELECT', defaultValue: 'apiKey' }),
  field('apiKey', { fieldType: 'PASSWORD', isSecret: true, showWhen: { field: 'authMethod', equals: 'apiKey' } }),
];
const names = (values: Record<string, unknown>) => fieldsInUse(fields, values).map((f) => f.name);

describe('fieldsInUse', () => {
  it('asks for the key until keyless sign-in is chosen', () => {
    expect(names({})).toEqual(['authMethod', 'apiKey']);
    expect(names({ authMethod: '' })).toEqual(['authMethod', 'apiKey']);
    expect(names({ authMethod: 'apiKey' })).toEqual(['authMethod', 'apiKey']);
    expect(names({ authMethod: 'entraId' })).toEqual(['authMethod']);
  });
});

describe('a field shown only with a switch on', () => {
  it('follows the switch, not its default, once it is off', () => {
    const switched = [
      field('isReasoning', { fieldType: 'BOOLEAN', defaultValue: true }),
      field('defaultReasoningEffort', { showWhen: { field: 'isReasoning', equals: 'true' } }),
    ];
    const shown = (values: Record<string, unknown>) => fieldsInUse(switched, values).map((f) => f.name);
    expect(shown({ isReasoning: false })).toEqual(['isReasoning']);
    expect(shown({ isReasoning: true })).toContain('defaultReasoningEffort');
    expect(shown({})).toContain('defaultReasoningEffort');
  });
});

describe('signInDropsSavedKey', () => {
  it('is true only when the chosen sign-in hides a key field', () => {
    expect(signInDropsSavedKey(fields, { authMethod: 'entraId' })).toBe(true);
    expect(signInDropsSavedKey(fields, { authMethod: 'apiKey' })).toBe(false);
    expect(signInDropsSavedKey(fields, {})).toBe(false);
    expect(signInDropsSavedKey([field('endpoint')], { authMethod: 'entraId' })).toBe(false);
  });
});
