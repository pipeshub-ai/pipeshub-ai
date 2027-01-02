import 'reflect-metadata';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { expect } from 'chai';
import yaml from 'js-yaml';
import { requireAppSession } from '../../../src/libs/middlewares/require-app-session.middleware';
import { requirePerson } from '../../../src/modules/dashboards/middlewares/require-person.middleware';
import { createPinsRouter } from '../../../src/modules/pins/routes/pins.routes';
import { schemaErrors } from '../ai_mode/support/spec-schemas';
import { PIN_OPERATIONS } from './support/pins-http';

interface Layer {
  route?: { path: string; methods: Record<string, boolean>; stack: Array<{ handle: unknown }> };
}

describe('pins API: its description', () => {
  const container = { get: () => ({ authenticate: () => undefined }) };
  const { paths } = yaml.load(readFileSync(join(__dirname, '../../../src/modules/api-docs/pipeshub-openapi.yaml'), 'utf8')) as {
    paths: Record<string, Record<string, { security: unknown; responses: Record<string, unknown> }>>;
  };
  const served = new Map(
    (createPinsRouter(container as never) as unknown as { stack: Layer[] }).stack.flatMap(({ route }) =>
      route ? Object.keys(route.methods).map((m) => [`${m} ${`/pins${route.path}`.replace(/\/$/, '').replace(/:(\w+)/g, '{$1}')}`, route.stack.map((l) => l.handle)] as const) : [],
    ),
  );
  const documented = new Map(
    Object.entries(paths)
      .filter(([path]) => /^\/pins(\/|$)/.test(path))
      .flatMap(([path, operations]) => Object.entries(operations).filter(([m]) => m !== 'parameters').map(([m, o]) => [`${m} ${path}`, o] as const)),
  );

  it('names every route that is served, and no other', () => {
    expect([...documented.keys()].sort()).to.deep.equal([...served.keys()].sort());
    expect(served.size).to.equal(PIN_OPERATIONS('x/y').length);
  });

  it('every operation, reading too, admits only a person in the app, asked straight after who it is', () => {
    for (const [operation, handlers] of served) {
      expect([handlers.indexOf(requireAppSession), handlers.indexOf(requirePerson)], operation).to.deep.equal([1, 2]);
      const { security, responses } = documented.get(operation)!;
      expect(security, operation).to.deep.equal([{ bearerAuth: [] }]);
      expect(JSON.stringify(responses['403']), operation).to.contain('APP_SESSION_REQUIRED');
    }
  });

  it('describes what the list answers', () => {
    const pinnedAt = '2026-05-01T10:00:00.000Z';
    const items = [
      { kind: 'dashboard', id: 'd', title: 'Mine', pinnedAt },
      { kind: 'artifact', id: 'f', title: 'Chart', artifactType: 'IMAGE', mimeType: 'image/png', pinnedAt },
    ];
    expect(schemaErrors('PinnedItemList', { items, incomplete: false })).to.equal(null);
    expect(schemaErrors('PinnedItemList', { items, incomplete: false, hidden: 1 })).to.not.equal(null);
    expect(schemaErrors('PinnedItem', { ...items[0], kind: 'prompt' })).to.not.equal(null);
  });
});
