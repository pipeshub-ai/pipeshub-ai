import { expect } from 'chai';
import { readFileSync } from 'fs';
import { join } from 'path';
import yaml from 'js-yaml';

// An unquoted comma inside a flow mapping (`{ description: Not found, or hidden }`) ends the description and adds a
// null-valued key that is no OpenAPI field: the published text loses its second half and the object is invalid.
const RESPONSE_FIELDS = new Set([
  'description',
  'headers',
  'content',
  'links',
  '$ref',
]);
const PARAMETER_FIELDS = new Set([
  'name',
  'in',
  'description',
  'required',
  'deprecated',
  'allowEmptyValue',
  'style',
  'explode',
  'allowReserved',
  'schema',
  'example',
  'examples',
  'content',
  '$ref',
]);

describe('published spec objects', () => {
  const spec: any = yaml.load(
    readFileSync(
      join(
        __dirname,
        '..',
        '..',
        '..',
        'src',
        'modules',
        'api-docs',
        'pipeshub-openapi.yaml',
      ),
      'utf8',
    ),
  );
  const unknown = (object: object, fields: Set<string>): string[] =>
    Object.keys(object).filter(
      (key) => !fields.has(key) && !key.startsWith('x-'),
    );

  it('every response and parameter holds only its OpenAPI fields', () => {
    const found: string[] = [];
    for (const [path, ops] of Object.entries<any>(spec.paths)) {
      const shared = Array.isArray(ops?.parameters) ? ops.parameters : [];
      for (const [method, op] of Object.entries<any>(ops)) {
        if (!op || typeof op !== 'object' || Array.isArray(op)) continue;
        for (const [code, response] of Object.entries<any>(
          op.responses ?? {},
        )) {
          for (const key of unknown(response ?? {}, RESPONSE_FIELDS))
            found.push(`${method.toUpperCase()} ${path} ${code}: ${key}`);
        }
        for (const parameter of [...shared, ...(op.parameters ?? [])]) {
          for (const key of unknown(parameter ?? {}, PARAMETER_FIELDS))
            found.push(
              `${method.toUpperCase()} ${path} ${parameter?.name}: ${key}`,
            );
        }
      }
    }
    expect(found).to.deep.equal([]);
  });

  // OpenAPI 3.0 reads `nullable` only beside a `type`; without one, linters reject the schema.
  it('every nullable schema names its type', () => {
    const found: string[] = [];
    const walk = (node: unknown, at: string): void => {
      if (!node || typeof node !== 'object') return;
      const object = node as Record<string, unknown>;
      if (object.nullable === true && object.type === undefined) found.push(at);
      for (const [key, value] of Object.entries(object)) {
        if (key !== 'example' && key !== 'examples') walk(value, `${at}/${key}`);
      }
    };
    walk(spec, '#');
    expect(found).to.deep.equal([]);
  });

  it('no path ends with a slash', () => {
    expect(
      Object.keys(spec.paths).filter((path) => path.endsWith('/')),
    ).to.deep.equal([]);
  });
});
