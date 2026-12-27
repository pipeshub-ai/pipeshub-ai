import type { McpAuthMode } from '@/app/(main)/workspace/mcp-servers/types';
import { DurableAdmissionError, type ErrorSource } from './harness-errors';
import { adminRefusals } from '@/lib/api/admin-refusals';
import { isReadableServerText, StreamError } from '@/lib/api/stream-errors';
import { parseUnavailableTools, type ToolsUnavailableNotice, type UnavailableTool } from './unavailable-tools';

/** A stream the server ended with RUN_ERROR; `code` and `details` say what the thread can offer. */
export class ChatStreamError extends Error {
  constructor(
    message: string,
    readonly code?: string,
    readonly details?: unknown
  ) {
    super(message);
    this.name = 'ChatStreamError';
  }
}

/** Kept on a failed reply's metadata so the thread can render an action for it. */
export interface ChatStreamErrorInfo {
  code: string;
  details?: unknown;
  /** A typed harness error, so the thread can offer its next step (UX-06). */
  source?: ErrorSource;
}

/** The code a refused turn had none for: it never reached the server. */
export const NO_RESPONSE_CODE = 'no_response';

/** The server saved the answer and only could not show it: the turn stands, so the chat is read again. */
export const ANSWER_SAVED = 'answer_saved';

export const answerWasSaved = (error: unknown): boolean =>
  error instanceof ChatStreamError && error.code === ANSWER_SAVED;

export function streamErrorInfo(error: unknown): ChatStreamErrorInfo | undefined {
  if (error instanceof DurableAdmissionError) return { code: error.code ?? NO_RESPONSE_CODE, source: 'admission' };
  return error instanceof ChatStreamError && error.code
    ? { code: error.code, details: error.details, source: 'run' }
    : undefined;
}

/**
 * What a failed row says. A refusal keeps the server's words when they read as a sentence for a person (D2: "This
 * agent is not shared with you" says more than any line the app could write), or when `knownCode` knows its code;
 * technical text reads as `generic`, so a raw error never reaches the screen. Text the app wrote stays.
 */
export function failedRowText(error: unknown, generic: string, knownCode: (code: string | undefined) => boolean): string {
  const text = error instanceof Error ? error.message : '';
  if (!text) return generic;
  const raw = error instanceof StreamError && error.serverText && !knownCode(error.code) && !isReadableServerText(text);
  return raw ? generic : text;
}

// A Private AI mode's refusal: the same turn is refused again until an admin changes the mode or the model.
const AI_MODE_REFUSALS: ReadonlySet<string> = new Set(['AI_MODE_AGENTS_OFF', 'AI_MODE_PLACEMENT_REFUSED']);

/** A refusal only an admin can lift: sending again, or sending what waits, would only be refused again. */
export const cannotRun = (info: ChatStreamErrorInfo | undefined): boolean =>
  AI_MODE_REFUSALS.has(info?.code ?? '') || adminRefusals().isRunCode(info?.code);

export const MCP_SERVER_CONFIG_MISSING = 'mcp_server_config_missing';
/** A reply that failed without a more specific code: the answer text is the error. */
export const ANSWER_FAILED = 'answer_failed';

export interface McpBlockedServer {
  instanceId: string;
  name: string;
  problem: 'not_found' | 'not_connected';
  authMode?: McpAuthMode;
  /** Everyone shares one credential, which only an administrator can enter. */
  sharedCredential: boolean;
}

export interface McpConfigMissingDetails {
  agentId?: string;
  /** The agent runs with its own credentials, which are set up in Agent Builder. */
  serviceAccount: boolean;
  servers: McpBlockedServer[];
}

const AUTH_MODES: ReadonlySet<string> = new Set<McpAuthMode>(['none', 'api_token', 'oauth', 'headers']);

function blockedServer(raw: unknown): McpBlockedServer | null {
  if (!raw || typeof raw !== 'object') return null;
  const s = raw as Record<string, unknown>;
  if (typeof s.instanceId !== 'string' || !s.instanceId) return null;
  if (s.problem !== 'not_found' && s.problem !== 'not_connected') return null;
  return {
    instanceId: s.instanceId,
    name: typeof s.name === 'string' && s.name ? s.name : s.instanceId,
    problem: s.problem,
    authMode: typeof s.authMode === 'string' && AUTH_MODES.has(s.authMode) ? (s.authMode as McpAuthMode) : undefined,
    sharedCredential: s.sharedCredential === true,
  };
}

/** The servers an agent chat was stopped on, or null when `info` is another error or malformed. */
export function mcpConfigMissingDetails(info: ChatStreamErrorInfo | undefined): McpConfigMissingDetails | null {
  if (info?.code !== MCP_SERVER_CONFIG_MISSING) return null;
  const details = info.details;
  if (!details || typeof details !== 'object') return null;
  const { agentId, serviceAccount, servers } = details as Record<string, unknown>;
  if (!Array.isArray(servers)) return null;
  const parsed = servers.map(blockedServer).filter((s): s is McpBlockedServer => s !== null);
  if (parsed.length === 0) return null;
  return {
    agentId: typeof agentId === 'string' && agentId ? agentId : undefined,
    serviceAccount: serviceAccount === true,
    servers: parsed,
  };
}

export const TOOLSET_CONFIG_MISSING = 'toolset_config_missing';

/** A legacy blocked MCP server in the shared item model. */
export function mcpServerAsItem(server: McpBlockedServer, serviceAccount: boolean): UnavailableTool {
  return {
    kind: 'mcp',
    instanceId: server.instanceId,
    displayName: server.name,
    problem: server.problem === 'not_found' ? 'not_found' : 'not_authenticated',
    ...(server.authMode ? { authMode: server.authMode } : {}),
    sharedCredential: server.sharedCredential,
    userCanConnect: !serviceAccount && !server.sharedCredential && server.problem === 'not_connected',
  };
}

/**
 * The tools a run was stopped on: `details.items` when the server sends them, else the MCP servers of an
 * older server's `details.servers`. Null for any other error.
 */
export function toolsBlockedDetails(info: ChatStreamErrorInfo | undefined): ToolsUnavailableNotice | null {
  if (info?.code !== MCP_SERVER_CONFIG_MISSING && info?.code !== TOOLSET_CONFIG_MISSING) return null;
  const details = info.details;
  if (!details || typeof details !== 'object') return null;
  const raw = details as Record<string, unknown>;
  const serviceAccount = raw.serviceAccount === true;
  const agentId = typeof raw.agentId === 'string' && raw.agentId ? raw.agentId : undefined;
  const items = parseUnavailableTools(raw.items);
  if (items.length > 0) return { agentId, serviceAccount, items };
  const legacy = mcpConfigMissingDetails(info);
  if (!legacy) return null;
  return {
    agentId: legacy.agentId,
    serviceAccount: legacy.serviceAccount,
    items: legacy.servers.map((server) => mcpServerAsItem(server, legacy.serviceAccount)),
  };
}
