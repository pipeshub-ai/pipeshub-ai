import type { PersonalAgentMemoryOptIns } from '../ports/memory-store';
import type { AgentMemoryConsent, RunAgent } from './memory-serve-gate';

/**
 * The consent rule of design 3.2: a person's memory reaches an agent they own, or one they said yes to as it is now.
 * The authority reports an agent's version but not who edited it, so any edit since the yes asks the person again,
 * their own edits included. That asks more often than the rule needs, never less.
 */
export class PersonalAgentConsent implements AgentMemoryConsent {
  constructor(
    private readonly optIns: Pick<
      PersonalAgentMemoryOptIns,
      'agentMemoryOptIn'
    >,
  ) {}

  async mayReadPerson(
    orgId: string,
    actorId: string,
    agent: RunAgent & { agentKey: string },
  ): Promise<boolean> {
    if (agent.owner === actorId) return true;
    const optIn = await this.optIns.agentMemoryOptIn(
      orgId,
      actorId,
      agent.agentKey,
    );
    return (
      optIn !== null && optIn.definitionVersion === agent.definitionVersion
    );
  }
}
