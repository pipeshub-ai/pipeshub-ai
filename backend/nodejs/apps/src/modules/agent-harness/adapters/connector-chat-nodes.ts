import { z } from 'zod/v3';
import { AIServiceCommand } from '../../../libs/commands/ai_service/ai.service.command';
import { HttpMethod } from '../../../libs/enums/http-methods.enum';
import { TokenScopes } from '../../../libs/enums/token-scopes.enum';
import { AuthTokenService } from '../../../libs/services/authtoken.service';
import type { ChatNode, ChatNodes } from '../ports/chat-nodes';

const PATH = '/api/v1/entity/internal/memory/chat-nodes';
const TIMEOUT_MS = 30_000;
const TOKEN_TTL = '5m';

/** The route takes whole milliseconds or null: one odd date must not refuse a whole batch. */
const wholeMs = (at: number | null): number | null =>
  at !== null && Number.isFinite(at) ? Math.trunc(at) : null;

const idsSchema = z.object({ ids: z.array(z.string()) }).passthrough();

export interface ConnectorChatNodesConfig {
  connectorBackend: string;
  jwtSecret: string;
  scopedJwtSecret: string;
}

/** The connectors service answered something other than 200; the reconciliation of that org stops and runs again. */
export class ChatNodesUnavailableError extends Error {
  constructor(public readonly statusCode: number) {
    super(`Chat nodes answered ${String(statusCode)}`);
    this.name = 'ChatNodesUnavailableError';
  }
}

/**
 * `ChatNodes` through the connectors service, which holds the graph: a service token scoped `memory:graph` whose org
 * is the one reconciled; the body names record ids and dates only.
 */
export class ConnectorChatNodes implements ChatNodes {
  constructor(private readonly config: () => ConnectorChatNodesConfig) {}

  async idsAfter(
    orgId: string,
    after: string | null,
    limit: number,
  ): Promise<string[]> {
    const query = new URLSearchParams({ limit: String(limit) });
    if (after !== null) query.set('after', after);
    const data = await this.call(orgId, HttpMethod.GET, `?${query.toString()}`);
    const parsed = idsSchema.safeParse(data);
    if (!parsed.success) throw new ChatNodesUnavailableError(200);
    return parsed.data.ids;
  }

  async sync(
    orgId: string,
    put: readonly ChatNode[],
    remove: readonly string[],
  ): Promise<void> {
    if (put.length === 0 && remove.length === 0) return;
    await this.call(orgId, HttpMethod.POST, '', {
      put: put.map((n) => ({
        recordId: n.recordId,
        createdAt: wholeMs(n.createdAt),
        lastActivityAt: wholeMs(n.lastActivityAt),
      })),
      remove: [...remove],
    });
  }

  private async call(
    orgId: string,
    method: HttpMethod,
    suffix: string,
    body?: unknown,
  ): Promise<unknown> {
    const config = this.config();
    const token = new AuthTokenService(
      config.jwtSecret,
      config.scopedJwtSecret,
    ).generateScopedToken(
      { orgId, scopes: [TokenScopes.MEMORY_GRAPH] },
      TOKEN_TTL,
    );
    const response = await new AIServiceCommand<unknown>({
      uri: `${config.connectorBackend}${PATH}${suffix}`,
      method,
      headers: {
        Authorization: `Bearer ${token}`,
        'Content-Type': 'application/json',
      },
      ...(body !== undefined ? { body } : {}),
      timeoutMs: TIMEOUT_MS,
    }).execute();
    if (response.statusCode !== 200) {
      throw new ChatNodesUnavailableError(response.statusCode);
    }
    return response.data;
  }
}
