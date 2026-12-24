import { expect } from 'chai';
import { forEnumeratedOrg } from '../../../src/libs/context/orgContext';
import { setConversationRepository } from '../../../src/libs/repositories/conversation';
import type { ConversationRepository } from '../../../src/libs/repositories/conversation/types';
import { conversationOwners } from '../../../src/libs/repositories/agent-harness/principal-erasure/conversation-owners';

/** A moved conversation's owner as the user erasure job reads it: gone is null, a failed read is an error. */
describe("conversationOwners: a conversation's current owner", () => {
  const sessions: Record<string, unknown> = {
    'live': { orgId: 'org-1', userId: 'u-now' },
    'deleted': { orgId: 'org-1', userId: 'u-now', isDeleted: true },
    'other-org': { orgId: 'org-2', userId: 'u-other' },
  };
  let fail = false;

  beforeEach(() => {
    fail = false;
    setConversationRepository({
      findById: async (id: string) => {
        if (fail) throw new Error('store down');
        return sessions[id] ?? null;
      },
    } as unknown as ConversationRepository);
  });
  afterEach(() => setConversationRepository());

  const ownerOf = (sessionId: string) =>
    forEnumeratedOrg('org-1', 'test', () => conversationOwners.ownerOf('org-1', sessionId));

  it('is the stored owner of a live conversation', async () => {
    expect(await ownerOf('live')).to.equal('u-now');
  });

  it('is null for a conversation deleted, missing or in another org', async () => {
    expect(await ownerOf('deleted')).to.equal(null);
    expect(await ownerOf('missing')).to.equal(null);
    expect(await ownerOf('other-org')).to.equal(null);
  });

  it('throws when the store cannot be read', async () => {
    fail = true;
    const failure = await ownerOf('live').catch((error: Error) => error);
    expect((failure as Error).message).to.equal('store down');
  });
});
