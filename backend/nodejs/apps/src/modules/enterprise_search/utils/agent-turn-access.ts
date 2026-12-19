import type { Request } from 'express';
import type { AgentAccessPolicy } from '../../agent-harness/ports/agent-access';
import { HarnessAgentAccessPolicy } from '../adapters/harness-agent-access';
import {
  NotFoundError,
  ServiceUnavailableError,
  UnauthorizedError,
} from '../../../libs/errors/http.errors';
import type { AppConfig } from '../../tokens_manager/config/config';
import type { ChatTarget } from './ai-chat-payload';

/**
 * Before a first send under an agent writes anything: the agent must exist and the caller may run it.
 * The agent authority (the query service) answers both as "not found", so a missing agent and one the
 * caller cannot see are the same 404 and nothing tells them apart. A check that cannot be answered is a
 * 503 and writes nothing. A schedule's turn is checked here too, with its owner's credential: the schedule runner
 * checks only a pinned version, so a firing on the latest one has no other check before it stores a conversation.
 * Only the verdict is used, so the authority is asked not to list the agent's MCP servers (`mcpFirstUse`).
 */
export async function requireUsableAgent(
  req: Request,
  target: ChatTarget,
  actor: { userId: string; orgId: string },
  appConfig: AppConfig,
  policy: AgentAccessPolicy = new HarnessAgentAccessPolicy(
    () => appConfig.aiBackend,
  ),
): Promise<void> {
  if (target.kind !== 'agent') return;
  const authorization = req.headers.authorization;
  if (authorization === undefined || authorization === '')
    throw new UnauthorizedError('Authentication required');
  let definition;
  try {
    definition = await policy.authorizeRun({
      orgId: actor.orgId,
      actorId: actor.userId,
      agentKey: target.agentKey,
      authorization,
      mcpFirstUse: true,
    });
  } catch {
    throw new ServiceUnavailableError(
      'Agent access could not be checked. Try again.',
    );
  }
  if (definition === null) throw new NotFoundError('Agent not found');
}
