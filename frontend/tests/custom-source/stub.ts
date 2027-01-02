import { expect, type Page, type Route } from '@playwright/test';

/** A stubbed server for the custom source browser tests. */

export const SECRET = 'sk-shown-once-4f9a';
export const ORG = 'org-1';
const USER = 'user-1';
const SHOTS = process.env.CUSTOM_SOURCE_SHOTS || 'test-results/custom-source';

const jwt = `x.${Buffer.from(JSON.stringify({ userId: USER, orgId: ORG, exp: 4_000_000_000 })).toString('base64url')}.x`;

export interface Server {
  flag: boolean;
  /** The Labs switches cannot be read. */
  flagsUnread?: boolean;
  /** Why the source is closed to readers until everything is sent again, or `false`: it is open. */
  closed: string | false;
  /** The address on hold that waits for a confirmation. */
  heldEmail?: string;
  /** A full sync that waits for an admin, or one that failed. */
  fullSync?: 'held' | 'failed';
  /** What confirming answers. */
  confirmResult?: 'applied' | 'checking';
  sources: Record<string, unknown>[];
  /** Per source, where a screen with several needs them to differ; else `credentials` and the counts below. */
  perSource?: Record<string, { credentials?: Record<string, unknown>[]; recordCounts?: Record<string, unknown> }>;
  /** Who the directory knows; anybody else is gone. */
  people?: Record<string, { fullName: string; profilePicture?: string }>;
  /** What All records lists, whatever the filter: a reader sees only what was shared with them. */
  records?: Record<string, unknown>[];
  credentials: Record<string, unknown>[];
  writes: string[];
  urls: string[];
}

export const source = (over: Record<string, unknown> = {}) => ({
  _key: 'src-1',
  name: 'CRM notes',
  type: 'Custom Source',
  appGroup: 'Custom Sources',
  appDescription: 'Content that another system pushes into PipesHub',
  appCategories: [],
  iconPath: '/icons/connectors/customsource.svg',
  supportedAuthTypes: ['NONE'],
  scope: 'team',
  isActive: true,
  isConfigured: true,
  ...over,
});

export async function stub(page: Page, over: Partial<Server> = {}): Promise<Server> {
  const server: Server = { flag: true, closed: false, sources: [source()], credentials: [], writes: [], urls: [], ...over };

  const answer = (route: Route, body: unknown, status = 200) =>
    route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });

  page.on('pageerror', (error) => console.log('PAGE ERROR', error.message, error.stack?.split('\n').slice(0, 4).join(' | ')));
  // Printed so that a screen that fails to show says why.
  page.on('console', (message) => {
    if (message.type() === 'error' && !message.text().startsWith('Failed to load resource')) console.log('CONSOLE', message.text().slice(0, 600));
  });
  await page.route('**/socket.io/**', (route) => route.abort());
  await page.route('**/api/**', async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname;
    const method = request.method();
    server.urls.push(request.url());
    if (method !== 'GET') server.writes.push(`${method} ${path}`);

    if (path === '/api/v1/userAccount/refresh/token') return answer(route, { accessToken: jwt });
    if (path === '/api/v1/health') return answer(route, { status: 'healthy', services: {} });
    if (path === '/api/v1/health/services') {
      return answer(route, { status: 'healthy', services: { query: 'healthy', connector: 'healthy' } });
    }
    if (path === '/api/v1/configurationManager/platform/feature-flags/effective') {
      if (server.flagsUnread) return answer(route, {}, 500);
      return answer(route, { featureFlags: { ENABLE_CUSTOM_SOURCES: server.flag } });
    }
    if (path === `/api/v1/users/${USER}`) {
      return answer(route, { _id: USER, orgId: ORG, fullName: 'Asha Admin', email: 'asha@example.com', role: 'admin', hasLoggedIn: true });
    }
    if (path.startsWith('/api/v1/userGroups/users/')) return answer(route, [{ type: 'admin', name: 'admin' }]);
    // No licence notice on this server: an empty body would break the shell's banners.
    if (path === '/api/v1/license/notice') return answer(route, {}, 404);
    if (path === '/api/v1/users/by-ids') {
      const { userIds } = request.postDataJSON() as { userIds: string[] };
      return answer(route, userIds.filter((id) => server.people?.[id]).map((id) => ({ _id: id, orgId: ORG, ...server.people![id] })));
    }
    if (path === '/api/v1/knowledgeBase/knowledge-hub/nodes' && server.records) {
      const items = server.records;
      return answer(route, {
        success: true, error: null, id: null, currentNode: null, parentNode: null, items, breadcrumbs: [],
        pagination: { limit: 50, totalItems: items.length, hasNext: false, hasPrev: false, startIndex: 1, endIndex: items.length },
        filters: { applied: {}, available: { connectors: [{ id: 'src-1', label: 'CRM notes', connectorType: 'Custom Source' }] } },
        permissions: { role: 'READER', canUpload: false, canCreateFolders: false, canEdit: false, canDelete: false, canManagePermissions: false },
      });
    }
    if (path === '/api/v1/connectors/registry') {
      // As the server does: listed for the team while the switch is on, without anything of a single source.
      const listed = server.flag && !server.flagsUnread && url.searchParams.get('scope') === 'team';
      const type = source({ _key: undefined, name: 'Custom Source', isActive: undefined, isConfigured: undefined });
      return answer(route, { connectors: listed ? [type] : [] });
    }
    if (path === '/api/v1/connectors' && method === 'GET') return answer(route, { connectors: server.sources });
    if (path === '/api/v1/connectors' && method === 'POST') {
      const { instanceName } = request.postDataJSON() as { instanceName: string };
      server.sources.push(source({ _key: 'src-2', name: instanceName }));
      return answer(route, { connector: { connectorId: 'src-2' } }, 201);
    }

    const [, id, rest] = /^\/api\/v1\/connectors\/([^/]+)(\/.*)?$/.exec(path) ?? [];
    if (id) {
      const own = server.perSource?.[id];
      if (rest === '/deletion') return answer(route, { connectorId: id, status: 'DELETING', startedAt: Date.now() - 60_000, recordsLeft: 420, retry: null });
      if (rest === '/progress' && own?.recordCounts) return answer(route, { data: { recordCounts: own.recordCounts } });
      if (rest === '/ingest-admin/credentials' && method === 'GET' && own?.credentials) return answer(route, { credentials: own.credentials });
      if (rest === '/progress') {
        return answer(route, {
          data: {
            indexing: { waiting: 360, inProgress: 8, failed: 12, perMinute: 1, etaSeconds: 21_600 },
            recordCounts: { total: 1280, indexed: 900, indexing: 368, failed: 12, indexingStatus: { COMPLETED: 900, QUEUED: 360, IN_PROGRESS: 8, FAILED: 12 } },
          },
        });
      }
      if (rest === '/toggle') {
        const { enabled } = request.postDataJSON() as { enabled: boolean };
        server.sources = server.sources.map((s) => (s._key === id ? { ...s, isActive: enabled } : s));
        return answer(route, { success: true });
      }
      if (!rest && method === 'DELETE') {
        server.sources = server.sources.filter((s) => s._key !== id);
        return answer(route, {});
      }
      if (rest === '/ingest-admin/settings') return answer(route, { itemsPerSource: null, reopenNeeded: server.closed !== false, reopenReason: server.closed || null });
      if (rest === '/ingest-admin/credentials') {
        if (method === 'GET') return answer(route, { credentials: server.credentials });
        server.credentials = [{ clientId: 'cl_7Qd2', createdAt: '2026-12-23T09:00:00Z', lastUsedAt: null }];
        return answer(route, { clientId: 'cl_7Qd2', clientSecret: SECRET, createdAt: '2026-12-23T09:00:00Z' }, 201);
      }
      if (rest?.startsWith('/ingest-admin/credentials/')) {
        server.credentials = [];
        return route.fulfill({ status: 204 });
      }
      if (rest === '/ingest-admin/full-sync') {
        const hold = { holdId: 'h-1', reason: 'too_many_deletes', notSeen: { items: 240, containers: 3, groups: 1 } };
        return answer(route, { held: server.fullSync === 'held' ? { hold } : null, failed: server.fullSync === 'failed' ? {} : null });
      }
      if (rest === '/ingest-admin/full-sync/h-1/decision') {
        server.fullSync = undefined;
        return answer(route, {});
      }
      if (rest === '/ingest-admin/problems') {
        return answer(route, {
          problems: [{ entity: 'item', id: 'contract-501', code: 'indexing_failed', message: 'The file could not be read.', at: '2026-12-23T10:14:00Z' }],
          nextCursor: null,
          hasMore: false,
        });
      }
      if (rest === '/ingest-admin/held-emails') {
        return answer(route, {
          heldEmails: [
            { email: server.heldEmail ?? 'dana.with.a.rather.long.address@example.com', released: true, seen: 'account-7' },
            { email: 'omar@example.com', released: false, seen: 'account-8' },
          ],
          nextCursor: null,
          hasMore: false,
        });
      }
      if (rest === '/ingest-admin/held-emails/confirm') return answer(route, { email: 'x', result: server.confirmResult ?? 'applied' });
    }
    // Everything else the shell asks for is not part of these screens.
    return answer(route, {});
  });

  await page.addInitScript((mark) => {
    window.localStorage.setItem('pipeshub_signed_in', mark);
  }, `${USER}:${ORG}`);
  return server;
}

/** No sideways scrolling anywhere, and a picture of the whole page (its content scrolls inside the shell). */
export async function capture(page: Page, name: string) {
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
  expect(overflow, `${name} scrolls sideways`).toBeLessThanOrEqual(0);
  const size = page.viewportSize()!;
  const height = await page.evaluate(
    (min) => Math.max(min, ...[...document.querySelectorAll('div')].map((el) => (el.scrollHeight > el.clientHeight && getComputedStyle(el).overflowY === 'auto' ? el.scrollHeight + 80 : 0))),
    size.height,
  );
  await page.setViewportSize({ width: size.width, height });
  // Two frames, so that what the taller window brought into view is painted before the picture.
  await page.evaluate(() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done))));
  await page.screenshot({ path: `${SHOTS}/${name}.png`, animations: 'disabled' });
  await page.setViewportSize(size);
}

/** Text the reader needs must not be cut off at the right edge of the window. */
export async function expectWithinWindow(page: Page, text: string) {
  const box = await page.getByText(text, { exact: true }).first().boundingBox();
  expect(box, text).not.toBeNull();
  expect(box!.x + box!.width).toBeLessThanOrEqual(page.viewportSize()!.width);
}

export const VIEWPORTS = { laptop: { width: 1366, height: 800 }, phone: { width: 375, height: 740 } };
