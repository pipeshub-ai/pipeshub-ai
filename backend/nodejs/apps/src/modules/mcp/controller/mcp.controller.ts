/**
 * MCP (Model Context Protocol) Controller
 *
 * Handles MCP JSON-RPC requests by creating a per-request MCP server
 * connected via StreamableHTTP transport.
 */

import { createHash } from 'crypto';
import { KeyObject } from 'node:crypto';
import { getCurrentOrgId } from '../../../libs/context/orgContext';
import {
  bindLogContext,
  getRequestContext,
  injectRequestHeaders,
} from '../../../libs/context/request-context';
import { Response, NextFunction } from 'express';
import { StreamableHTTPServerTransport } from '@modelcontextprotocol/sdk/server/streamableHttp.js';
import { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import { Logger, getLogLevel } from '../../../libs/services/logger.service';
import { AppConfig } from '../../tokens_manager/config/config';
import {
  MCP_RELAY_HEADER,
  relayKey,
  signMcpRelay,
} from '../../../libs/middlewares/mcp-relay';
import { sendMcpError } from '../middlewares/mcp-guard.middleware';
import { markScopeDenied } from '../../../libs/middlewares/agent-call-hooks';
import {
  AGENTS_TOOL,
  AGENTS_TOOL_SCOPES,
  insufficientScopeChallenge,
  missingToolScopes,
} from '../step-up';
import { emitPlatformEvent } from '../../../libs/platform-events';
import type {
  McpCaller,
  PlatformEvents,
} from '../../../libs/platform-events/events';
import {
  emailDomain,
  HEADER_CLIENT_CHANNEL,
  requestClient,
} from '../../../libs/utils/request-client.utils';
import {
  PAT_APP_CLIENT_ID_PREFIX,
  SERVICE_TOKEN_APP_CLIENT_ID_PREFIX,
} from '../../oauth_provider/constants/constants';
import { PUBLIC_MCP_TOOLS } from '../constants/allowed-tools';
import { SURFACE_HEADER } from '../../agent-harness/transport/surface-header';
import { OAuthScopeNames } from '../../../libs/enums/oauth-scopes.enum';
import {
  CODE_GRAPH_INSTRUCTIONS,
  CODE_GRAPH_TOOL_NAMES,
  callerHasCodeRepos,
  registerCodeGraphTools,
  ToolRegistrar,
} from '../code-graph.tools';
import {
  ENTITY_TOOL_NAMES,
  callerEntityCapabilities,
  withoutDisabledEntityTools,
  entityInstructions,
  registerEntityTools,
  registerUnavailableEntityTools,
  unavailableEntityInstructions,
} from '../entity.tools';
import {
  mcpAccessPolicyOf,
  toolTurnedOff,
  toolTurnedOffMessage,
} from '../access-policy';
import {
  inRepoToolWrites,
  McpToolCatalog,
  registeredTools,
  withPackageTools,
} from '../tool-catalog';
import { extendMcpServer } from '../../../edition';
import { mcpLinkRouting } from '../public-links';
import { withSection } from '../instructions';
import { serverIcons } from '../server-icons';

const logger = Logger.getInstance({
  service: 'MCPController',
});

/** `withSection`, with a debug line when the section did not fit. */
function servedWith(
  instructions: string,
  section: string,
  name: string,
): string {
  const served = withSection(instructions, section);
  if (section !== '' && served === instructions) {
    logger.debug('mcp.instructions.section_left_out', {
      section: name,
      instructions_length: instructions.length,
      section_length: section.length,
    });
  }
  return served;
}

// ESM-only modules — imported eagerly at module load, Node caches the result
const mcpServerModule = import('@pipeshub-ai/mcp/esm/mcp-server/server.js');
const coreModule = import('@pipeshub-ai/mcp/esm/core.js');
const httpModule = import('@pipeshub-ai/mcp/esm/lib/http.js');
const oauthScopesModule =
  import('@pipeshub-ai/mcp/esm/mcp-server/oauth-scopes.js');

/**
 * Activation signals for the MCP path. The transport is stateless, so every
 * request carries one JSON-RPC message; `initialize` is a client connecting,
 * `tools/call` is it doing work. Only names are recorded, never arguments.
 */
/** Who is calling, for the MCP platform events. The address itself is never
 *  included: the domain says which organisation without naming a person, and
 *  the user id already identifies them where that is needed. */
function mcpCaller(req: AuthenticatedUserRequest): McpCaller {
  const user = req.user ?? {};
  const email = typeof user.email === 'string' ? user.email : undefined;
  const clientId =
    typeof user.oauthClientId === 'string' ? user.oauthClientId : '';
  const authType = clientId.startsWith(PAT_APP_CLIENT_ID_PREFIX)
    ? 'pat'
    : user.isOAuth === true
      ? 'oauth'
      : 'session';
  return {
    orgId: typeof user.orgId === 'string' ? user.orgId : undefined,
    userId: typeof user.userId === 'string' ? user.userId : undefined,
    emailDomain: emailDomain(email),
    authType,
    // Which client and which of our channels: for a stateless transport,
    // every request has to say it, not only initialize.
    // Service tokens are OAuth too, but their client id is an internal
    // per-org placeholder like the PAT one, not an app.
    ...(authType === 'oauth' &&
    clientId &&
    !clientId.startsWith(SERVICE_TOKEN_APP_CLIENT_ID_PREFIX)
      ? { oauthClientId: clientId }
      : {}),
    ...requestClient(req.headers),
  };
}

/** What `mcp.client.connected` carries, or undefined when this request is not
 *  an initialize. Announcing is left to the caller, which has to wait for the
 *  handshake to actually succeed. */
function mcpConnectedProps(
  req: AuthenticatedUserRequest,
): PlatformEvents['mcp.client.connected'] | undefined {
  const body = req.body as
    { method?: unknown; params?: Record<string, unknown> } | undefined;
  if (body?.method !== 'initialize') return undefined;
  const clientInfo = (body.params?.clientInfo ?? {}) as Record<string, unknown>;
  return {
    ...mcpCaller(req),
    clientName:
      typeof clientInfo.name === 'string' ? clientInfo.name : undefined,
    clientVersion:
      typeof clientInfo.version === 'string' ? clientInfo.version : undefined,
  };
}

/** What `mcp.tool.called` carries, or undefined when this request is not a
 *  tools/call. Announced once the transport has served the request, so a
 *  request the server could not handle at all is not counted as a call. */
function mcpToolCallProps(
  req: AuthenticatedUserRequest,
): PlatformEvents['mcp.tool.called'] | undefined {
  const body = req.body as
    { method?: unknown; params?: Record<string, unknown> } | undefined;
  if (body?.method !== 'tools/call') return undefined;
  return {
    ...mcpCaller(req),
    tool: typeof body.params?.name === 'string' ? body.params.name : undefined,
  };
}

/** Whether this request can reach a code tool: initialize (whose instructions
 *  name the code tools), a listing, or a call to one. Anything else skips the
 *  repo check the code tools would cost. */
function reachesCodeTools(body: unknown): boolean {
  if (Array.isArray(body)) return body.some(reachesCodeTools);
  const message = body as
    { method?: unknown; params?: { name?: unknown } } | undefined;
  if (message?.method === 'tools/list' || message?.method === 'initialize') {
    return true;
  }
  return (
    message?.method === 'tools/call' &&
    (CODE_GRAPH_TOOL_NAMES as readonly unknown[]).includes(message.params?.name)
  );
}

/** Whether this request can reach an entity tool: initialize (whose
 *  instructions name them), a listing, or a call to one. Anything else skips
 *  the capabilities check the entity tools cost. */
function reachesEntityTools(body: unknown): boolean {
  if (Array.isArray(body)) return body.some(reachesEntityTools);
  const message = body as
    { method?: unknown; params?: { name?: unknown } } | undefined;
  if (message?.method === 'tools/list' || message?.method === 'initialize') {
    return true;
  }
  return (
    message?.method === 'tools/call' &&
    (ENTITY_TOOL_NAMES as readonly unknown[]).includes(message.params?.name)
  );
}

/** Session users pass, as in requireScopes; an OAuth token or PAT needs semantic:read or semantic:write. */
function maySearch(user: Record<string, unknown> | undefined): boolean {
  if (!user?.isOAuth) return true;
  const scopes: unknown = user.oauthScopes;
  return (
    Array.isArray(scopes) &&
    (scopes.includes(OAuthScopeNames.SEMANTIC_READ) ||
      scopes.includes(OAuthScopeNames.SEMANTIC_WRITE))
  );
}

/**
 * The scopes a tool needs, as the package states them for its own tools. The
 * agents tool is mounted only for a token that can chat, so it needs that scope
 * too. The entity tools are this app's: a token holding neither search scope is asked
 * for semantic:read, the one the query service's entity routes need.
 */
export function toolScopes(
  held: readonly string[],
  packageScopes: (tool: string) => readonly string[] | undefined,
): (tool: string) => readonly string[] | undefined {
  return (tool) => {
    if (tool === AGENTS_TOOL) return AGENTS_TOOL_SCOPES;
    if (!(ENTITY_TOOL_NAMES as readonly string[]).includes(tool))
      return packageScopes(tool);
    return held.includes(OAuthScopeNames.SEMANTIC_WRITE)
      ? []
      : [OAuthScopeNames.SEMANTIC_READ];
  };
}

/** Whether a JSON-RPC message or batch calls a tool. */
function callsATool(body: unknown): boolean {
  if (Array.isArray(body)) return body.some(callsATool);
  return (body as { method?: unknown } | undefined)?.method === 'tools/call';
}

/** Session users pass, as in requireScopes; an OAuth token or PAT needs code:read. */
function mayReadCode(user: Record<string, unknown> | undefined): boolean {
  if (!user?.isOAuth) return true;
  const scopes: unknown = user.oauthScopes;
  return Array.isArray(scopes) && scopes.includes(OAuthScopeNames.CODE_READ);
}

/** The scopes an OAuth token or PAT holds; undefined for a caller that is not scope-limited. */
function heldOAuthScopes(
  user: Record<string, unknown> | undefined,
): string[] | undefined {
  if (user?.isOAuth !== true) return undefined;
  const scopes: unknown = user.oauthScopes;
  return Array.isArray(scopes)
    ? scopes.filter((s): s is string => typeof s === 'string')
    : [];
}

/**
 * The audit trail of tool calls: who called which tool through which app, for how long and
 * whether it failed. Argument names only, never their values or what the tool returned.
 */
function auditToolCall(
  req: AuthenticatedUserRequest,
  call: {
    tool: string;
    durationMs: number;
    isError: boolean;
    argumentNames: string[];
  },
): void {
  const user: Record<string, unknown> | undefined = req.user;
  // org and user fill the line only when the request's context has none.
  logger.info('mcp.tool_call.end', {
    org_id: getCurrentOrgId(),
    user_id: typeof user?.userId === 'string' ? user.userId : undefined,
    tool: call.tool,
    duration_ms: Math.round(call.durationMs),
    outcome: call.isError ? 'failure' : 'success',
    client_id: user?.oauthClientId,
    argument_names: call.argumentNames,
    event_name: 'mcp.tool_call.end',
  });
}

/** The client's session id and the JSON-RPC id, on every later line of this /mcp request. */
function bindMcpLogFields(req: AuthenticatedUserRequest): void {
  // Every /mcp caller is an MCP client, whatever its User-Agent: its lines and its tools' calls say mcp (logs only).
  const ctx = getRequestContext();
  if (ctx) ctx.originChannel = 'mcp';
  const session = req.headers['mcp-session-id'];
  const body = req.body as { id?: unknown } | undefined;
  bindLogContext({
    // Both are the client's: bounded and stripped to the request id's charset before they reach a line.
    mcp_session:
      typeof session === 'string'
        ? session.replace(/[^A-Za-z0-9._:-]/g, '').slice(0, 64) || undefined
        : undefined,
    jsonrpc_id:
      typeof body?.id === 'number' || typeof body?.id === 'string'
        ? String(body.id)
            .replace(/[^A-Za-z0-9._:-]/g, '')
            .slice(0, 64) || undefined
        : undefined,
  });
}

/**
 * Handle an MCP JSON-RPC request (initialize, tool calls, SSE, session termination).
 * Creates a stateless MCP server per request, connected to the PipeshubCore SDK
 * using the caller's bearer token.
 */
export const handleMCPRequest = (appConfig: AppConfig) => {
  // Built on first use, not with the router: the secret is read once the config is loaded.
  let relaySigningKey: KeyObject | undefined;
  return async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      bindMcpLogFields(req);
      // Extract the raw Bearer token from the Authorization header for the MCP SDK
      const token = req.headers.authorization?.replace('Bearer ', '') || '';
      const serverURL = `${appConfig.oauthBackendUrl}/api/v1`;

      const { createMCPServer } = await mcpServerModule;
      const { PipeshubCore } = await coreModule;
      const { HTTPClient } = await httpModule;
      const { requiredOAuthScopes } = await oauthScopesModule;

      const policy = mcpAccessPolicyOf(res);
      // Before the step-up: a tool an admin turned off must not send the client asking for scopes.
      const turnedOff = await toolTurnedOff(req.body, policy, () =>
        McpToolCatalog.isWriteTool(),
      );
      if (turnedOff) {
        sendMcpError(res, 403, toolTurnedOffMessage(turnedOff));
        return;
      }

      const held = heldOAuthScopes(req.user);
      if (held) {
        const missing = missingToolScopes(
          req.body,
          held,
          toolScopes(held, requiredOAuthScopes),
        );
        if (missing.length > 0) {
          markScopeDenied(req);
          res.set(
            'WWW-Authenticate',
            insufficientScopeChallenge(
              held,
              missing,
              `${appConfig.oauthIssuer}/.well-known/oauth-protected-resource/mcp`,
            ),
          );
          sendMcpError(
            res,
            403,
            `This needs the ${missing.join(', ')} permission, which this connection was not given. Connect again and allow it.`,
          );
          return;
        }
      }

      const transport = new StreamableHTTPServerTransport({
        sessionIdGenerator: undefined,
      });
      // The tools call the REST API over loopback; the header tells it those calls belong to this one.
      relaySigningKey ??= relayKey(appConfig.scopedJwtSecret);
      const relay = signMcpRelay(relaySigningKey, token);
      const requestContext = getRequestContext();
      if (requestContext) requestContext.mcpRelay = relay;
      const links = mcpLinkRouting(serverURL, appConfig.frontendUrl);
      const httpClient = new HTTPClient().addHook(
        'beforeRequest',
        (request) => {
          request.headers.set(MCP_RELAY_HEADER, relay);
          // The tools' REST calls are this request's: its id and channel, not the package's fresh `mcp-` id.
          for (const [name, value] of Object.entries(injectRequestHeaders())) {
            request.headers.set(name, value);
          }
          // Usage classification of the loopback call: still MCP, now that the `mcp-` id prefix is gone.
          request.headers.set(HEADER_CLIENT_CHANNEL, 'mcp');
          // The chat routes stream an MCP client the answer-only view (P1b C-5).
          request.headers.set(SURFACE_HEADER, 'mcp');
          return links.toLoopback(request);
        },
      );

      const { server: mcpServer, fromPackage } = withPackageTools(
        createMCPServer({
          logger: {
            level: getLogLevel(),
            info: logger.info.bind(logger),
            debug: logger.debug.bind(logger),
            warning: logger.warn.bind(logger),
            error: logger.error.bind(logger),
          },
          dynamic: false,
          allowedTools: [...PUBLIC_MCP_TOOLS],
          // Always offer the citations card. This server is built per request, so it never
          // sees the client's `initialize` and the package would guess from the last one
          // made with this token. Claude's tool loader and its chat share a token and
          // disagree, so the guess flips mid-chat. A client without MCP Apps gets the
          // sources as text from the same call.
          apps: true,
          // Which write tools show is decided by the scopes the token holds (below), not by a guess from the kb scopes.
          scopes: policy.allowWriteTools ? undefined : ['read'],
          // Tools are listed only when the token holds every scope they need.
          grantedOAuthScopes: held,
          // Chat runs the person's connected actions only for a token allowed to run agents.
          allowChatActions:
            policy.allowWriteTools &&
            (held === undefined ||
              held.includes(OAuthScopeNames.AGENT_EXECUTE)),
          // Without chat the package also cuts the instructions and descriptions that point at it.
          ...(policy.disabledTools.includes('pipeshub_chat')
            ? { chat: false }
            : {}),
          onToolCall: (call) => {
            auditToolCall(req, call);
          },
          serverURL,
          getSDK: () =>
            new PipeshubCore({
              security: { bearerAuth: token },
              serverURL: links.serverURL,
              httpClient,
            }),
        }),
      );

      // shortcut: @pipeshub-ai/mcp takes no icons and the SDK has no setter; pass them there once it does.
      const identity = mcpServer.server as unknown as
        { _serverInfo?: Record<string, unknown> } | undefined;
      if (identity?._serverInfo) {
        identity._serverInfo = {
          ...identity._serverInfo,
          icons: serverIcons(appConfig.oauthIssuer),
        };
      }

      const codeDeps = {
        aiBackend: appConfig.aiBackend,
        authorization: req.headers.authorization ?? '',
      };
      if (
        reachesCodeTools(req.body) &&
        CODE_GRAPH_TOOL_NAMES.some(
          (name) => !policy.disabledTools.includes(name),
        ) &&
        mayReadCode(req.user) &&
        (await callerHasCodeRepos(
          codeDeps,
          // Per token too: an app's knowledge limit narrows which repos it reads.
          `${req.user?.orgId}:${req.user?.userId}:${createHash('sha256').update(codeDeps.authorization).digest('hex')}`,
        ))
      ) {
        // A client asking for code only (`/mcp?tools=code`) is not sent the
        // document tools or their instructions, which it would re-read every turn.
        const codeOnly = req.query.tools === 'code';
        // Only listings are narrowed: a batch that also calls a document tool keeps it.
        if (codeOnly && !callsATool(req.body)) {
          Object.values(registeredTools(mcpServer)).forEach((tool) => {
            tool.remove();
          });
        }
        // The package's McpServer is typed against its own zod 4; comparing that
        // generic signature to ToolRegistrar's exceeds tsc's instantiation depth.
        registerCodeGraphTools(mcpServer as unknown as ToolRegistrar, codeDeps);
        // shortcut: the SDK has no setter for instructions and @pipeshub-ai/mcp
        // builds them; move this there once it takes extra sections.
        const server = mcpServer.server as unknown as {
          _instructions?: string;
        };
        server._instructions = codeOnly
          ? CODE_GRAPH_INSTRUCTIONS.trimStart()
          : servedWith(
              server._instructions ?? '',
              CODE_GRAPH_INSTRUCTIONS,
              'code',
            );
      }

      if (
        req.query.tools !== 'code' &&
        reachesEntityTools(req.body) &&
        ENTITY_TOOL_NAMES.some(
          (name) => !policy.disabledTools.includes(name),
        ) &&
        maySearch(req.user)
      ) {
        // The flags behind each action are the deployment's and the org's:
        // only the actions this caller is served are mounted.
        const answered = await callerEntityCapabilities(
          codeDeps,
          `${getCurrentOrgId()}:${req.user?.userId}:${createHash('sha256').update(codeDeps.authorization).digest('hex')}`,
        );
        // The cast is for tsc, as for the code tools above: without it, it exceeds its instantiation depth.
        const registrar = mcpServer as unknown as ToolRegistrar;
        let section: string;
        if (answered) {
          const capabilities = withoutDisabledEntityTools(
            answered,
            policy.disabledTools,
          );
          registerEntityTools(registrar, codeDeps, capabilities);
          section = entityInstructions(capabilities);
        } else {
          // The query service is down: the tools say so instead of vanishing.
          const names = ENTITY_TOOL_NAMES.filter(
            (name) => !policy.disabledTools.includes(name),
          );
          registerUnavailableEntityTools(registrar, names);
          section = unavailableEntityInstructions(names);
        }
        if (section !== '') {
          const server = mcpServer.server as unknown as {
            _instructions?: string;
          };
          server._instructions = servedWith(
            server._instructions ?? '',
            section,
            'entities',
          );
        }
      }

      const served = new Set(Object.keys(registeredTools(mcpServer)));
      await extendMcpServer(mcpServer, httpClient, req);
      const mounted = registeredTools(mcpServer);
      // The hook may change the tools served, never add one: an added tool is in no catalog, so the write switch,
      // the scope step-up and the admin's tool list would all miss it.
      for (const name of Object.keys(mounted)) {
        if (!served.has(name)) mounted[name]?.remove();
      }
      for (const name of policy.disabledTools) mounted[name]?.remove();
      // The package hides its own write tools under the `read` scope; this app's tools are hidden here.
      if (!policy.allowWriteTools) {
        for (const [name, tool] of Object.entries(mounted)) {
          if (!fromPackage.has(name) && inRepoToolWrites(tool)) tool.remove();
        }
      }

      // A client that hangs up cancels the call: closing aborts the running handlers' signals.
      res.on('close', () => {
        mcpServer.close().catch((error: unknown) => {
          logger.warn('Closing the MCP server failed', {
            error: error instanceof Error ? error.message : String(error),
          });
        });
      });
      await mcpServer.connect(transport);
      const connectedProps = mcpConnectedProps(req);
      const toolCallProps = mcpToolCallProps(req);
      await transport.handleRequest(req, res, req.body);
      // Each request gets its own server, so the client's later
      // "initialized" notification never reaches this one. Count an accepted
      // initialize: a refused one can still answer HTTP 200 with a JSON-RPC
      // error, and the server keeps the client's info only once it accepts.
      if (
        connectedProps &&
        res.statusCode < 400 &&
        mcpServer.server.getClientVersion()
      ) {
        emitPlatformEvent('mcp.client.connected', connectedProps);
      }
      // The transport answers JSON-RPC errors (unknown tool, tool failure)
      // inside a 200 body, so this counts "served", not "succeeded"; a
      // transport failure throws above and is not counted.
      if (toolCallProps && res.statusCode < 400) {
        emitPlatformEvent('mcp.tool.called', toolCallProps);
      }

      const body = req.body as { method?: unknown } | undefined;
      const jsonRpcMethod =
        typeof body?.method === 'string' ? body.method : undefined;
      // The access line is the request's line; it lacks the JSON-RPC method.
      logger.debug('MCP request completed', { jsonrpc_method: jsonRpcMethod });
    } catch (error: any) {
      // Logged once, by the error middleware.
      next(error);
    }
  };
};
