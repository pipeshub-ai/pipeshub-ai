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

  it("lists and counts a project's plain chats only: an agent chat is never in a project", () => {
    const asked: Array<{ kind: unknown; mark: () => void }> = [];
    const guarded = {
      ...container,
      get: (id: string | symbol) =>
        id === CONVERSATION_TYPES.ConversationGuards
          ? {
              listScope: (kind: unknown) => {
                const mark = function listScope() {};
                asked.push({ kind, mark });
                return mark;
              },
            }
          : container.get(id),
    } as any;
    const router = createProjectsRouter(guarded);
    const kindOn = (method: string, path: string): unknown => {
      const layer = router.stack.find((l: any) => l.route?.path === path && l.route.methods[method]) as any;
      expect(layer, `${method} ${path}`).to.not.equal(undefined);
      const handlers: unknown[] = layer.route.stack.map((s: any) => s.handle);
      const scope = asked.find((a) => handlers.includes(a.mark));
      expect(scope, `${method} ${path} has a list scope`).to.not.equal(undefined);
      return scope!.kind;
    };
    expect(kindOn('get', '/:projectId/conversations')).to.equal('chat');
    // The project list's chat counts match the project's chat list.
    expect(kindOn('get', '/')).to.equal('chat');
  });
});
