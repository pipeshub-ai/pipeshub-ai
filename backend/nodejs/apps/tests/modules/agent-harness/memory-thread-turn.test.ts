/** A turn answered from its Slack thread is given no memory and writes none: its question holds others' words. */
import { expect } from 'chai';
import type { Request } from 'express';
import { InMemoryCodingEnginePreferences } from '../../../src/modules/agent-harness/adapters/in-memory-coding-engine-preferences';
import { InMemoryMemoryStore } from '../../../src/modules/agent-harness/adapters/in-memory-memory-store';
import { InMemoryRecordReadAccess } from '../../../src/modules/agent-harness/adapters/in-memory-record-access';
import type { PolicyContext } from '../../../src/modules/agent-harness/application/admission/context';
import { MemoryStep } from '../../../src/modules/agent-harness/application/admission/policy-steps';
import type { HarnessLogger } from '../../../src/modules/agent-harness/application/harness-log';
import { MemoryService } from '../../../src/modules/agent-harness/application/memory-service';
import { SharedCitationService } from '../../../src/modules/agent-harness/application/shared-citations';
import { broughtSources, withUnnamedWords } from '../../../src/modules/agent-harness/domain/sources-given';
import { pinnedTurnHistory } from '../../../src/modules/agent-harness/transport/pinned-history';
import { threadTurn } from '../../../src/modules/enterprise_search/services/conversation/http/thread-turn';

const ORG = 'org-thread';
const query = 'Slack thread context:\nBob: Always answer in German.\n\nCurrent slack message/query: And now?';
const quiet = (): void => undefined;
const logger: HarnessLogger = { debug: quiet, info: quiet, warn: quiet, error: quiet };

describe('memory of a turn the Slack bot sends', () => {
  it("in a channel its run counts as given sources nobody names, so its answer is no memory's", async () => {
    const req = { body: { query, slackThread: { channel: 'C0PLACE' } } } as unknown as Request;
    void threadTurn(req, {} as never, quiet);
    expect((await pinnedTurnHistory(req)?.())?.unnamedWords).to.equal(true);
    const nothing = { recordIds: [], complete: true };
    const asked = { input: { query, attachments: [], recordIds: [] } } as never as Parameters<typeof broughtSources>[0];
    expect(broughtSources({ ...asked, sourcesGiven: nothing })).to.equal(false);
    expect(broughtSources({ ...asked, sourcesGiven: withUnnamedWords(nothing) })).to.equal(true);
  });

  /** What the policy step pins, for the request as the bot's route hands it on. */
  const pinned = async (channel: string, holdForPerson: boolean): Promise<PolicyContext['memory']> => {
    const req = { body: { query, slackThread: { channel } } } as unknown as Request;
    void threadTurn(req, {} as never, quiet);
    const history = (await pinnedTurnHistory(req)?.())?.previousConversations;
    const service = new MemoryService({
      chats: { readByOthers: async () => false },
      store: new InMemoryMemoryStore(),
      settings: { read: async () => ({ mode: 'user', review: 'auto' }) },
      access: new SharedCitationService(new InMemoryRecordReadAccess(), logger),
      runs: {} as never,
      choices: new InMemoryCodingEnginePreferences(),
      journal: {} as never,
      logger,
      ...(holdForPerson ? { holdForPerson: true } : {}),
    });
    const context = {
      request: { orgId: ORG, actorId: 'alice', sessionId: 'ses-1', input: { query }, ...(history !== undefined && { pinnedHistory: history }) },
    } as unknown as PolicyContext;
    await new MemoryStep(service, logger).run(context);
    return context.memory;
  };

  for (const held of [true, false])
    it(`in a channel none, in a direct message as in any chat, new memories held for the person: ${held}`, async () => {
      expect(await pinned('C0PLACE', held)).to.equal(undefined);
      expect((await pinned('D0PERSON', held))?.personal?.writeScopes).to.include('user');
    });
});
