import { expect } from 'chai';
import { InMemoryCodingEnginePreferences } from '../../../src/modules/agent-harness/adapters/in-memory-coding-engine-preferences';
import { PersonalAgentConsent } from '../../../src/modules/agent-harness/application/memory-agent-consent';

describe('PersonalAgentConsent: whose memory reaches an agent', () => {
  const ORG = 'o';
  let store: InMemoryCodingEnginePreferences;
  let consent: PersonalAgentConsent;
  beforeEach(() => {
    store = new InMemoryCodingEnginePreferences();
    consent = new PersonalAgentConsent(store);
  });

  it("an agent the person owns reads their memory with no yes; someone else's does not", async () => {
    expect(await consent.mayReadPerson(ORG, 'alice', { agentKey: 'a', owner: 'alice', definitionVersion: 7 })).to.equal(true);
    expect(await consent.mayReadPerson(ORG, 'alice', { agentKey: 'a', owner: 'bob', definitionVersion: 7 })).to.equal(false);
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
});
