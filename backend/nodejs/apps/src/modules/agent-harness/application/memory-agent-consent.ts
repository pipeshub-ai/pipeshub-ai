import type { PersonalAgentMemoryOptIns } from '../ports/memory-store';
import type { AgentMemoryConsent, RunAgent } from './memory-serve-gate';

/**
 * The consent rule of design 3.2 (ADR-MEM-06 E7): a person's memory reaches an agent they own and whose running
 * version they published, or one they said yes to as it is now. Owning is not enough: a hand-over makes the heir the
 * owner of instructions someone else wrote and publishes nothing. A version with no publisher (a migrated one) counts
 * as someone else's, so its owner gets their memory there only once they publish a changed version of their own: a
 * save that changes nothing publishes no version. Any new version since a yes asks the person again, their own
 * included.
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
    if (agent.owner === actorId && agent.ownerPublished === true) return true;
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
