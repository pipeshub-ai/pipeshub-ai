/**
 * ADR-MEM-04: `forget_memory`'s two internal routes carry a per-run rate limit after their attempt-token guard, as the
 * schedules toolset's do (CodeQL js/missing-rate-limiting): each forget needs a person's approval, so a run asking
 * faster than a person answers is a broken or hostile worker.
 */
import { expect } from 'chai';
import { Container } from 'inversify';
import { createAgentHarnessInternalRouter } from '../../../src/modules/agent-harness/transport/internal-routes';
import {
  AGENT_HARNESS_AUTHORITY,
  AGENT_HARNESS_EXECUTION_SERVICE,
  AGENT_HARNESS_MEMORIES,
} from '../../../src/modules/agent-harness/binders/tokens';

interface RouteLayer {
  route?: { path: string; methods: Record<string, boolean>; stack: Array<{ handle: unknown }> };
}

const isLimiter = (handle: unknown): boolean =>
  typeof handle === 'function' && typeof (handle as { resetKey?: unknown }).resetKey === 'function';

describe('ADR-MEM-04: the forget routes are rate-limited per run', () => {
  const container = new Container();
  container.bind(AGENT_HARNESS_AUTHORITY).toConstantValue({});
  container.bind(AGENT_HARNESS_EXECUTION_SERVICE).toConstantValue({});
  container.bind(AGENT_HARNESS_MEMORIES).toConstantValue({});
  const routes = (createAgentHarnessInternalRouter(container).stack as RouteLayer[])
    .filter((layer) => layer.route?.path.startsWith('/runs/:runId/memories/:memoryId') === true)
    .flatMap((layer) =>
      Object.keys(layer.route!.methods).map((method) => ({
        route: `${method.toUpperCase()} ${layer.route!.path}`,
        limited: layer.route!.stack.some((entry) => isLimiter(entry.handle)),
      })),
    );

  it('mounts the check and the forget, each limited', () => {
    expect(routes.map((r) => r.route).sort()).to.deep.equal([
      'GET /runs/:runId/memories/:memoryId/forgettable',
      'POST /runs/:runId/memories/:memoryId/forget',
    ]);
    expect(routes.filter((r) => !r.limited)).to.deep.equal([]);
  });
});
