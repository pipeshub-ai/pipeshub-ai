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
import { scheduledTurnOf } from '../../agent-harness/transport/scheduled-turn-mark';

/**
 * Before a first send under an agent writes anything: the agent must exist and the caller may run it.
 * The agent authority (the query service) answers both as "not found", so a missing agent and one the
 * caller cannot see are the same 404 and nothing tells them apart. A check that cannot be answered is a
 * 503 and writes nothing. A schedule's turn the runner already checked (`agentChecked` on its mark) is not asked
 * again: the runner's answer is the one its firer settles under its lease, and a second one could contradict it.
 * A scheduled turn without that mark is checked here like any other, with its owner's credential.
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
  if (scheduledTurnOf(req)?.agentChecked === true) return;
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
