import { expect } from 'chai';
import { existsSync, readFileSync } from 'node:fs';
import { join } from 'node:path';
import * as yaml from 'js-yaml';

const SRC = join(__dirname, '../../src');
const ROUTE_FILE = join(SRC, 'modules/tokens_manager/routes/health-live.route.ts');

describe('GET /api/v1/health/live', () => {
  it('the live route does no I/O and sits before the limiter', () => {
    expect(existsSync(ROUTE_FILE), 'the live route file exists').to.equal(true);
    const route = readFileSync(ROUTE_FILE, 'utf8');
    const code = route.replace(/\/\*[\s\S]*?\*\//g, '').replace(/\/\/.*$/gm, '');
    // Nothing asynchronous, nothing from a container, a store, a client or a service.
    expect(code, 'await').to.not.match(/\bawait\b/);
    expect(code, 'async').to.not.match(/\basync\b/);
    expect(code, 'promise').to.not.match(/\bPromise\b|\.then\(/);
    const imports = [...code.matchAll(/from\s+'([^']+)'/g)].map((m) => m[1]);
    expect(imports).to.deep.equal(['express']);

    const app = readFileSync(join(SRC, 'app.ts'), 'utf8');
    const registered = app.indexOf('this.app.get(HEALTH_LIVE_PATH, livenessHandler)');
    const limiter = app.indexOf('createGlobalRateLimiter(');
    expect(registered, 'live route registered').to.be.greaterThan(-1);
    expect(limiter, 'limiter registered').to.be.greaterThan(-1);
    expect(registered).to.be.lessThan(limiter);
    // No auth or audience middleware between the start of the middleware setup and the route.
    const setup = app.slice(app.indexOf('private configureMiddleware'), registered);
    expect(setup).to.not.match(/authMiddleware|healthAudience|authenticate\(/);
  });

  it('is documented', () => {
    const spec = yaml.load(
      readFileSync(join(SRC, 'modules/api-docs/pipeshub-openapi.yaml'), 'utf8'),
    ) as {
      servers: Array<{ url: string }>;
      paths: Record<string, { get?: { security?: unknown[]; tags?: string[]; operationId?: string } }>;
    };
    expect(spec.servers[0]!.url).to.match(/\/api\/v1$/);
    const op = spec.paths['/health/live']?.get;
    expect(op, 'GET /health/live').to.not.equal(undefined);
    expect(op!.security).to.deep.equal([]);
    expect(op!.tags).to.deep.equal(['Health']);
  });
});
