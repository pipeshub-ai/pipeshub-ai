/**
 * Chat retention: off until an admin turns it on; then, organisation by organisation, chats unused for
 * chatRetentionDays are deleted in batches (the conversation purge erases them later).
 */
import { expect } from 'chai';
import sinon from 'sinon';
import { resolveDataRetention, DAY_MS } from '../../../../src/libs/janitor/data-retention';
import { AttemptLedger } from '../../../../src/libs/services/janitor';
import type { JanitorContext } from '../../../../src/libs/services/janitor/types';
import { setIdentityPort, type IdentityPort } from '../../../../src/libs/repositories/identity';
import { setConversationRepository } from '../../../../src/libs/repositories/conversation';
import type { ConversationRepository } from '../../../../src/libs/repositories/conversation/types';
import { createChatRetentionTask } from '../../../../src/modules/enterprise_search/lifecycle/chat-retention-task';
import { silentLogger } from '../../../libs/services/janitor/fake-kv';

const NOW = new Date('2026-06-15T12:00:00Z');
const [O1, O2] = ['a'.repeat(24), 'b'.repeat(24)];

const ctx = (dryRun = false, retention: Record<string, unknown> = {}): JanitorContext => ({
  settings: resolveDataRetention(retention, {}),
  task: { enabled: true, dryRun },
  cursor: {},
  attempts: new AttemptLedger({}, NOW.getTime()),
  now: NOW,
  logger: silentLogger(),
});

describe('chatRetention janitor task', () => {
  let softDeleteInactiveBefore: sinon.SinonStub;
  beforeEach(() => {
    setIdentityPort({
      nextOrgId: async (after: string | null) => [O1, O2].find((o) => after === null || o > after) ?? null,
    } as unknown as IdentityPort);
    softDeleteInactiveBefore = sinon.stub().resolves(0);
    setConversationRepository({ softDeleteInactiveBefore } as unknown as ConversationRepository);
  });
  afterEach(() => {
    sinon.restore();
    setIdentityPort();
    setConversationRepository();
  });

  it('is off until an admin turns it on, and reads chatRetentionDays', () => {
    const task = createChatRetentionTask();
    expect(task).to.include({ name: 'chatRetention', defaultEnabled: false, leased: true });
    expect(task.settingKeys).to.deep.equal(['chatRetentionDays']);
  });

  it('deletes an organisation\'s chats unused since the cutoff (one organisation a batch), default 365 days', async () => {
    await createChatRetentionTask().runBatch(ctx());
    expect(softDeleteInactiveBefore.args.map((a) => a[0])).to.deep.equal([O1]);
    expect(softDeleteInactiveBefore.firstCall.args[1]).to.equal(NOW.getTime() - 365 * DAY_MS);
  });

  it('uses the saved number of days', async () => {
    await createChatRetentionTask().runBatch(ctx(false, { chatRetentionDays: 30 }));
    expect(softDeleteInactiveBefore.firstCall.args[1]).to.equal(NOW.getTime() - 30 * DAY_MS);
  });

  it('a dry run only counts, and reports the chats that would go', async () => {
    softDeleteInactiveBefore.resolves(3);
    const result = await createChatRetentionTask().runBatch(ctx(true));
    expect(softDeleteInactiveBefore.firstCall.args[3]).to.equal(true);
    expect(result.deleted).to.equal(3);
  });

  it('deletes nothing once the runner has given up on the batch', async () => {
    const aborted = new AbortController();
    aborted.abort();
    await createChatRetentionTask().runBatch({ ...ctx(), signal: aborted.signal }).catch(() => undefined);
    expect(softDeleteInactiveBefore.called).to.equal(false);
  });
});
