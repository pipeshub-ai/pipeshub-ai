/**
 * MCP Servers Routes
 *
 * Auth/scope-gated proxy in front of the Python connectors service's
 * `/api/v1/mcp-servers` router (see `mcp_servers.controller.ts` for the
 * forwarding logic). Mirrors the `skills` module's route shape (auth +
 * `requireScopes` + per-route handler) rather than `toolsets`, since MCP is
 * a pure proxy with no Node-side Kafka/entity-event side effects.
 *
 * @module mcp_servers/routes
 */

import { Router } from 'express';
import { Container } from 'inversify';

import { AuthMiddleware } from '../../../libs/middlewares/auth.middleware';
import { requireScopes } from '../../../libs/middlewares/require-scopes.middleware';
import {
  requireSessionAuth,
  requireSessionAuthExcept,
} from '../../../libs/middlewares/require-session-auth.middleware';
import { OAuthScopeNames } from '../../../libs/enums/oauth-scopes.enum';
import { AppConfig } from '../../tokens_manager/config/config';
import {
  listMcpCatalog,
  listPopularMcpServers,
  getMcpCatalogTemplate,
  listMcpInstances,
  createMcpInstance,
  getMcpInstance,
  updateMcpInstance,
  deleteMcpInstance,
  getMcpLogos,
  setMcpInstanceLogo,
  removeMcpInstanceLogo,
  deleteUnreadableMcpInstances,
  authenticateMcpInstance,
  updateMcpCredentials,
  removeMcpCredentials,
  autoAuthenticateMcpInstance,
  reauthenticateMcpInstance,
  getMcpOAuthAuthorizationUrl,
  handleMcpOAuthCallback,
  refreshMcpOAuthToken,
  getMcpOAuthConfig,
  updateMcpOAuthConfig,
  discoverMcpOAuthMetadata,
  getMyMcpServers,
  getMcpInstanceTools,
  getAgentMcpServers,
  authenticateAgentMcpInstance,
  updateAgentMcpCredentials,
  removeAgentMcpCredentials,
  reauthenticateAgentMcpInstance,
  getAgentMcpOAuthAuthorizationUrl,
  getMyMcpToolRules,
  updateMyMcpToolRules,
} from '../controller/mcp_servers.controller';
import {
  bindPathLogFields,
  guardPathParams,
} from '../../../libs/middlewares/safe-path-params.middleware';

// What a token may send when it adds a server; the same list as Python's `_MCP_INSTANCE_ALLOWED`
// (`app/api/routes/mcp_servers.py`), which also refuses a token a STDIO `transport`. Anything else
// (`url`, `authorizationUrl`, `tokenUrl`, `headerName`, the STDIO command fields) is session-only.
const MCP_INSTANCE_CREATE_ALLOWED = {
  name: true,
  description: true,
  typeId: true,
  scope: true,
  transport: true,
  authMode: true,
  useAdminAuth: true,
  scopes: true,
} as const;

export function createMcpServersRouter(container: Container): Router {
  const router = Router();
  guardPathParams(router, 'typeId', 'instanceId', 'agentKey');
  bindPathLogFields(router, {
    instanceId: 'mcp_server_id',
    agentKey: 'agent_id',
  });
  const config = container.get<AppConfig>('AppConfig');
  const authMiddleware = container.get<AuthMiddleware>('AuthMiddleware');

  // ---- Catalog (read-only, in-memory templates) --------------------------

  router.get('/catalog', authMiddleware.authenticate, requireScopes(OAuthScopeNames.MCP_READ), listMcpCatalog(config));
  router.get('/catalog/:typeId', authMiddleware.authenticate, requireScopes(OAuthScopeNames.MCP_READ), getMcpCatalogTemplate(config));
  router.get(
    '/popular',
    authMiddleware.authenticate.bind(authMiddleware),
    requireScopes(OAuthScopeNames.MCP_READ),
    listPopularMcpServers(config),
  );

  // ---- Discovery / consumption (before '/instances/:instanceId' so 'my-mcp-servers' never matches as an id) --

  router.get('/my-mcp-servers', authMiddleware.authenticate, requireScopes(OAuthScopeNames.MCP_READ), getMyMcpServers(config));
  // The uploaded logos of the custom servers the caller can see.
  router.get(
    '/logos',
    authMiddleware.authenticate.bind(authMiddleware),
    requireScopes(OAuthScopeNames.MCP_READ),
    getMcpLogos(config),
  );

  // ---- OAuth callback / discovery (state-keyed, instance-agnostic paths) --

  router.get('/oauth/callback', authMiddleware.authenticate, requireScopes(OAuthScopeNames.MCP_WRITE), handleMcpOAuthCallback(config));
  // Discovery is required in *create* mode, before an instanceId exists — MCP_WRITE (not
  // READ): it is the same trust boundary as configuring an OAuth app. Python probes a
  // non-admin's URL under the public-only policy of a personal instance.
  router.post('/oauth/discover', authMiddleware.authenticate, requireScopes(OAuthScopeNames.MCP_WRITE), discoverMcpOAuthMetadata(config));

  // ---- Instances (org-wide ones admin-managed, personal ones owner-managed) --

  router.get('/instances', authMiddleware.authenticate, requireScopes(OAuthScopeNames.MCP_READ), listMcpInstances(config));
  // Session guards mirror Python's, so a token is refused before the request is forwarded.
  router.post('/instances', authMiddleware.authenticate, requireSessionAuthExcept(MCP_INSTANCE_CREATE_ALLOWED), requireScopes(OAuthScopeNames.MCP_WRITE), createMcpInstance(config));
  // Recovery after a lost SECRET_KEY (admin session, `replaceUnreadable: true`; Python decides the grant).
  router.post(
    '/instances/delete-unreadable',
    authMiddleware.authenticate.bind(authMiddleware),
    requireSessionAuth,
    requireScopes(OAuthScopeNames.MCP_DELETE),
    deleteUnreadableMcpInstances(config),
  );
  router.get('/instances/:instanceId', authMiddleware.authenticate, requireScopes(OAuthScopeNames.MCP_READ), getMcpInstance(config));
  router.put('/instances/:instanceId', authMiddleware.authenticate, requireSessionAuth, requireScopes(OAuthScopeNames.MCP_WRITE), updateMcpInstance(config));
  router.delete('/instances/:instanceId', authMiddleware.authenticate, requireScopes(OAuthScopeNames.MCP_DELETE), deleteMcpInstance(config));
  router.get('/instances/:instanceId/tools', authMiddleware.authenticate, requireScopes(OAuthScopeNames.MCP_READ), getMcpInstanceTools(config));
  router.put(
    '/instances/:instanceId/logo',
    authMiddleware.authenticate.bind(authMiddleware),
    requireScopes(OAuthScopeNames.MCP_WRITE),
    setMcpInstanceLogo(config),
  );
  // Removing a logo edits the server and destroys nothing, so it needs write, not delete.
  router.delete(
    '/instances/:instanceId/logo',
    authMiddleware.authenticate.bind(authMiddleware),
    requireScopes(OAuthScopeNames.MCP_WRITE),
    removeMcpInstanceLogo(config),
  );
  // Tool approvals: the caller's own rules.
  router.get(
    '/instances/:instanceId/my-tool-rules',
    authMiddleware.authenticate.bind(authMiddleware),
    requireScopes(OAuthScopeNames.MCP_READ),
    getMyMcpToolRules(config),
  );
  router.put(
    '/instances/:instanceId/my-tool-rules',
    authMiddleware.authenticate.bind(authMiddleware),
    requireScopes(OAuthScopeNames.MCP_WRITE),
    updateMyMcpToolRules(config),
  );

  // ---- Auth — API token / headers -----------------------------------------

  router.post('/instances/:instanceId/authenticate', authMiddleware.authenticate, requireScopes(OAuthScopeNames.MCP_WRITE), authenticateMcpInstance(config));
  router.put('/instances/:instanceId/credentials', authMiddleware.authenticate, requireScopes(OAuthScopeNames.MCP_WRITE), updateMcpCredentials(config));
  router.delete('/instances/:instanceId/credentials', authMiddleware.authenticate, requireScopes(OAuthScopeNames.MCP_DELETE), removeMcpCredentials(config));
  router.post('/instances/:instanceId/auto-authenticate', authMiddleware.authenticate, requireScopes(OAuthScopeNames.MCP_WRITE), autoAuthenticateMcpInstance(config));
  router.post('/instances/:instanceId/reauthenticate', authMiddleware.authenticate, requireScopes(OAuthScopeNames.MCP_WRITE), reauthenticateMcpInstance(config));

  // ---- OAuth + DCR (instance-scoped) --------------------------------------

  router.get('/instances/:instanceId/oauth/authorize', authMiddleware.authenticate, requireScopes(OAuthScopeNames.MCP_READ), getMcpOAuthAuthorizationUrl(config));
  router.post('/instances/:instanceId/oauth/refresh', authMiddleware.authenticate, requireScopes(OAuthScopeNames.MCP_WRITE), refreshMcpOAuthToken(config));
  router.get('/instances/:instanceId/oauth-config', authMiddleware.authenticate, requireScopes(OAuthScopeNames.MCP_READ), getMcpOAuthConfig(config));
  // An OAuth app holds a client secret.
  router.put('/instances/:instanceId/oauth-config', authMiddleware.authenticate, requireSessionAuth, requireScopes(OAuthScopeNames.MCP_WRITE), updateMcpOAuthConfig(config));

  // ---- Agent-scoped (service-account agent) MCP credentials --------------
  // Mirrors toolsets' `/agents/:agentKey/...` routes; Python independently
  // re-verifies agent edit access on every one of these.

  router.get('/agents/:agentKey', authMiddleware.authenticate, requireScopes(OAuthScopeNames.AGENT_READ), getAgentMcpServers(config));
  router.post('/agents/:agentKey/instances/:instanceId/authenticate', authMiddleware.authenticate, requireScopes(OAuthScopeNames.AGENT_WRITE), authenticateAgentMcpInstance(config));
  router.put('/agents/:agentKey/instances/:instanceId/credentials', authMiddleware.authenticate, requireScopes(OAuthScopeNames.AGENT_WRITE), updateAgentMcpCredentials(config));
  router.delete('/agents/:agentKey/instances/:instanceId/credentials', authMiddleware.authenticate, requireScopes(OAuthScopeNames.AGENT_WRITE), removeAgentMcpCredentials(config));
  router.post('/agents/:agentKey/instances/:instanceId/reauthenticate', authMiddleware.authenticate, requireScopes(OAuthScopeNames.AGENT_WRITE), reauthenticateAgentMcpInstance(config));
  router.get('/agents/:agentKey/instances/:instanceId/oauth/authorize', authMiddleware.authenticate, requireScopes(OAuthScopeNames.AGENT_WRITE), getAgentMcpOAuthAuthorizationUrl(config));

  return router;
}

export default createMcpServersRouter;
