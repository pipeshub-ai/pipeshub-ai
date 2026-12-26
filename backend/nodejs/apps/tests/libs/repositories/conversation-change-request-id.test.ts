import { expect } from 'chai';
import { runWithRequestContext } from '../../../src/libs/context/request-context';
import { changeEvents } from '../../../src/libs/repositories/conversation/changes';

describe('conversation change rows and the request id', () => {
  const change = { orgId: 'org-1', sessionId: 'ses-1', kind: 'messages.added' as const, messageIds: ['m-1'] };

  it('a change row carries the id of the request that wrote it, on either store', () => {
    const [row] = runWithRequestContext({ rootId: 'web-abc' }, () => changeEvents([change]));
    expect(row!.headers).to.deep.equal({ eventType: 'conversation.changed', 'x-request-id': 'web-abc' });
    expect(changeEvents([change])[0]!.headers, 'outside a request').to.deep.equal({ eventType: 'conversation.changed' });
  });
});
