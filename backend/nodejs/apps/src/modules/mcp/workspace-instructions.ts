/**
 * The workspace's own instructions for MCP clients: the Agent prompt from
 * Workspace → Prompts, when the admin switched on sending it to MCP. The
 * server puts them ahead of its own instructions.
 */

import { withTimeout } from '../../libs/services/cache/fail-fast-cache';
import { Logger } from '../../libs/services/logger.service';
import {
  readSystemPrompts,
  SystemPromptsReadStore,
} from '../configuration_manager/utils/system-prompts';

const logger = Logger.getInstance({ service: 'McpWorkspaceInstructions' });

/** Where an org's prompts are read from. */
export type SystemPromptsStoreForOrg = (
  orgId: string,
) => Promise<SystemPromptsReadStore>;

/** How long a process keeps an org's instructions: an admin's save reaches every instance within this. */
export const MCP_WORKSPACE_INSTRUCTIONS_TTL_MS = 5_000;

/** How long an answer waits for the read: the text is optional, and the store's own deadline is seconds per call. */
export const MCP_WORKSPACE_INSTRUCTIONS_DEADLINE_MS = 1_000;

const CACHE_MAX_KEYS = 10_000;

const cached = new Map<string, { text: string | undefined; at: number }>();

/** `at` is when the read began. A slow read that ends after a later one never replaces its text. */
function remember(orgId: string, text: string | undefined, at: number): void {
  if ((cached.get(orgId)?.at ?? at) > at) return;
  cached.delete(orgId);
  if (cached.size >= CACHE_MAX_KEYS) {
    const oldest = cached.keys().next().value;
    if (oldest !== undefined) cached.delete(oldest);
  }
  cached.set(orgId, { text, at });
}

async function readStored(
  orgId: string,
  storeForOrg: SystemPromptsStoreForOrg,
): Promise<string | undefined> {
  const startedAt = Date.now();
  const store = await storeForOrg(orgId);
  // While the store is not connected (at boot, or after losing it), send what
  // this process last read, or nothing: a read now would wait for it.
  if (store.isConnected?.() === false) return cached.get(orgId)?.text;
  const prompts = await readSystemPrompts(store);
  const prompt = prompts.customSystemPromptAgent.trim();
  const text = prompts.useInMcp && prompt !== '' ? prompt : undefined;
  remember(orgId, text, startedAt);
  return text;
}

export const McpWorkspaceInstructions = {
  /**
   * The text to send, or undefined when the switch is off or the prompt is
   * blank. A read that fails, or outlasts the deadline, sends what this process
   * last read, or nothing: the server still answers with its own instructions.
   */
  async read(
    orgId: string,
    storeForOrg: SystemPromptsStoreForOrg,
  ): Promise<string | undefined> {
    const hit = cached.get(orgId);
    if (hit && Date.now() - hit.at < MCP_WORKSPACE_INSTRUCTIONS_TTL_MS) {
      return hit.text;
    }
    try {
      return await withTimeout(
        readStored(orgId, storeForOrg),
        MCP_WORKSPACE_INSTRUCTIONS_DEADLINE_MS,
      );
    } catch (error) {
      logger.warn('Could not read the workspace instructions for MCP', {
        orgId,
        error: error instanceof Error ? error.message : String(error),
      });
      return cached.get(orgId)?.text;
    }
  },

  /** Drops the cached instructions, so a test reads the prompts it just stored. */
  resetCache(): void {
    cached.clear();
  },
};

/** Whether a JSON-RPC message or batch is answered with the server's instructions. */
export function sendsInstructions(body: unknown): boolean {
  if (Array.isArray(body)) return body.some(sendsInstructions);
  const method = (body as { method?: unknown } | undefined)?.method;
  return method === 'initialize' || method === 'prompts/get';
}
