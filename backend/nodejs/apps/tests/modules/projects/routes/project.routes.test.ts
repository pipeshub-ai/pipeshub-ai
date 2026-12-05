import 'reflect-metadata';
import { expect } from 'chai';
import { createProjectsRouter } from '../../../../src/modules/projects/routes/project.routes';
import { requireProjectsEnabled } from '../../../../src/modules/projects/utils/projects-feature';
import { CONVERSATION_TYPES } from '../../../../src/modules/enterprise_search/services/conversation/conversation.types';

describe('projects/routes/project.routes', () => {
  const authenticate = function authenticate() {};
  const scoped = function scoped() {};
  const scopedTokenValidator = () => scoped;
  const container = {
    get: (id: string | symbol) =>
      id === 'AuthMiddleware'
        ? { authenticate, scopedTokenValidator }
        : id === CONVERSATION_TYPES.ConversationGuards
          ? { listScope: () => function listScope() {} }
          : {},
  } as any;

  it('checks the Projects flag after authenticate on every user route', () => {
    const router = createProjectsRouter(container);
    const routes = router.stack.filter((layer: any) => layer.route);

    expect(router.stack.length).to.equal(routes.length);
    expect(routes.length).to.be.greaterThan(0);
    for (const layer of routes as any[]) {
      if (layer.route.stack.some((s: any) => s.handle === scoped)) continue;
      const handlers: unknown[] = layer.route.stack.map((s: any) => s.handle);
      const auth = handlers.indexOf(authenticate);
      expect(auth, layer.route.path).to.be.greaterThan(-1);
      expect(handlers.indexOf(requireProjectsEnabled), layer.route.path).to.equal(auth + 1);
    }
  });

  it('serves the service-token purge route without a user or the Projects flag', () => {
    const router = createProjectsRouter(container);
    const purge = router.stack.find((layer: any) => layer.route?.path === '/internal/purge') as any;
    const handlers: unknown[] = purge.route.stack.map((s: any) => s.handle);
    expect(handlers).to.include(scoped);
    expect(handlers).to.not.include(authenticate);
    expect(handlers).to.not.include(requireProjectsEnabled);
  });
});
