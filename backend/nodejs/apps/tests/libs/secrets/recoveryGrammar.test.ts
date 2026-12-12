import { expect } from 'chai';
import fs from 'fs';
import path from 'path';
import {
  RECOVERY_SECRET_FIELDS,
  fieldProblem,
  recoveryFieldsFor,
  replacementProblem,
} from '../../../src/libs/secrets/secretKeys';

const cases = JSON.parse(
  fs.readFileSync(
    path.resolve(__dirname, '../../../../../config/secret_key_registry_cases.json'),
    'utf8',
  ),
) as {
  fields: { name: string; path: string; value: unknown; problem: boolean }[];
  keys: { key: string; fields?: string[]; has?: boolean }[];
};

/** The recovery field grammar answers the same here as in Python (shared vectors in secret_key_registry_cases.json). */
describe('recovery field grammar', () => {
  for (const c of cases.fields) {
    it(`field vector: ${c.name}`, () => {
      expect(fieldProblem(c.value, c.path) !== null).to.equal(c.problem);
    });
  }

  for (const c of cases.keys) {
    it(`key vector: ${c.key}`, () => {
      const found = recoveryFieldsFor(c.key);
      if (c.fields) expect([...(found ?? [])]).to.deep.equal(c.fields);
      else expect(found !== undefined).to.equal(c.has);
    });
  }

  it('a * segment matches exactly one path segment', () => {
    const table = RECOVERY_SECRET_FIELDS as Record<string, readonly string[]>;
    table['/services/things/*/config'] = ['secret'];
    try {
      expect(recoveryFieldsFor('/services/things/abc/config')).to.deep.equal(['secret']);
      expect(recoveryFieldsFor('org1/services/things/abc/config')).to.deep.equal(['secret']);
      expect(recoveryFieldsFor('/services/things//config')).to.equal(undefined);
      expect(recoveryFieldsFor('/services/things/a/b/config')).to.equal(undefined);
      expect(recoveryFieldsFor('/services/things/abc')).to.equal(undefined);
    } finally {
      delete table['/services/things/*/config'];
    }
  });

  describe('AI models', () => {
    const key = 'org1/services/aiModels';
    const model = (provider: string, configuration: Record<string, unknown> = {}) => ({
      provider,
      configuration,
      modelKey: 'k',
    });
    it('needs the provider secret fresh, and refuses an unknown provider', () => {
      expect(replacementProblem(key, { llm: [model('openAI', { apiKey: 'sk-new' })] })).to.equal(null);
      expect(replacementProblem(key, { llm: [model('openAI')] })).to.be.a('string');
      expect(replacementProblem(key, { llm: [model('openAI', { apiKey: '' })] })).to.be.a('string');
      expect(replacementProblem(key, { llm: [model('openAI', { apiKey: '*'.repeat(16) })] })).to.be.a('string');
      expect(replacementProblem(key, { embedding: [model('vertexAI')] })).to.be.a('string');
      expect(replacementProblem(key, { embedding: [model('vertexAI', { serviceAccountJson: '{}' })] })).to.equal(null);
      expect(replacementProblem(key, { llm: [model('ollama')] })).to.equal(null);
      expect(replacementProblem(key, { llm: [model('brandNewProvider', { apiKey: 'x' })] })).to.be.a('string');
      expect(
        replacementProblem(key, { llm: [model('openAI', { apiKey: 'a' }), model('anthropic')] }),
      ).to.be.a('string');
    });
  });
});
