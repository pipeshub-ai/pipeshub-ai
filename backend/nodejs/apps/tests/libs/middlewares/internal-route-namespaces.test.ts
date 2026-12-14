import { expect } from 'chai';
import { readdirSync, readFileSync } from 'fs';
import path from 'path';
import { EDITION_INTERNAL_ROUTE_NAMESPACES } from '../../../src/edition';
import {
  INTERNAL_ROUTE_NAMESPACES,
  internalPathPattern,
} from '../../../src/libs/middlewares/internal-route-guard.middleware';

/**
 * The internal-route guard treats `/internal` as service-only only right after INTERNAL_ROUTE_NAMESPACES, so a router
 * that defines an /internal route under another mount would be left open to public callers. Every route file under
 * src/modules is read: each /internal route template, put under the mount app.ts gives its router, must be one the
 * guard denies. A new router with /internal routes fails here until its mount is listed below and in the namespaces.
 */
const MODULES = path.resolve(__dirname, '../../../src/modules');
const MOUNTS: Record<string, readonly string[]> = {
  'auth/routes/userAccount.routes.ts': ['/api/v1/userAccount'],
  'configuration_manager/routes/cm_routes.ts': ['/api/v1/configurationManager'],
  'desktop_proxy/routes/desktop-proxy.routes.ts': ['/api/v1/desktop'],
  'enterprise_search/routes/es.routes.ts': [
    '/api/v1/conversations',
    '/api/v1/agents',
  ],
  'projects/routes/project.routes.ts': ['/api/v1/projects'],
  'storage/routes/storage.routes.ts': ['/api/v1/document'],
  'tokens_manager/routes/connectors.routes.ts': ['/api/v1/connectors'],
  'user_management/routes/org.routes.ts': ['/api/v1/org'],
  'user_management/routes/users.routes.ts': ['/api/v1/users'],
};
const ROUTE_FILE = /Router\(\)|router\.(get|post|put|patch|delete|use)\(/;
const TEMPLATE = /(['"`])(\/(?:[^'"`\s$]*\/)?internal(?:\/[^'"`\s$]*)?)\1/g;

const files = (dir: string): string[] =>
  readdirSync(dir, { withFileTypes: true }).flatMap((e) => {
    const full = path.join(dir, e.name);
    if (e.isDirectory()) return files(full);
    return e.name.endsWith('.ts') ? [full] : [];
  });

describe('internal-route namespaces cover every /internal route', () => {
  const internal = internalPathPattern([
    ...INTERNAL_ROUTE_NAMESPACES,
    ...EDITION_INTERNAL_ROUTE_NAMESPACES,
  ]);
  const concrete = (p: string): string => p.replace(/:[A-Za-z]+/g, 'p1');
  const found = files(MODULES).flatMap((file) => {
    const text = readFileSync(file, 'utf8');
    if (!ROUTE_FILE.test(text)) return [];
    return [...text.matchAll(TEMPLATE)].map((m) => ({
      file: path.relative(MODULES, file),
      template: m[2] as string,
    }));
  });

  it('finds the routers it guards (the scan reads something)', () => {
    expect(new Set(found.map((f) => f.file))).to.include.keys(
      Object.keys(MOUNTS),
    );
  });

  it('denies each /internal route under its mount', () => {
    const open: string[] = [];
    for (const { file, template } of found) {
      const paths = template.startsWith('/api/')
        ? [template]
        : (MOUNTS[file] ?? []).map((mount) => mount + template);
      if (!paths.some((p) => internal.test(concrete(p))))
        open.push(`${file}: ${template}`);
    }
    expect(
      open,
      'routes the guard would leave to public callers (list the mount)',
    ).to.deep.equal([]);
  });
});
