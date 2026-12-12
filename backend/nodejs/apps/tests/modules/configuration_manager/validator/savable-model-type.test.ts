/// <reference types="mocha" />
import { expect } from 'chai';
import { readFileSync } from 'fs';
import { join } from 'path';
import yaml from 'js-yaml';

import {
  addProviderRequestSchema,
  batchAddModelsRequestSchema,
  deleteProviderSchema,
  modelTypeSchema,
  updateDefaultModelSchema,
  updateProviderRequestSchema,
} from '../../../../src/modules/configuration_manager/validator/validators';

// The AI service health-checks only these types, and a model is saved only after its check passes.
const CHECKED = ['llm', 'embedding', 'imageGeneration', 'tts', 'stt', 'decision'];
const UNCHECKED = ['ocr', 'slm', 'reasoning', 'multiModal'];

const configuration = { model: 'm-1', apiKey: 'k' };

const add = (modelType: string) =>
  addProviderRequestSchema.safeParse({
    body: { modelType, provider: 'openAI', configuration },
  });

const batch = (modelType: string) =>
  batchAddModelsRequestSchema.safeParse({
    body: { modelType, provider: 'openAI', configuration: { apiKey: 'k' }, models: [{ model: 'm-1' }] },
  });

const update = (modelType: string) =>
  updateProviderRequestSchema.safeParse({
    params: { modelType, modelKey: 'mk-1' },
    body: { provider: 'openAI', configuration },
  });

type Result = { success: boolean; error?: { issues: Array<{ message: string; code: string; values?: unknown[] }> } };

const messages = (result: Result): string => (result.error?.issues ?? []).map((i) => i.message).join(' | ');

// The validation middleware words this issue as "Model type must be one of: <values>".
const offered = (result: Result): unknown[] | undefined =>
  result.error?.issues.find((i) => i.code === 'invalid_value')?.values;

describe('model types a provider can be saved as', () => {
  for (const type of UNCHECKED) {
    it(`refuses adding, batch-adding and updating a '${type}' model, naming the types that can be saved`, () => {
      for (const result of [add(type), batch(type), update(type)]) {
        expect(result.success, type).to.equal(false);
        expect(offered(result as Result)).to.deep.equal(CHECKED);
      }
    });
  }

  for (const type of CHECKED) {
    it(`accepts adding, batch-adding and updating a '${type}' model`, () => {
      for (const result of [add(type), batch(type), update(type)]) {
        expect(result.success, `${type}: ${messages(result as Result)}`).to.equal(true);
      }
    });
  }

  // Promoting one of these four to default passes validation, then its health check answers 400.
  it('still validates a stored model of any type on read, delete and set-default', () => {
    for (const type of UNCHECKED) {
      expect(modelTypeSchema.safeParse({ params: { modelType: type } }).success, type).to.equal(true);
      expect(deleteProviderSchema.safeParse({ params: { modelType: type, modelKey: 'mk' } }).success, type).to.equal(true);
      expect(updateDefaultModelSchema.safeParse({ params: { modelType: type, modelKey: 'mk' } }).success, type).to.equal(true);
    }
  });

  describe('published spec', () => {
    const spec: any = yaml.load(
      readFileSync(join(__dirname, '..', '..', '..', '..', 'src', 'modules', 'api-docs', 'pipeshub-openapi.yaml'), 'utf8'),
    );
    const resolve = (node: any): any =>
      node?.$ref ? spec.components.schemas[node.$ref.split('/').pop()] : node;

    it('lists only the saveable types on add, batch add and update', () => {
      const addType = resolve(spec.components.schemas.AddAIModelProviderRequest.properties.modelType);
      const batchType = resolve(
        spec.paths['/configurationManager/ai-models/providers/batch'].post.requestBody.content['application/json']
          .schema.properties.modelType,
      );
      const updateParam = spec.paths['/configurationManager/ai-models/providers/{modelType}/{modelKey}'].put.parameters.find(
        (p: any) => p.name === 'modelType',
      );
      for (const schema of [addType, batchType, resolve(updateParam.schema)]) {
        expect(schema.enum).to.deep.equal(CHECKED);
      }
      expect(spec.components.schemas.SavableModelType.description).to.not.include('made default');
    });
  });
});
