import 'reflect-metadata';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { expect } from 'chai';
import type { Router } from 'express';
import yaml from 'js-yaml';
import { requireAppSession } from '../../../src/libs/middlewares/require-app-session.middleware';
import { userAdminCheck } from '../../../src/modules/user_management/middlewares/userAdminCheck';
import { requirePerson } from '../../../src/modules/dashboards/middlewares/require-person.middleware';
import { createDashboardsRouter } from '../../../src/modules/dashboards/routes/dashboards.routes';
import { getIdempotencyKey, IDEMPOTENCY_KEY_HEADER } from '../../../src/modules/storage/utils/idempotency';
import { inlineErrors, schemaErrors } from '../ai_mode/support/spec-schemas';
import { OPERATIONS } from './support/dashboards-http';
import { twoTiles } from './support/fake-dashboards';

interface Layer {
  route?: { path: string; methods: Record<string, boolean>; stack: Array<{ handle: unknown }> };
}
interface Operation {
  security: unknown;
  responses: Record<string, unknown>;
  requestBody?: { content: { 'application/json': { schema: { $ref: string } } } };
}

/** Of no use to a program: what an administrator may know of somebody's sharing. */
const APP_ONLY_READS = ['get /dashboards/admin/shared'];
/** Posted, but nothing is changed by them. */
const READS = ['post /dashboards/preview', 'post /dashboards/{dashboardId}/results'];

describe('dashboards API: its description', () => {
  const authenticate = (): void => undefined;
  const container = { get: (name: string) => (name === 'AuthMiddleware' ? { authenticate } : { aiBackend: 'http://127.0.0.1:1' }) };
  const spec = yaml.load(readFileSync(join(__dirname, '../../../src/modules/api-docs/pipeshub-openapi.yaml'), 'utf8')) as {
    paths: Record<string, Record<string, Operation>>;
    components: { parameters: Record<string, { name: string; in: string; schema: { pattern: string; minLength: number; maxLength: number } }> };
  };
  const served = new Map(
    ((createDashboardsRouter(container as never) as Router & { stack: Layer[] }).stack as Layer[]).flatMap(({ route }) =>
      route ? Object.keys(route.methods).map((m) => [`${m} ${`/dashboards${route.path}`.replace(/\/$/, '').replace(/:(\w+)/g, '{$1}')}`, route.stack.map((l) => l.handle)] as const) : [],
    ),
  );
  const documented = new Map(
    Object.entries(spec.paths)
      .filter(([path]) => /^\/dashboards(\/|$)/.test(path))
      .flatMap(([path, operations]) => Object.entries(operations).filter(([m]) => m !== 'parameters').map(([m, o]) => [`${m} ${path}`, o] as const)),
  );

  it('names every route that is served, and no other', () => {
    expect([...documented.keys()].sort()).to.deep.equal([...served.keys()].sort());
    expect(served.size).to.equal(OPERATIONS('x', {}).length);
  });

  it('every operation asks who it is first; every one that is no read admits only the app, straight after', () => {
    for (const [operation, handlers] of served) {
      expect(handlers).to.include(requirePerson);
      const write = (!operation.startsWith('get ') && !READS.includes(operation)) || APP_ONLY_READS.includes(operation);
      expect(handlers.indexOf(requireAppSession), operation).to.equal(write ? 1 : -1);
      expect(handlers.includes(userAdminCheck), operation).to.equal(operation.includes('admin'));
      expect(JSON.stringify(documented.get(operation)!.responses).includes('APP_SESSION_REQUIRED'), operation).to.equal(write);
    }
  });

  it('says of a refused token what the route asks of it, and no more', () => {
    const records = new Set(OPERATIONS('{dashboardId}', {}).flatMap((o) => (o.records ? [`${o.method.toLowerCase()} /dashboards${o.path}`] : [])));
    for (const [operation, { responses }] of documented) {
      const said = JSON.stringify((responses as Record<string, unknown>)['403']);
      expect(said.includes('may not read records'), operation).to.equal(records.has(operation));
    }
  });

  it('says of every question that can be refused for its number when to ask again, and of every body that it can be too large', () => {
    for (const [operation, { responses, requestBody }] of documented) {
      const { '429': busy, '413': large } = responses as Record<string, { headers?: Record<string, unknown> } | undefined>;
      if (busy) expect(Object.keys(busy.headers ?? {}), operation).to.deep.equal(['Retry-After']);
      expect(large !== undefined, operation).to.equal(requestBody !== undefined);
    }
  });

  it('describes the answer of a dashboard that opens while nothing can be counted', () => {
    const opened = (documented.get('get /dashboards/{dashboardId}')!.responses['200'] as { content: { 'application/json': { schema: { oneOf: [{ allOf: Array<{ properties?: Record<string, { enum?: string[] }> }> }, { $ref: string }] } } } }).content['application/json'].schema;
    expect(opened.oneOf[1].$ref).to.contain('SharedDashboard');
    expect(opened.oneOf[0].allOf[1]!.properties!.descriptionReason!.enum).to.deep.equal(['unavailable', 'too_many_requests']);
    expect(Object.keys(documented.get('get /dashboards/{dashboardId}')!.responses).filter((s) => ['429', '502', '503', '504'].includes(s))).to.deep.equal([]);
  });

  it('says that a create sent again made nothing, and that a first one says nothing of it', () => {
    const { schema } = (documented.get('post /dashboards')!.responses['201'] as { content: { 'application/json': { schema: { allOf?: Array<{ properties?: Record<string, unknown>; required?: string[] }> } } } }).content['application/json'];
    const more = schema.allOf?.[1];
    expect(more?.properties?.repeated).to.include({ type: 'boolean' }).and.to.deep.include({ enum: [true] });
    expect(more?.required).to.equal(undefined);
  });

  it('names the key that makes a create safe to send again, as the route takes it', () => {
    const { parameters } = documented.get('post /dashboards') as unknown as { parameters: Array<{ $ref: string }> };
    expect(parameters.map((p) => p.$ref.split('/').pop())).to.deep.equal(['DashboardIdempotencyKey']);
    const { name, in: place, schema } = spec.components.parameters.DashboardIdempotencyKey!;
    expect([name.toLowerCase(), place]).to.deep.equal([IDEMPOTENCY_KEY_HEADER, 'header']);
    const allowed = new RegExp(schema.pattern);
    const taken = (key: string): boolean => {
      try {
        return getIdempotencyKey({ headers: { [IDEMPOTENCY_KEY_HEADER]: key } } as never) === key;
      } catch {
        return false;
      }
    };
    for (const key of ['a', 'proposal:1_2.3-4', 'k'.repeat(128), 'k'.repeat(129), '', 'a b', 'ä', 'a/b'])
      expect(allowed.test(key) && key.length >= schema.minLength && key.length <= schema.maxLength, key).to.equal(taken(key));
  });

  it('admits the answers it gives while nothing can be counted: no words, and why', () => {
    const at = '2026-05-01T10:00:00.000Z';
    const common = { id: 'x', version: 1, savedAt: at, description: null, descriptionReason: 'unavailable' };
    const own = { ...common, relation: 'owner', shareRevision: 0, definition: twoTiles(), withheld: null, createdAt: at, readers: [], sharingStopped: null, ownedSince: null };
    const shared = { ...common, relation: 'reader', owner: { name: null, since: null }, definition: { title: 'x' } };
    const opened = documented.get('get /dashboards/{dashboardId}')!.responses['200'] as { content: { 'application/json': { schema: unknown } } };
    for (const answer of [own, shared, { ...own, definition: null }, { ...shared, definition: null }, { ...own, description: { tiles: [], requests: [] }, descriptionReason: undefined }])
      expect(inlineErrors(opened.content['application/json'].schema, JSON.parse(JSON.stringify(answer))), JSON.stringify(answer)).to.equal(null);
    expect(inlineErrors(opened.content['application/json'].schema, { ...own, description: 'x' })).to.not.equal(null);
  });

  it('offers no scope for a token yet', () => {
    for (const [operation, { security }] of documented) expect(security, operation).to.deep.equal([{ bearerAuth: [] }]);
  });

  it('describes the bodies the routes take', () => {
    for (const { method, path, body } of OPERATIONS('ID', twoTiles()).filter((o) => o.body !== undefined)) {
      const operation = documented.get(`${method.toLowerCase()} /dashboards${path.replace('/ID', '/{dashboardId}')}`)!;
      const name = operation.requestBody!.content['application/json'].schema.$ref.split('/').pop()!;
      expect(schemaErrors(name, body), `${method} ${path}`).to.equal(null);
      expect(schemaErrors(name, { ...(body as object), orgId: 'x' }), `${method} ${path} with more`).to.not.equal(null);
    }
  });
});
