import { expect } from 'chai';
import { InMemoryCodingEnginePreferences } from '../../../src/modules/agent-harness/adapters/in-memory-coding-engine-preferences';
import { PersonalAgentConsent } from '../../../src/modules/agent-harness/application/memory-agent-consent';
import { agentRunDefinitionSchema } from '../../../src/modules/agent-harness/domain/agent-definition';
import { agentDefinition } from './support/agent-definition';

describe('PersonalAgentConsent: whose memory reaches an agent', () => {
  const ORG = 'o';
  let store: InMemoryCodingEnginePreferences;
  let consent: PersonalAgentConsent;
  beforeEach(() => {
    store = new InMemoryCodingEnginePreferences();
    consent = new PersonalAgentConsent(store);
  });

  it('an agent the person owns and whose running version they published reads their memory with no yes', async () => {
    const asked: string[] = [];
    const counting = new PersonalAgentConsent({
      agentMemoryOptIn: async (_o, user) => {
        asked.push(user);
        return null;
      },
    });
    const mine = { agentKey: 'a', owner: 'alice', publishedBy: 'alice', definitionVersion: 7 };
    expect(await counting.mayReadPerson(ORG, 'alice', mine)).to.equal(true);
    expect(asked, 'no opt-in read').to.deep.equal([]);
    expect(await consent.mayReadPerson(ORG, 'alice', { ...mine, owner: 'bob', publishedBy: 'bob' })).to.equal(false);
  });

  it('an heir, or an owner whose agent someone else published, gets nothing without a yes at that version', async () => {
    // A hand-over makes alice the owner and publishes nothing: the running version is still bob's.
    const inherited = { agentKey: 'a', owner: 'alice', publishedBy: 'bob', definitionVersion: 7 };
    expect(await consent.mayReadPerson(ORG, 'alice', inherited)).to.equal(false);
    await store.writeAgentMemoryOptIn(ORG, 'alice', 'a', { definitionVersion: 6, grantedAt: 1_766_484_000_123 });
    expect(await consent.mayReadPerson(ORG, 'alice', inherited), 'a yes to an older version').to.equal(false);
    await store.writeAgentMemoryOptIn(ORG, 'alice', 'a', { definitionVersion: 7, grantedAt: 1_766_484_000_123 });
    expect(await consent.mayReadPerson(ORG, 'alice', inherited)).to.equal(true);
  });

  it('a version with no publisher counts as someone else\'s until its owner publishes one; a publisher who is not the owner is not enough', async () => {
    // A migrated version 1 names no publisher; so does a run pinned before the authority sent one.
    expect(await consent.mayReadPerson(ORG, 'alice', { agentKey: 'a', owner: 'alice', definitionVersion: 1 })).to.equal(false);
    expect(
      await consent.mayReadPerson(ORG, 'alice', { agentKey: 'a', owner: 'alice', publishedBy: 'alice', definitionVersion: 2 }),
      'after the owner publishes',
    ).to.equal(true);
    expect(await consent.mayReadPerson(ORG, 'alice', { agentKey: 'a', owner: 'bob', publishedBy: 'alice', definitionVersion: 7 })).to.equal(false);
    expect(await consent.mayReadPerson(ORG, 'alice', { agentKey: 'a', definitionVersion: 7 }), 'owner unknown').to.equal(false);
  });

  it('a yes holds for the version it was given to; any edit asks again; taking it back ends it', async () => {
    await store.writeAgentMemoryOptIn(ORG, 'alice', 'a', { definitionVersion: 7, grantedAt: 1_766_484_000_123 });
    const agent = { agentKey: 'a', owner: 'bob' };
    expect(await consent.mayReadPerson(ORG, 'alice', { ...agent, definitionVersion: 7 })).to.equal(true);
    expect(await consent.mayReadPerson(ORG, 'alice', { ...agent, definitionVersion: 8 }), 'edited since').to.equal(false);
    expect(await consent.mayReadPerson(ORG, 'carol', { ...agent, definitionVersion: 7 }), "another person's yes").to.equal(false);
    expect(await consent.mayReadPerson(ORG, 'alice', { agentKey: 'other', owner: 'bob', definitionVersion: 7 })).to.equal(false);
    await store.writeAgentMemoryOptIn(ORG, 'alice', 'a', null);
    expect(await consent.mayReadPerson(ORG, 'alice', { ...agent, definitionVersion: 7 })).to.equal(false);
  });

  it('a store that cannot be read throws, so the gate answers "incomplete"', async () => {
    const broken = new PersonalAgentConsent({ agentMemoryOptIn: () => Promise.reject(new Error('down')) });
    let thrown = false;
    await broken.mayReadPerson(ORG, 'alice', { agentKey: 'a', owner: 'bob', definitionVersion: 1 }).catch(() => {
      thrown = true;
    });
    expect(thrown).to.equal(true);
  });

  it("the definition carries the running version's publisher, and one from an older authority without it still parses", () => {
    expect(agentRunDefinitionSchema.parse({ ...agentDefinition(), publishedBy: 'alice' }).publishedBy).to.equal('alice');
    const older = agentRunDefinitionSchema.parse(agentDefinition());
    expect(older.publishedBy).to.equal(undefined);
  });
});
