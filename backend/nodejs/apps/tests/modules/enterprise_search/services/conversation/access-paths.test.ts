import 'reflect-metadata';
import { expect } from 'chai';
import { Types } from 'mongoose';
import { accessPaths } from '../../../../../src/modules/enterprise_search/services/conversation/http/default-conversation-guards';
import type { ScopedSession } from '../../../../../src/modules/enterprise_search/services/conversation/scoped-session';

describe('accessPaths: archiving an agent chat takes it from the people it was shared with', () => {
  const org = new Types.ObjectId();
  const owner = new Types.ObjectId();
  const reader = new Types.ObjectId();
  const session = (over: Partial<ScopedSession>): ScopedSession =>
    ({
      _id: new Types.ObjectId(),
      orgId: org,
      userId: owner,
      isShared: true,
      sharedWith: [{ userId: reader, accessLevel: 'read' }],
      isArchived: true,
      ...over,
    }) as unknown as ScopedSession;
  const caller = { userId: String(reader), orgId: String(org), teamIds: [] };

  it('an archived agent chat with no agent key named gives a sharee no path', () => {
    expect(
      accessPaths(session({ sessionType: 'agent' }), null, caller),
    ).to.deep.equal([]);
  });

  it('an archived agent chat with its agent gives none either', () => {
    expect(
      accessPaths(
        session({ sessionType: 'agent', agentKey: 'k' }),
        null,
        caller,
      ),
    ).to.deep.equal([]);
  });

  it('an archived assistant chat stays open to the people it is shared with', () => {
    expect(
      accessPaths(session({ sessionType: 'chat' }), null, caller).map(
        (p) => p.type,
      ),
    ).to.deep.equal(['direct']);
  });
});
