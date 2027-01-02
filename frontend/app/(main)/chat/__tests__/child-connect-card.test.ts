import { describe, expect, it } from 'vitest';
import { connectRequested, connectResolved } from '../connect-cards';

const wait = {
  interactionId: 'ix.connect.t2.0',
  item: 'Jira',
  itemKind: 'toolset',
  connectPath: '/workspace/actions',
  instanceId: 'inst-1',
};

describe("a sub-agent's connect card", () => {
  it('keeps the run that asked, so Connect and Skip are decided there and it is named as the helper', () => {
    expect(connectRequested({ ...wait, childRunId: 'child-1', childRole: 'researcher' })).toMatchObject({
      kind: 'connect',
      childRunId: 'child-1',
      childRole: 'researcher',
    });
    expect(connectRequested(wait)).not.toHaveProperty('childRunId');
  });

  it('closes the card of that run only', () => {
    expect(connectResolved({ interactionId: wait.interactionId, status: 'connected', childRunId: 'child-1' })).toEqual({
      interactionId: wait.interactionId,
      decision: 'approved',
      childRunId: 'child-1',
    });
    expect(connectResolved({ interactionId: wait.interactionId, status: 'declined' })).not.toHaveProperty('childRunId');
  });
});
