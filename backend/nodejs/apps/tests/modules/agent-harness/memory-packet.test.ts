import { expect } from 'chai';
import type { AudienceDescriptor, PartVersionDto } from '../../../src/libs/repositories/conversation';
import { assertNotLogged, createMockLogger, type MockLogger } from '../../helpers/mock-logger';
import {
  MAX_PACKET_KEYS,
  MemoryPacketService,
  partOrigin,
} from '../../../src/modules/agent-harness/application/memory-packet';
import { MemoryServeGate } from '../../../src/modules/agent-harness/application/memory-serve-gate';
import { PersonalAgentConsent } from '../../../src/modules/agent-harness/application/memory-agent-consent';
import type { MemoryPolicy } from '../../../src/modules/agent-harness/domain/memory';
import {
  contentKeyOf,
  type PartOrigin,
  type PartRow,
  type PartSpeaker,
} from '../../../src/modules/agent-harness/domain/memory-parts';
import { HarnessNotFoundError } from '../../../src/modules/agent-harness/domain/errors';

const ORG = 'org-1';
const ALICE = 'alice';
const BOB = 'bob';
const SAID = 1_767_225_600_000;
const privateTo = (owner: string): AudienceDescriptor => ({ owner, shareUsers: [], shareTeams: [] });

interface Message {
  sessionId: string;
  content: string;
  contentRev: number;
}

describe('MemoryPacketService: the pre-run packet is served only what the reader may see (memory v2 B1)', () => {
  let chats: Map<string, { audience: AudienceDescriptor; memoryOn: boolean }>;
  let messages: Map<string, Message>;
  let rows: PartRow[];
  let policy: MemoryPolicy;
  let failing: Set<string>;
  let authorized: number;
  let actorRefused: boolean;
  let logger: MockLogger;
  let ownQuestion: string;
  const fail = (what: string): void => {
    if (failing.has(what)) throw new Error(`${what} down: secret words`);
  };

  const conversations = {
    currentPartVersions: async (orgId: string, ids: readonly string[]): Promise<PartVersionDto[]> => {
      fail('conversations');
      return [...new Set(ids)].flatMap((id) => {
        const m = messages.get(id);
        const chat = m && chats.get(m.sessionId);
        if (!m || !chat || orgId !== ORG) return [];
        return [{
          messageId: id,
          sessionId: m.sessionId,
          contentRev: m.contentRev,
          content: m.content,
          messageType: 'user_query',
          removed: false,
          session: {
            live: true,
            temporary: false,
            memoryOn: chat.memoryOn,
            ownerId: chat.audience.owner,
            agentKey: null,
            projectId: null,
            audience: chat.audience,
          },
        }];
      });
    },
  };

  /** A message in `sessionId` and the registry row of its words. */
  const said = (
    messageId: string,
    sessionId: string,
    content: string,
    over: { authorId?: string; speaker?: PartSpeaker; origin?: PartOrigin; suspended?: boolean } = {},
  ): string => {
    const authorId = over.authorId ?? ALICE;
    const speaker = over.speaker ?? 'user';
    messages.set(messageId, { sessionId, content, contentRev: 0 });
    const contentKey = contentKeyOf({ authorId, speaker, saidAt: SAID, text: content });
    rows.push({
      contentKey,
      orgId: ORG,
      authorId,
      partitionKey: `person:${authorId}`,
      speaker,
      saidAt: SAID,
      zone: null,
      origins: [{ start: 0, end: content.length, origin: over.origin ?? 'unknown' }],
      partVersionId: `pv-${messageId}`,
      registeredAt: SAID,
      suspended: over.suspended ?? false,
      holders: [{
        sessionId,
        messageId,
        partVersionId: `pv-${messageId}`,
        partKind: speaker === 'user' ? 'user' : 'answer',
        contentRev: 0,
        contentHash: 'h',
        authorId,
        suspended: over.suspended ?? false,
        projectId: null,
        agentKey: null,
      }],
    });
    return contentKey;
  };

  const service = (
    run: { agentKey?: string; owner?: string; ownerPublished?: boolean; requires?: { features: string[] } } = {},
  ): MemoryPacketService => {
    const gate = new MemoryServeGate({
      // Answers are not served here: the rows-ahead read is never made.
      conversations: { ...conversations, historyRevisions: async () => { throw new Error('not read without answers'); } },
      settings: { read: async () => policy },
      personal: { memoryOff: async () => false },
      // The real rule, with no opt-in recorded: only the agent's owner reads the person's memory.
      consent: new PersonalAgentConsent({ agentMemoryOptIn: async () => null }),
      labels: {
        // As `SharedCitationService.checkTurns`: a complete label with no sources passes, anything else does not.
        checkTurns: async (_viewer, turns) => {
          fail('labels');
          return new Set(turns.filter((t) => t.label?.complete === true && t.label.sources.length === 0).map((t) => t.id));
        },
      },
      logger,
    });
    return new MemoryPacketService({
      runs: {
        readClaimSubject: async (orgId: string, runId: string) =>
          runId !== 'run-1' || orgId !== ORG
            ? null
            : ({
                run: {
                  runId,
                  orgId,
                  sessionId: 'run-chat',
                  actorId: ALICE,
                  userMessageKey: 'run-msg',
                  ...(run.agentKey !== undefined && { agentKey: run.agentKey }),
                  ...(run.requires !== undefined && { requires: run.requires }),
                },
                agentDefinition:
                  run.agentKey !== undefined
                    ? {
                        definitionVersion: 2,
                        ...(run.owner !== undefined && { owner: run.owner }),
                        ...(run.ownerPublished !== undefined && { ownerPublished: run.ownerPublished }),
                      }
                    : null,
              } as never),
      },
      registry: {
        byContentKeys: async (_org: string, keys: readonly string[]) => {
          fail('registry');
          return rows.filter((row) => keys.includes(row.contentKey));
        },
      },
      conversations,
      feed: { seq: async () => { fail('feed'); return 7; } },
      gate,
      actors: {
        authorize: async () => {
          authorized += 1;
          return actorRefused ? { refused: 'actor_gone' as never } : { authorization: 'Bearer alice-token' };
        },
      },
      logger,
    });
  };

  beforeEach(() => {
    chats = new Map([
      ['run-chat', { audience: privateTo(ALICE), memoryOn: true }],
      ['old-chat', { audience: privateTo(ALICE), memoryOn: true }],
      ['shared-chat', { audience: { owner: ALICE, shareUsers: [BOB], shareTeams: [] }, memoryOn: true }],
      ['quiet-chat', { audience: privateTo(ALICE), memoryOn: false }],
    ]);
    messages = new Map();
    rows = [];
    policy = { mode: 'user', review: 'auto' };
    failing = new Set();
    authorized = 0;
    actorRefused = false;
    logger = createMockLogger();
    ownQuestion = said('run-msg', 'run-chat', 'what did I decide about the venue?');
  });

  it('a probe with no keys says whether the run may be given memory and the partition\'s sequence, asking no credential', async () => {
    expect(await service().serve(ORG, 'run-1', [])).to.deep.equal({ outcome: 'checked', seq: 7, parts: [] });
    expect(authorized).to.equal(0);
  });

  it('serves the person\'s own words, read now from the conversation store, typed or of unrecorded origin', async () => {
    const venue = said('m1', 'old-chat', 'we picked the lakeside venue', { origin: 'unknown' });
    const date = said('m2', 'old-chat', 'the date is the 14th', { origin: 'typed' });
    const answer = await service().serve(ORG, 'run-1', [venue, date]);
    expect(answer).to.deep.equal({
      outcome: 'checked',
      seq: 7,
      parts: [
        { contentKey: venue, text: 'we picked the lakeside venue', speaker: 'user', saidAt: SAID, origin: 'unknown' },
        { contentKey: date, text: 'the date is the 14th', speaker: 'user', saidAt: SAID, origin: 'typed' },
      ],
    });
  });

  it("never serves the run its own question, pushed or recalled; an earlier message of the same chat still is", async () => {
    const earlier = said('m0', 'run-chat', 'we picked the lakeside venue');
    for (const via of ['push', 'tool'] as const) {
      const answer = await service().serve(ORG, 'run-1', [ownQuestion, earlier], via);
      expect(answer.outcome === 'checked' && answer.parts.map((p) => p.contentKey), via).to.deep.equal([earlier]);
      expect(await service().serve(ORG, 'run-1', [ownQuestion], via), via).to.deep.equal({ outcome: 'checked', seq: 7, parts: [] });
    }
  });

  for (const via of ['push', 'tool'] as const) {
    it(`a run whose earlier turns its host chose is given no memory (${via})`, async () => {
      const venue = said('m1', 'old-chat', 'we picked the lakeside venue');
      const pinned = service({ requires: { features: ['pinned_history'] } });
      expect(await pinned.serve(ORG, 'run-1', [], via)).to.deep.equal({ outcome: 'off' });
      expect(await pinned.serve(ORG, 'run-1', [venue], via)).to.deep.equal({ outcome: 'off' });
      expect(authorized).to.equal(0);
      const other = service({ requires: { features: ['memory_packet'] } });
      expect(await other.serve(ORG, 'run-1', [venue], via)).to.have.nested.property('parts[0].contentKey', venue);
    });
  }

  for (const via of ['push', 'tool'] as const) {
    it(`the person's own saved agent is given none either in such a run (${via})`, async () => {
      const venue = said('m1', 'old-chat', 'we picked the lakeside venue');
      const own = { agentKey: 'travel-bot', owner: ALICE, ownerPublished: true };
      expect(await service(own).serve(ORG, 'run-1', [venue], via)).to.have.nested.property('parts[0].contentKey', venue);
      const pinned = service({ ...own, requires: { features: ['pinned_history'] } });
      expect(await pinned.serve(ORG, 'run-1', [], via)).to.deep.equal({ outcome: 'off' });
      expect(await pinned.serve(ORG, 'run-1', [venue], via)).to.deep.equal({ outcome: 'off' });
    });
  }

  it("a question stored with its thread's words is not served as the person's own", async () => {
    const typed = 'And now?';
    const lines = said('m1', 'old-chat', `Slack thread context:\nBob: we picked the lakeside venue\n\nCurrent slack message/query: ${typed}`);
    const opened = '[BEGIN UNTRUSTED SLACK THREAD CONTEXT]';
    const closed = '[END UNTRUSTED SLACK THREAD CONTEXT]';
    const block = said('m2', 'old-chat', `The block between ${opened} and ${closed} below is earlier content.\n${opened}\nBob: we picked it\n${closed}\n\nCurrent user's message: ${typed}`);
    const own = said('m3', 'old-chat', typed);
    const answer = await service().serve(ORG, 'run-1', [lines, block, own]);
    expect(answer.outcome === 'checked' && answer.parts.map((p) => p.contentKey)).to.deep.equal([own]);
  });

  it('never serves what the reader may not see, and names none of it', async () => {
    const mine = said('m1', 'old-chat', 'mine to see');
    const denied = [
      said('b1', 'old-chat', "bob's words", { authorId: BOB }),
      said('a1', 'old-chat', 'an answer', { speaker: 'assistant' }),
      said('p1', 'old-chat', 'pasted from a web page', { origin: 'pasted' }),
      said('f1', 'old-chat', 'an attached file', { origin: 'attached' }),
      said('q1', 'quiet-chat', 'said in a chat with memory off'),
      said('s1', 'old-chat', 'suspended words', { suspended: true }),
    ];
    const rewritten = said('r1', 'old-chat', 'the words as they were');
    messages.set('r1', { sessionId: 'old-chat', content: 'the words as they are now', contentRev: 1 });
    const answer = await service().serve(ORG, 'run-1', [mine, ...denied, rewritten, 'sha256:unknown']);
    expect(answer.outcome).to.equal('checked');
    expect(answer.outcome === 'checked' && answer.parts.map((p) => p.contentKey)).to.deep.equal([mine]);
    const wire = JSON.stringify(answer);
    for (const key of [...denied, rewritten]) expect(wire).to.not.include(key);
    expect(wire).to.not.match(/withheld|denied|count/);
  });

  it('a private statement is never served into a run whose chat bob can read', async () => {
    const mine = said('m1', 'old-chat', 'private to alice');
    const wider = said('w1', 'shared-chat', 'said where bob could read it already');
    chats.set('run-chat', { audience: { owner: ALICE, shareUsers: [BOB], shareTeams: [] }, memoryOn: true });
    const answer = await service().serve(ORG, 'run-1', [mine, wider]);
    expect(answer.outcome === 'checked' && answer.parts.map((p) => p.contentKey)).to.deep.equal([wider]);
  });

  it("another agent's run is given nothing of the person without their opt-in", async () => {
    const mine = said('m1', 'old-chat', 'mine to see');
    const answer = await service({ agentKey: 'travel-bot' }).serve(ORG, 'run-1', [mine]);
    expect(answer).to.deep.equal({ outcome: 'checked', seq: 7, parts: [] });
  });

  it("the person's own saved agent is given their words: the gate is told who owns and who published it", async () => {
    const mine = said('m1', 'old-chat', 'mine to see');
    const own = await service({ agentKey: 'travel-bot', owner: ALICE, ownerPublished: true }).serve(ORG, 'run-1', [mine]);
    expect(own.outcome === 'checked' && own.parts.map((p) => p.contentKey)).to.deep.equal([mine]);
    const empty = { outcome: 'checked', seq: 7, parts: [] };
    expect(await service({ agentKey: 'travel-bot', owner: BOB, ownerPublished: true }).serve(ORG, 'run-1', [mine])).to.deep.equal(empty);
    // Handed over to alice: she owns it, but the running version is bob's.
    expect(
      await service({ agentKey: 'travel-bot', owner: ALICE, ownerPublished: false }).serve(ORG, 'run-1', [mine]),
      'inherited',
    ).to.deep.equal(empty);
    expect(await service({ agentKey: 'travel-bot', owner: ALICE }).serve(ORG, 'run-1', [mine]), 'no publisher').to.deep.equal(empty);
  });

  it('memory off for the org, the run\'s conversation or a refused person is off, never an empty serve', async () => {
    const mine = said('m1', 'old-chat', 'mine to see');
    policy = { mode: 'off', review: 'auto' };
    expect(await service().serve(ORG, 'run-1', [mine])).to.deep.equal({ outcome: 'off' });
    policy = { mode: 'user', review: 'auto' };
    chats.set('run-chat', { audience: privateTo(ALICE), memoryOn: false });
    expect(await service().serve(ORG, 'run-1', [])).to.deep.equal({ outcome: 'off' });
    chats.set('run-chat', { audience: privateTo(ALICE), memoryOn: true });
    actorRefused = true;
    expect(await service().serve(ORG, 'run-1', [mine])).to.deep.equal({ outcome: 'off' });
  });

  for (const dependency of ['registry', 'conversations', 'feed', 'labels']) {
    it(`an outage of the ${dependency} is incomplete, never nothing served, and logs no words`, async () => {
      const mine = said('m1', 'old-chat', 'mine to see');
      failing.add(dependency);
      expect(await service().serve(ORG, 'run-1', [mine])).to.deep.equal({ outcome: 'incomplete' });
      assertNotLogged(logger, 'mine to see', 'secret words', 'Bearer');
    });
  }

  it('its log line says who asked, the pre-run packet by default or the recall tool (memory v2 B2), and no words', async () => {
    const mine = said('m1', 'old-chat', 'mine to see');
    await service().serve(ORG, 'run-1', [mine]);
    await service().serve(ORG, 'run-1', [mine], 'tool');
    const served = logger.info.getCalls().filter((call) => call.args[0] === 'memory.packet_served');
    expect(served.map((call) => (call.args[1] as { via: string }).via)).to.deep.equal(['push', 'tool']);
    assertNotLogged(logger, 'mine to see');
  });

  it('a run that is not there is not found', async () => {
    let error: unknown;
    try {
      await service().serve(ORG, 'run-2', []);
    } catch (e) {
      error = e;
    }
    expect(error).to.be.instanceOf(HarnessNotFoundError);
  });

  it(`reads at most ${MAX_PACKET_KEYS} keys a call`, async () => {
    const keys = Array.from({ length: MAX_PACKET_KEYS + 5 }, (_, n) => said(`m${n}`, 'old-chat', `words ${n}`));
    const answer = await service().serve(ORG, 'run-1', keys);
    expect(answer.outcome === 'checked' && answer.parts.length).to.equal(MAX_PACKET_KEYS);
  });

  it('one origin per part: a paste or attachment anywhere wins, typed and unknown together read as unknown', () => {
    const of = (...origins: PartOrigin[]) => partOrigin({ origins: origins.map((origin, n) => ({ start: n, end: n + 1, origin })) });
    expect(of('typed')).to.equal('typed');
    expect(of()).to.equal('unknown');
    expect(of('typed', 'unknown')).to.equal('unknown');
    expect(of('typed', 'pasted')).to.equal('pasted');
    expect(of('unknown', 'attached')).to.equal('attached');
  });
});
