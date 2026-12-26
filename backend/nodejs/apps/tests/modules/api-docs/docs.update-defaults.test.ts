import { expect } from 'chai';
import { readFileSync } from 'fs';
import { join } from 'path';
import yaml from 'js-yaml';
import {
  SERVER_APPLIED_DEFAULTS,
  updateBodyDefaults,
} from '../../helpers/update-body-defaults';

describe('PUT and PATCH request bodies', () => {
  const spec: any = yaml.load(
    readFileSync(
      join(__dirname, '..', '..', '..', 'src', 'modules', 'api-docs', 'pipeshub-openapi.yaml'),
      'utf8',
    ),
  );

  it('give an optional field a default only when the server applies it to an absent field', () => {
    expect(
      updateBodyDefaults(spec).filter((field) => !SERVER_APPLIED_DEFAULTS.has(field)),
    ).to.deep.equal([]);
  });

  it('finds a default behind a $ref, an allOf and an array item, and skips required fields', () => {
    const found = updateBodyDefaults({
      paths: {
        '/a/{id}': {
          patch: {
            requestBody: {
              content: { 'application/json': { schema: { $ref: '#/components/schemas/Patch' } } },
            },
          },
        },
      },
      components: {
        schemas: {
          Patch: {
            allOf: [{ $ref: '#/components/schemas/Base' }],
            required: ['kept'],
            properties: {
              rows: { type: 'array', items: { properties: { on: { type: 'boolean', default: true } } } },
            },
          },
          Base: {
            properties: {
              shared: { type: 'boolean', default: false },
              kept: { type: 'string', default: 'x' },
            },
          },
        },
      },
    });
    expect(found).to.deep.equal(['PATCH /a/{id}: rows[].on', 'PATCH /a/{id}: shared']);
  });
});
