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
 * src/modules is read: each /internal route template, put under the mount app.ts gives the router that defines it (the
 * top-level declaration it sits in), must be one the guard denies. A new router with /internal routes fails here until
 * its mount is listed below and in the namespaces.
 */
const MODULES = path.resolve(__dirname, '../../../src/modules');
const MOUNTS: Record<string, string> = {
  'auth/routes/userAccount.routes.ts#createUserAccountRouter':
    '/api/v1/userAccount',
  'configuration_manager/routes/cm_routes.ts#createConfigurationManagerRouter':
    '/api/v1/configurationManager',
  'custom_source/credential.routes.ts#createCredentialRouter':
    '/api/v1/connectors',
  'desktop_proxy/routes/desktop-proxy.routes.ts#createDesktopProxyRouter':
    '/api/v1/desktop',
  'enterprise_search/routes/es.routes.ts#createConversationalRouter':
    '/api/v1/conversations',
  'enterprise_search/routes/es.routes.ts#createAgentConversationalRouter':
    '/api/v1/agents',
  'projects/routes/project.routes.ts#createProjectsRouter': '/api/v1/projects',
  'storage/routes/ingest-uploads.routes.ts#addIngestUploadRoutes': '/api/v1/document',
  'storage/routes/storage.routes.ts#createStorageRouter': '/api/v1/document',
  'tokens_manager/routes/connectors.routes.ts#createConnectorRouter':
    '/api/v1/connectors',
  'user_management/routes/org.routes.ts#createOrgRouter': '/api/v1/org',
  'user_management/routes/users.routes.ts#createUserRouter': '/api/v1/users',
};
const ROUTE_FILE = /Router\(\)|router\.(get|post|put|patch|delete|use)\(/;
const TEMPLATE = /(['"`])(\/(?:[^'"`\s$]*\/)?internal(?:\/[^'"`\s$]*)?)\1/g;
// A top-level declaration: the router factory (or constant) that owns the templates below it.
const DECLARATION =
  /^(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:function\s*\*?\s*|const\s+|let\s+|var\s+|class\s+)(\w+)/;

const owner = (text: string, index: number): string => {
  let name = '(module)';
  for (const line of text.slice(0, index).split('\n')) {
    const m = DECLARATION.exec(line);
    if (m?.[1]) name = m[1];
  }
  return name;
};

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
    // Comment lines are dropped: a path a comment mentions is no route.
    const text = readFileSync(file, 'utf8').replace(
      /^\s*(?:\/\/|\/\*|\*).*$/gm,
      '',
    );
    if (!ROUTE_FILE.test(text)) return [];
    return [...text.matchAll(TEMPLATE)].map((m) => ({
      router: `${path.relative(MODULES, file)}#${owner(text, m.index)}`,
      template: m[2] as string,
    }));
  });

  it('finds the routers it guards (the scan reads something)', () => {
    expect(new Set(found.map((f) => f.router))).to.include.keys(
      Object.keys(MOUNTS),
    );
  });

  it('denies each /internal route under the mount of the router that defines it', () => {
    const open: string[] = [];
    for (const { router, template } of found) {
      const mount = MOUNTS[router];
      const full = template.startsWith('/api/')
        ? template
        : mount === undefined
          ? undefined
          : mount + template;
      if (full === undefined || !internal.test(concrete(full)))
        open.push(`${router}: ${template}`);
    }
    expect(
      open,
      'routes the guard would leave to public callers (list the mount)',
    ).to.deep.equal([]);
  });
});
