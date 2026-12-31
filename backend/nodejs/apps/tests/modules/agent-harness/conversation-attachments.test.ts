import { expect } from 'chai';
import { eraseConversationAttachments } from '../../../src/modules/agent-harness/application/conversation-attachments';
import { FakeChatAttachments } from './support/chat-attachments';

describe('eraseConversationAttachments', () => {
  it('an upload another message still names goes only when its record says whose it is', async () => {
    const uploads = new FakeChatAttachments();
    for (const [recordId, unrecorded] of [['recorded', false], ['older', true], ['older-unnamed', true], ['kept', false]] as const) {
      uploads.upload(recordId, { orgId: 'org', ownerId: 'ann', content: 'x', unrecorded });
    }
    const marked: string[] = [];
    const counts = await eraseConversationAttachments(
      uploads,
      'org',
      ['recorded', 'older', 'older-unnamed', 'kept'].map((recordId) => ({ recordId, ownerId: 'ann' })),
      async (ids) => { marked.push(...ids); return ids.length; },
      async (ids, ownerId) => (ownerId === 'ann' ? ids.filter((id) => id === 'kept') : []),
      async (ids) => ids.filter((id) => id !== 'older-unnamed'),
    );
    expect(uploads.calls.flatMap((call) => call.attachments)).to.deep.equal([
      { recordId: 'recorded', ownerId: 'ann', onlyIfRecorded: true },
      { recordId: 'older', ownerId: 'ann', onlyIfRecorded: true },
      { recordId: 'older-unnamed', ownerId: 'ann' },
    ]);
    expect([...uploads.uploads.keys()]).to.deep.equal(['older', 'kept']);
    expect(marked).to.deep.equal(['recorded', 'older-unnamed']);
    expect(counts).to.deep.include({ attachments: 2, attachmentsRefused: 1, attachmentsUnrecorded: 1 });
  });
});
