import { AgentRunDefinition } from '../domain/agent-definition';

export interface AgentUseRequest {
  orgId: string;
  actorId: string;
  agentKey: string;
  /** The actor's own bearer credential, forwarded to the agent authority. */
  authorization: string;
  /**
   * The published version a schedule pinned (OWD-14); absent: the latest. A
   * version that does not exist is a denial, as no access is.
   */
  agentVersion?: number;
  /**
   * ADR-OWD-07 D-LAZY-2: a live worker lists each MCP server at the run's first use (`mcp_first_use`), so the
   * authority lists none and may grant the default chat's servers whole. Absent: the definition as an older worker
   * needs it.
   */
  mcpFirstUse?: boolean;
  /**
   * The turn switched Actions off (`agentCapabilities.actions`): the authority builds the default chat's definition
   * without its toolsets, API toolsets and MCP servers, so none of their configuration is read. The grant drops
   * them either way (`grantedTools`).
   */
  actionsOff?: boolean;
  /**
   * With `mcpFirstUse`: the MCP tools the run's client picked, by full name. The servers granted whole that one is
   * named after also name the tools they are known to offer, for the pick to be matched against. Absent: they name none.
   */
  mcpNames?: readonly string[];
  /** A fired run's: the connections its schedule writes through, by app. The definition names those where it can. */
  scheduleConnections?: Record<string, string>;
}

/**
 * Whether the actor may run the agent, and what it then grants. Execute
 * scope is enough: running an agent must not need `agent:read`. Resolves
 * null when access is denied; rejects when the decision cannot be made, so
 * admission fails closed.
 */
export interface AgentAccessPolicy {
  authorizeRun(request: AgentUseRequest): Promise<AgentRunDefinition | null>;
}
