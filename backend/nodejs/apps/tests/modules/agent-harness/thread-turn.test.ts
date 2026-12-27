/** A Slack turn outside a direct message is given what its thread says: no turn the chat keeps, and no memory. */
import { expect } from 'chai';
import { InMemoryMemoryStore } from '../../../src/modules/agent-harness/adapters/in-memory-memory-store';
import { InMemoryRecordReadAccess } from '../../../src/modules/agent-harness/adapters/in-memory-record-access';
import { MemoryService } from '../../../src/modules/agent-harness/application/memory-service';
import { SharedCitationService } from '../../../src/modules/agent-harness/application/shared-citations';
import { pinsHistory } from '../../../src/modules/agent-harness/domain/admission';
import { PERSONAL_MEMORY } from '../../../src/modules/agent-harness/domain/memory';
import { waitsAsNextRun } from '../../../src/modules/agent-harness/domain/next-runs';
import { THREAD_LINES_OPEN } from '../../../src/integrations/slack-bot/src/utils/thread-text';
import { threadTurn } from '../../../src/modules/enterprise_search/services/conversation/http/thread-turn';
import { memoryFixture } from './support/memory-store-contract';
import { type ChatTurnHarness, logged, ORG, startChatTurnHarness, USER } from './support/chat-turn-harness';

const SLACK = '/agents/agent-1/conversations/internal/stream';
const thread = (channel: string) => ({ slackThread: { channel, threadTs: '1792183630.868055' } });

describe('a Slack turn of the agent harness', () => {
  let http: ChatTurnHarness;
  let memories: MemoryService;
  let personal: string;

  beforeEach(async () => {
    const store = new InMemoryMemoryStore();
    http = await startChatTurnHarness({
      conversation: { _id: 'c', messages: [] },
      scenario: 'agent_quick_tool_call',
      publicSurface: 'web',
      slackGuard: threadTurn,
      senderHistory: async () => ({ given: { recordIds: [], complete: true } }),
      memory: (runs) =>
        (memories = new MemoryService({
          store,
          settings: { read: async () => PERSONAL_MEMORY },
          access: new SharedCitationService(new InMemoryRecordReadAccess()),
          runs,
          chats: { readByOthers: async () => false },
          choices: { memoryOff: async () => false, writeMemoryOff: async () => undefined },
          actors: { authorize: async () => ({ authorization: 'Bearer caller' }) },
        } as unknown as ConstructorParameters<typeof MemoryService>[0])),
    });
    const entry = memoryFixture({ orgId: ORG, ownerId: USER, scope: 'user' });
    personal = entry.memoryId;
    await store.propose(entry);
  });

  afterEach(async () => http.close());

  const turn = async (path: string, identity: string, extra: Record<string, unknown>) => {
    await (await http.post(path, identity, { query: 'How much paid leave do I get?', chatMode: 'quick', ...extra })).text();
    const [accepted] = logged(http.lines, 'admission.accepted');
    const run = (await http.store.get(ORG, String(accepted!['runId'])))!;
    const subject = await http.store.readClaimSubject(ORG, run.runId);
    return { run, memory: subject?.memory ?? null };
  };

  for (const [where, extra] of [
    ['a channel', thread('C0123456789')],
    ['a group message', thread('G0123456789')],
    ['a place it does not name', {}],
    ['a place whose id is no direct message', thread('DM-1')],
  ] as const) {
    it(`in ${where}: no memory is given or kept, and the run is given its own turn alone`, async () => {
      const { run, memory } = await turn(SLACK, 'service', extra);
      expect(memory).to.equal(null);
      expect(pinsHistory(run)).to.equal(true);
      expect(run.input?.previousConversations ?? []).to.deep.equal([]);
      expect(await memories.recallForRun(ORG, run.runId)).to.deep.equal([]);
      expect(await memories.searchForRun(ORG, run.runId, 'answers')).to.deep.equal([]);
    });
  }

  for (const [where, path, identity, extra] of [
    ['a direct message', SLACK, 'service', thread('D0123456789')],
    ['the web app', '/agents/agent-1/conversations/stream', 'session', {}],
  ] as const) {
    it(`in ${where}: the person's memories are given, as before`, async () => {
      const { run, memory } = await turn(path, identity, extra);
      expect(memory).to.deep.equal({ recalled: [personal], writeScopes: ['user', 'session'] });
      expect(pinsHistory(run)).to.equal(false);
    });
  }

  it('its thread’s words are of sources nobody names', async () => {
    const { run } = await turn(SLACK, 'service', { ...thread('C0123456789'), query: `${THREAD_LINES_OPEN}\nBot: 25 days.\n\nCurrent slack message/query: And sick leave?` });
    expect(run.sourcesGiven).to.deep.equal({ recordIds: [], readCut: true, complete: true });
  });

  for (const [where, extra] of [
    ['with no words of its thread', thread('C0123456789')],
    ['in a direct message', { ...thread('D0123456789'), query: `${THREAD_LINES_OPEN}\nBot: 25 days.` }],
  ] as const)
    it(`${where}: what it was given is known, as before`, async () => {
      const { run } = await turn(SLACK, 'service', extra);
      expect(run.sourcesGiven).to.deep.equal({ recordIds: [], complete: true });
    });

  it('a message the person sends to the chat while such a run works waits for the next run, never joins it', async () => {
    const { run } = await turn(SLACK, 'service', thread('C0123456789'));
    expect(waitsAsNextRun(run, { actorId: USER })).to.equal(true);
  });

  it('a message to a run of theirs that is given the chat joins it, as before', async () => {
    const { run } = await turn(SLACK, 'service', thread('D0123456789'));
    expect(waitsAsNextRun(run, { actorId: USER })).to.equal(false);
  });
});
