import { expect } from 'chai';
import { readFileSync } from 'fs';
import { join } from 'path';
import yaml from 'js-yaml';
import Ajv from 'ajv';
import {
  INGEST_ENTRY_CODES,
  INGEST_LIMITS,
  INGEST_REQUEST_CODES,
  INGEST_WARNING_CODES,
} from '../../../src/modules/custom_source/limits';

type Node = Record<string, any>;

const SPEC = join(__dirname, '..', '..', '..', 'src', 'modules', 'api-docs', 'pipeshub-openapi.yaml');
const spec = yaml.load(readFileSync(SPEC, 'utf8')) as Node;
const METHODS = ['get', 'post', 'put', 'patch', 'delete'];

const resolve = (node: Node): Node => {
  let n = node;
  while (typeof n?.$ref === 'string') {
    n = (n.$ref as string).replace('#/', '').split('/').reduce((acc: Node, k) => acc?.[k], spec);
  }
  return n;
};

const operations: Array<[string, Node]> = Object.entries<Node>(spec.paths)
  .filter(([path]) => /^\/connectors\/\{connectorId\}\/ingest(-admin)?(\/|$)/.test(path))
  .flatMap(([path, item]) =>
    METHODS.filter((m) => item[m]).map((m): [string, Node] => [`${m.toUpperCase()} ${path}`, item[m]]),
  );

/** The spec's schemas in the form ajv reads, with OpenAPI 3.0 `nullable` honoured. */
const ajv = new Ajv({ nullable: true, allErrors: true, unknownFormats: ['int64'] });
ajv.addSchema({ components: { schemas: spec.components.schemas } }, 'spec');
const validator = (schema: Node) => ajv.compile({ $ref: `spec${schema.$ref as string}` });

interface Example {
  where: string;
  schema: Node;
  value: unknown;
  request: boolean;
}

const examples: Example[] = [];
for (const [route, operation] of operations) {
  const media: Array<[string, Node, boolean]> = [];
  const request = operation.requestBody?.content?.['application/json'];
  if (request) media.push([`${route} request`, request, true]);
  for (const [status, response] of Object.entries<Node>(operation.responses)) {
    const content = resolve(response).content?.['application/json'];
    if (content) media.push([`${route} ${status}`, content, false]);
  }
  for (const [where, content, isRequest] of media) {
    for (const [name, example] of Object.entries<Node>(content.examples ?? {})) {
      examples.push({ where: `${where} ${name}`, schema: content.schema, value: example.value, request: isRequest });
    }
  }
}

describe('custom source push contract', () => {
  it('test_contract_equals_openapi: the limits', () => {
    expect(INGEST_LIMITS).to.deep.equal(spec['x-ingest-limits']);
  });

  it('test_contract_equals_openapi: the codes and whether each may be sent again', () => {
    // the actions are text for people; the file is their one source
    const withoutAction = (codes: Node): Node =>
      Object.fromEntries(
        Object.entries<Node>(codes).map(([code, entry]) => [
          code,
          Object.fromEntries(Object.entries(entry).filter(([key]) => key !== 'action')),
        ]),
      );
    expect(INGEST_REQUEST_CODES).to.deep.equal(withoutAction(spec['x-ingest-codes'].request));
    expect(INGEST_ENTRY_CODES).to.deep.equal(withoutAction(spec['x-ingest-codes'].entry));
    expect([...INGEST_WARNING_CODES]).to.deep.equal(Object.keys(spec['x-ingest-codes'].warning));
    const schemas = spec.components.schemas;
    expect(schemas.IngestEntryError.properties.code['x-extensible-enum']).to.deep.equal(Object.keys(INGEST_ENTRY_CODES));
    expect(schemas.IngestWarning.properties.code['x-extensible-enum']).to.deep.equal([...INGEST_WARNING_CODES]);
  });

  it('documents every route of the design, and none of a later release', () => {
    const base = '/connectors/{connectorId}/ingest';
    const admin = `${base}-admin`;
    expect(operations.map(([route]) => route).sort()).to.deep.equal(
      [
        `GET ${base}`,
        ...['groups', 'containers', 'items', 'items/access', 'access/changes', 'delete', 'uploads', 'uploads/complete', 'uploads/abort', 'status'].map((p) => `POST ${base}/${p}`),
        `POST ${base}/sessions`,
        `GET ${base}/sessions/{sessionId}`,
        `POST ${base}/sessions/{sessionId}/complete`,
        `POST ${base}/sessions/{sessionId}/abort`,
        `GET ${admin}/full-sync`,
        `POST ${admin}/full-sync/{holdId}/decision`,
        `GET ${base}/problems`,
        `GET ${base}/schema`,
        `PUT ${base}/schema`,
        `GET ${admin}/credentials`,
        `POST ${admin}/credentials`,
        `DELETE ${admin}/credentials/{clientId}`,
        `POST ${admin}/credentials/{clientId}/revoke-and-close`,
        `GET ${admin}/settings`,
        `PUT ${admin}/settings`,
        `POST ${admin}/reopen`,
        `GET ${admin}/problems`,
        `GET ${admin}/held-emails`,
        `POST ${admin}/held-emails/confirm`,
        `POST ${admin}/readers`,
        `POST ${admin}/explain`,
      ].sort(),
    );
  });

  it('gives push routes to the ingest credential only, and admin routes to a signed-in person only', () => {
    for (const [route, operation] of operations) {
      expect(operation.security, route).to.deep.equal(
        route.includes('/ingest-admin') ? [{ bearerAuth: [] }] : [{ ingestCredential: ['connector:ingest'] }],
      );
    }
  });

  it('puts every push route in the SDKs, and no admin route', () => {
    for (const [route, operation] of operations) {
      expect(operation['x-pipeshub-sdk'] === true, route).to.equal(!route.includes('/ingest-admin'));
    }
  });

  it('answers explain in the same shape as the connector explain route', () => {
    const connector = spec.paths['/connectors/{connectorId}/permissions/explain'].get;
    // the same, but that the list of codes may grow
    const shape = JSON.parse(JSON.stringify(connector.responses['200'].content['application/json'].schema));
    shape.properties.code['x-extensible-enum'] = shape.properties.code.enum;
    delete shape.properties.code.enum;
    expect(spec.components.schemas.IngestExplanation).to.deep.equal(shape);
  });

  it('publishes each request code under its own status', () => {
    const statusesOf = (code: string): string[] => [String(INGEST_REQUEST_CODES[code as keyof typeof INGEST_REQUEST_CODES].status)];
    for (const [route, operation] of operations) {
      for (const [status, response] of Object.entries<Node>(operation.responses)) {
        const named = [...String(resolve(response).description).matchAll(/`([a-z_]+)`/g)]
          .map((m) => m[1]!)
          .filter((code) => code in INGEST_REQUEST_CODES);
        for (const code of named) expect(statusesOf(code), `${route} ${status} ${code}`).to.include(status);
      }
    }
  });

  it('has a request example and a success example for every operation that has such a body', () => {
    for (const [route, operation] of operations) {
      const success = Object.keys(operation.responses).find((s) => /^20[01]$/.test(s));
      if (operation.requestBody) {
        expect(examples.some((e) => e.where.startsWith(`${route} request`)), `${route} request`).to.equal(true);
      }
      if (success) {
        expect(examples.some((e) => e.where.startsWith(`${route} ${success} `)), `${route} ${success}`).to.equal(true);
      }
    }
  });

  it('every example validates against its schema', () => {
    const failed = examples.flatMap((example) => {
      const validate = validator(example.schema);
      return validate(example.value) ? [] : [`${example.where}: ${ajv.errorsText(validate.errors)}`];
    });
    expect(failed).to.deep.equal([]);
  });

  it('every entry error in an example carries the retry flag of its code', () => {
    for (const example of examples.filter((e) => !e.request)) {
      for (const result of (example.value as Node).results ?? []) {
        if (!result.error) continue;
        expect(result.error.retryable, example.where).to.equal(INGEST_ENTRY_CODES[result.error.code]!.retryable);
      }
    }
  });

  it('names the field in every example of an entry error that is about one', () => {
    const aboutAField = new Set([
      'access_required', 'container_not_found', 'invalid_entry', 'text_too_large', 'type_not_allowed',
      'version_out_of_range',
    ]);
    const seen = new Set<string>();
    for (const example of examples.filter((e) => !e.request)) {
      for (const result of (example.value as Node).results ?? []) {
        if (!aboutAField.has(result.error?.code)) continue;
        seen.add(result.error.code);
        expect(result.error.fieldErrors, `${example.where} ${result.error.code}`).to.have.length.greaterThan(0);
      }
    }
    expect([...seen]).to.include.members(['access_required', 'text_too_large', 'version_out_of_range']);
  });

  it('gives a route this install does not offer its own code', () => {
    expect(INGEST_REQUEST_CODES.not_offered).to.deep.equal({ status: 404, retryable: false });
    for (const [route, operation] of operations) {
      expect(String(resolve(operation.responses['404']).description), route).to.include('`not_offered`');
    }
  });

  it('returns the record id of a stored item, and of nothing else', () => {
    const schemas = spec.components.schemas;
    const withRecordId = Object.keys(schemas).filter((name) => name.startsWith('Ingest') && schemas[name].properties?.recordId);
    expect(withRecordId.sort()).to.deep.equal(['IngestPartsEntryResult', 'IngestStatusEntryResult']);
    for (const example of examples.filter((e) => !e.request)) {
      for (const result of (example.value as Node).results ?? []) {
        if (result.recordId === undefined) continue;
        expect(result.entity, example.where).to.equal('item');
        expect(result.state, example.where).to.not.equal('unknown');
      }
    }
  });

  it('says for every code what to do, also where a docs page shows it', () => {
    const tag = (spec.tags as Node[]).find((t) => t.name === 'Custom Source Push')!;
    for (const [kind, codes] of Object.entries<Node>(spec['x-ingest-codes'])) {
      for (const [code, { action }] of Object.entries<Node>(codes)) {
        expect(action, `${kind} ${code}`).to.be.a('string').with.length.greaterThan(10);
        expect(tag.description, `${kind} ${code}`).to.include(`| \`${code}\` | ${action as string} |`);
      }
    }
    expect(spec['x-ingest-codes'].entry.stale_version.action).to.include('still there and readable');
  });

  it('closes no answer and fixes no list of values in one', () => {
    const closed: string[] = [];
    const seen = new Set<Node>();
    const walk = (schema: Node, at: string): void => {
      const node = resolve(schema);
      if (!node || seen.has(node)) return;
      seen.add(node);
      if (node.additionalProperties === false) closed.push(`${at} additionalProperties`);
      // `enum: [null]` is how OAS 3.0 says "or null": it lists no value a client could come to miss.
      if (node.enum && !(node.enum.length === 1 && node.enum[0] === null)) closed.push(`${at} enum`);
      for (const [name, property] of Object.entries<Node>(node.properties ?? {})) walk(property, `${at}.${name}`);
      for (const key of ['allOf', 'oneOf', 'anyOf']) for (const branch of node[key] ?? []) walk(branch, at);
      if (node.items) walk(node.items, `${at}[]`);
      if (typeof node.additionalProperties === 'object') walk(node.additionalProperties, `${at}{}`);
    };
    for (const [route, operation] of operations) {
      for (const [status, response] of Object.entries<Node>(operation.responses)) {
        // failures of a whole request use the envelope every route of the API uses
        if (!status.startsWith('2')) continue;
        const media = resolve(response).content?.['application/json'];
        if (media) walk(media.schema, `${route} ${status}`);
      }
    }
    expect(closed).to.deep.equal([]);
  });

  it('accepts emoji, as a validator written in JavaScript reads the patterns', () => {
    const item = validator({ $ref: '#/components/schemas/IngestItem' });
    const rocket = String.fromCodePoint(0x1f680);
    const access = { version: 1, inheritFrom: 'none', grants: [{ type: 'group', id: rocket }] };
    const value = { id: rocket, version: 1, title: `Launch plan ${rocket}`, content: { text: rocket }, access };
    expect(item(value), ajv.errorsText(item.errors)).to.equal(true);
  });

  it('refuses unknown and reserved fields in every request object', () => {
    const open: string[] = [];
    const reserved: string[] = [];
    const names = new Set<string>(spec['x-ingest-reserved-fields']);
    const seen = new Set<Node>();
    const walk = (schema: Node, at: string): void => {
      const node = resolve(schema);
      if (!node || seen.has(node)) return;
      seen.add(node);
      if (node.properties) {
        if (node.additionalProperties !== false) open.push(at);
        for (const [name, property] of Object.entries<Node>(node.properties)) {
          if (names.has(name)) reserved.push(`${at}.${name}`);
          walk(property, `${at}.${name}`);
        }
      }
      for (const key of ['allOf', 'oneOf', 'anyOf']) for (const branch of node[key] ?? []) walk(branch, at);
      if (node.items) walk(node.items, `${at}[]`);
      if (typeof node.additionalProperties === 'object') walk(node.additionalProperties, `${at}{}`);
    };
    for (const [route, operation] of operations) {
      const schema = operation.requestBody?.content['application/json'].schema;
      if (schema) walk(schema, route);
    }
    // `anyOf`/`oneOf` branches that only name required fields have no properties of their own.
    expect(open).to.deep.equal([]);
    expect(reserved).to.deep.equal([]);
  });

  it('rejects requests the server must refuse', () => {
    const schema = (name: string) => validator({ $ref: `#/components/schemas/${name}` });
    const item = { id: 'a', version: 1, title: 't' };
    const access = { version: 1, inheritFrom: 'none', grants: [] };
    expect(schema('IngestItem')({ ...item, createdAt: null, updatedAt: null, type: null })).to.equal(true);
    expect(schema('IngestItem')(item)).to.equal(true);
    expect(schema('IngestItem')({ ...item, parent: null, container: null, url: null })).to.equal(true);
    for (const bad of [
      { session: 's' },
      { id: ' a' },
      { id: 'a\u0000' },
      { version: -1 },
      { url: 'https://u:p@acme.com/' },
      { access: { ...access, inheritFrom: 'source' } },
      { access: { ...access, grants: [{ type: 'team', id: 'x' }] } },
      { access: { version: 1, inheritFrom: 'none' } },
      { content: { text: 'a', contentRef: 'b' } },
      { kind: null },
    ]) {
      expect(schema('IngestItem')({ ...item, ...bad }), JSON.stringify(bad)).to.equal(false);
    }
    expect(schema('IngestItemsRequest')({ items: new Array(101).fill(item) })).to.equal(false);
  });
});
