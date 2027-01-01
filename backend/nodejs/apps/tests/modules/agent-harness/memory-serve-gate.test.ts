import fs from 'node:fs';
import path from 'node:path';
import { expect } from 'chai';
import type { AudienceDescriptor, PartVersionDto } from '../../../src/libs/repositories/conversation';
import {
  MemoryServeGate,
  type GateSubject,
  type MemoryServeGateDeps,
  type ServeItem,
} from '../../../src/modules/agent-harness/application/memory-serve-gate';
import type { HarnessLogger } from '../../../src/modules/agent-harness/application/harness-log';
import type { MemoryPolicy } from '../../../src/modules/agent-harness/domain/memory';
import type { LabelledTurn } from '../../../src/modules/agent-harness/domain/turn-labels';

const ORG = 'org-1';
const ALICE = 'alice';
const BOB = 'bob';

interface Chat {
  sessionId: string;
  live?: boolean;
  temporary?: boolean;
  memoryOn?: boolean;
  projectId?: string | null;
  audience: AudienceDescriptor;
}

const privateTo = (owner: string): AudienceDescriptor => ({ owner, shareUsers: [], shareTeams: [] });

/** A conversation store of messages, each in a chat, as `currentPartVersions` reads them. */
class Store {
  readonly chats = new Map<string, Chat>();
  readonly messages = new Map<string, { sessionId: string; org: string; contentRev: number; removed: boolean }>();
  reads = 0;
  failing = false;

  // No item here is an answer the call may serve: the gate never asks for the rows ahead.
  async historyRevisions(): Promise<never[]> {
    throw new Error('not read for kept memories');
  }

  chat(c: Chat): this {
    this.chats.set(c.sessionId, c);
    return this;
  }

  message(id: string, sessionId: string, org = ORG): this {
    this.messages.set(id, { sessionId, org, contentRev: 0, removed: false });
    return this;
  }

  async currentPartVersions(orgId: string, ids: readonly string[]): Promise<PartVersionDto[]> {
    this.reads += 1;
    if (this.failing) throw new Error('connection reset');
    const out: PartVersionDto[] = [];
    for (const id of new Set(ids)) {
      const m = this.messages.get(id);
      const c = m && this.chats.get(m.sessionId);
      if (!m || !c || m.org !== orgId) continue;
      out.push({
        messageId: id,
        sessionId: c.sessionId,
        contentRev: m.contentRev,
        content: `words of ${id}`,
        messageType: 'user_query',
        removed: m.removed,
        session: {
          live: c.live ?? true,
          temporary: c.temporary ?? false,
          memoryOn: c.memoryOn ?? true,
          ownerId: c.audience.owner,
          agentKey: null,
          projectId: c.projectId ?? null,
          audience: c.audience,
        },
      });
    }
    return out;
  }
}

describe('MemoryServeGate', () => {
  let store: Store;
  let policy: MemoryPolicy | Error;
  let personOff: boolean | Error;
  let consent: boolean | Error;
  let labels: ((turns: readonly LabelledTurn[]) => Set<string> | { unavailable: string }) | Error;
  let warnings: Array<Record<string, unknown>>;

  const logger: HarnessLogger = {
    debug: () => undefined,
    info: () => undefined,
    warn: (_m, meta) => warnings.push(meta ?? {}),
    error: () => undefined,
  };
  const orThrow = async <T>(value: T | Error): Promise<T> => {
    if (value instanceof Error) throw value;
    return value;
  };
  const deps = (): MemoryServeGateDeps => ({
    conversations: store,
    settings: { read: () => orThrow(policy) },
    personal: { memoryOff: () => orThrow(personOff) },
    consent: { mayReadPerson: () => orThrow(consent) },
    labels: {
      checkTurns: async (_viewer, turns) => {
        const check = await orThrow(labels);
        return check(turns);
      },
    },
    logger,
  });
  const gate = () => new MemoryServeGate(deps());

  const subject = (over: Partial<GateSubject> = {}): GateSubject => ({
    orgId: ORG,
    actorId: ALICE,
    agentKey: null,
    sessionId: 'run-chat',
    requestMessageId: 'run-msg',
    path: 'tool',
    authorization: 'Bearer alice',
    agentDefinition: { definitionVersion: 1 },
    ...over,
  });
  const item = (id: string, messageId: string, over: Partial<ServeItem> = {}): ServeItem => ({
    itemId: id,
    orgId: ORG,
    partitionKey: `person:${ALICE}`,
    scope: { kind: 'person', id: ALICE },
    authorId: ALICE,
    label: { complete: true, sources: [] },
    status: 'kept',
    origin: 'typed',
    speaker: 'person',
    integrity: 'first_party',
    parts: [{ authorId: ALICE, holders: [{ messageId, contentRev: 0 }] }],
    references: [],
    ...over,
  });
  const servedIds = async (s: GateSubject, items: ServeItem[]) => {
    const result = await gate().gate(s, items);
    expect(result.outcome).to.equal('checked');
    return result.outcome === 'checked' ? result.served.map((i) => i.itemId) : [];
  };

  beforeEach(() => {
    store = new Store()
      .chat({ sessionId: 'run-chat', audience: privateTo(ALICE) })
      .chat({ sessionId: 'x', audience: privateTo(ALICE) })
      .message('run-msg', 'run-chat')
      .message('m1', 'x')
      .message('m2', 'x');
    policy = { mode: 'user', review: 'auto' };
    personOff = false;
    consent = false;
    labels = (turns) => new Set(turns.map((t) => t.id));
    warnings = [];
  });

  it("serves the person's own statements, in order, with one batched read and the flow fact", async () => {
    const result = await gate().gate(subject(), [item('b', 'm2'), item('a', 'm1')]);
    expect(result).to.deep.equal({
      outcome: 'checked',
      served: [item('b', 'm2'), item('a', 'm1')],
      withheld: {},
      flowSources: ['memory:person:alice'],
    });
    expect(store.reads).to.equal(1);
  });

  describe('fails closed: a dependency that cannot be read is "incomplete", never "allowed" or "none"', () => {
    const cases: Array<[string, () => void, string]> = [
      ['the org policy', () => { policy = new Error('kv down'); }, 'switches'],
      ["the person's switch", () => { personOff = new Error('kv down'); }, 'switches'],
      ['the conversation store', () => { store.failing = true; }, 'conversations'],
      ['agent consent', () => { consent = new Error('down'); }, 'agent_consent'],
      ['the label check throwing', () => { labels = new Error('down'); }, 'labels'],
      ['the label check unavailable', () => { labels = () => ({ unavailable: 'timeout' }); }, 'labels'],
    ];
    for (const [name, breakIt, dependency] of cases) {
      it(name, async () => {
        consent = true;
        breakIt();
        const result = await gate().gate(subject({ agentKey: 'ag' }), [item('a', 'm1')]);
        expect(result).to.deep.equal({ outcome: 'incomplete', reason: 'check_unavailable' });
        expect(warnings).to.have.length(1);
        expect(warnings[0]).to.include({ event: 'memory.serve_gate.unavailable', dependency, orgId: ORG, path: 'tool' });
        expect(JSON.stringify(warnings[0])).to.not.include('Bearer');
      });
    }

    it('a store that throws synchronously is an outage too', async () => {
      const broken = new MemoryServeGate({ ...deps(), conversations: { currentPartVersions: () => { throw new TypeError('bug'); } } as never });
      expect(await broken.gate(subject(), [item('a', 'm1')])).to.deep.equal({ outcome: 'incomplete', reason: 'check_unavailable' });
    });
  });

  describe('switches', () => {
    it('org policy off, person switch off, run conversation off or gone: nothing', async () => {
      policy = { mode: 'off', review: 'auto' };
      expect(await gate().gate(subject(), [item('a', 'm1')])).to.deep.equal({ outcome: 'off', reason: 'org_off' });
      policy = { mode: 'user', review: 'auto' };
      personOff = true;
      expect(await gate().gate(subject(), [item('a', 'm1')])).to.deep.equal({ outcome: 'off', reason: 'person_off' });
      personOff = false;
      store.chats.get('run-chat')!.memoryOn = false;
      expect(await gate().gate(subject(), [item('a', 'm1')])).to.deep.equal({ outcome: 'off', reason: 'conversation_off' });
      store.chats.get('run-chat')!.live = false;
      expect(await gate().gate(subject(), [item('a', 'm1')])).to.deep.equal({ outcome: 'off', reason: 'conversation_gone' });
    });

    it("a request message of another conversation, or none, is not the run's place", async () => {
      expect(await gate().gate(subject({ requestMessageId: 'm1' }), [item('a', 'm1')])).to.deep.equal({ outcome: 'off', reason: 'conversation_gone' });
      expect(await gate().gate(subject({ requestMessageId: undefined }), [item('a', 'm1')])).to.deep.equal({ outcome: 'off', reason: 'conversation_gone' });
    });
  });

  describe('holders are checked live', () => {
    it('a holder deleted, retired, rewritten, temporary or with memory off withholds the item', async () => {
      const setups: Array<[string, () => void]> = [
        ['deleted chat', () => { store.chats.get('x')!.live = false; }],
        ['retired message', () => { store.messages.get('m1')!.removed = true; }],
        ['regenerated', () => { store.messages.get('m1')!.contentRev = 1; }],
        ['temporary chat', () => { store.chats.get('x')!.temporary = true; }],
        ['memory off on the chat', () => { store.chats.get('x')!.memoryOn = false; }],
        ['message gone', () => { store.messages.delete('m1'); }],
      ];
      for (const [name, setup] of setups) {
        store.chats.set('x', { sessionId: 'x', audience: privateTo(ALICE) });
        store.message('m1', 'x');
        setup();
        const result = await gate().gate(subject(), [item('a', 'm1')]);
        expect(result, name).to.deep.include({ outcome: 'checked', served: [], withheld: { not_current: 1 } });
      }
    });

    it('a fork: one passing holder is enough for a part; every cited part needs one', async () => {
      store.chat({ sessionId: 'gone', live: false, audience: privateTo(ALICE) }).message('g1', 'gone');
      const forked = item('a', 'g1', { parts: [{ authorId: ALICE, holders: [{ messageId: 'g1', contentRev: 0 }, { messageId: 'm1', contentRev: 0 }] }] });
      const derived = item('b', 'm1', {
        parts: [
          { authorId: ALICE, holders: [{ messageId: 'm1', contentRev: 0 }] },
          { authorId: ALICE, holders: [{ messageId: 'g1', contentRev: 0 }] },
        ],
      });
      expect(await servedIds(subject(), [forked, derived])).to.deep.equal(['a']);
    });

    it("the run's own request message is never served back to it; an earlier message of its chat still is", async () => {
      store.message('earlier', 'run-chat');
      const own = item('own', 'run-msg');
      const copied = item('copied', 'run-msg', {
        parts: [{ authorId: ALICE, holders: [{ messageId: 'run-msg', contentRev: 0 }, { messageId: 'm1', contentRev: 0 }] }],
      });
      for (const path of ['packet', 'tool'] as const) {
        const result = await gate().gate(subject({ path }), [own, item('earlier', 'earlier'), copied]);
        expect(result, path).to.deep.include({
          served: [item('earlier', 'earlier'), copied],
          withheld: { own_request: 1 },
        });
      }
    });

    it('an item resting on no part is never served', async () => {
      expect(await servedIds(subject(), [item('a', 'm1', { parts: [] })])).to.deep.equal([]);
    });
  });

  describe('isolation', () => {
    it("cross-org: another org's item, or a holder of another org, is withheld", async () => {
      store.chat({ sessionId: 'y', audience: privateTo(ALICE) }).message('other-org-msg', 'y', 'org-2');
      const result = await gate().gate(subject(), [item('a', 'm1', { orgId: 'org-2' }), item('b', 'other-org-msg')]);
      expect(result).to.deep.include({ served: [], withheld: { org: 1, not_current: 1 } });
    });

    it("cross-person: bob's statement, or alice's words read by bob's run in a chat he cannot read, is withheld", async () => {
      const bobs = item('a', 'm1', { authorId: BOB, scope: { kind: 'person', id: BOB }, partitionKey: 'person:bob' });
      expect(await servedIds(subject(), [bobs])).to.deep.equal([]);
      store.chat({ sessionId: 'bob-chat', audience: privateTo(BOB) }).message('bob-msg', 'bob-chat');
      expect(await servedIds(subject({ actorId: BOB, sessionId: 'bob-chat', requestMessageId: 'bob-msg' }), [item('a', 'm1')])).to.deep.equal([]);
    });

    it('T-13g: a private statement is not served into a project-open chat; opening it changes the next call', async () => {
      store.chats.get('run-chat')!.audience = { ...privateTo(ALICE), openProject: 'p' };
      const result = await gate().gate(subject(), [item('a', 'm1')]);
      expect(result).to.deep.include({ served: [], withheld: { audience: 1 } });
      store.chats.get('x')!.audience = { ...privateTo(ALICE), openProject: 'p' };
      expect(await servedIds(subject(), [item('a', 'm1')])).to.deep.equal(['a']);
    });

    it('T-13e: an agent the person has not opted in for gets none of their memory; the built-in assistant does', async () => {
      const result = await gate().gate(subject({ agentKey: 'ag' }), [item('a', 'm1')]);
      expect(result).to.deep.include({ served: [], withheld: { agent_consent: 1 } });
      consent = true;
      expect(await servedIds(subject({ agentKey: 'ag' }), [item('a', 'm1')])).to.deep.equal(['a']);
      consent = new Error('never asked');
      expect(await servedIds(subject(), [item('a', 'm1')])).to.deep.equal(['a']);
      const unpinned = await gate().gate(subject({ agentKey: 'ag', agentDefinition: undefined }), [item('a', 'm1')]);
      expect(unpinned, 'an agent with no pinned definition is never asked about, and gets none').to.deep.include({ served: [], withheld: { agent_consent: 1 } });
    });

    it("conversation and agent scope: the same conversation's own words; agent memory only under the agent policy", async () => {
      store.message('m-run', 'run-chat');
      const conv = item('c', 'm-run', { scope: { kind: 'conversation', id: 'run-chat' } });
      const elsewhere = item('d', 'm1', { scope: { kind: 'conversation', id: 'x' } });
      const agentItem = item('e', 'm1', { scope: { kind: 'agent', id: 'ag' }, authorId: BOB, partitionKey: 'agent:ag' });
      consent = new Error('not needed: no person-scope item');
      expect(await servedIds(subject({ agentKey: 'ag' }), [conv, elsewhere, agentItem])).to.deep.equal(['c']);
      policy = { mode: 'agent', review: 'auto' };
      const result = await gate().gate(subject({ agentKey: 'ag' }), [conv, agentItem]);
      expect(result).to.deep.include({ outcome: 'checked', flowSources: ['memory:agent:ag', 'memory:person:alice'] });
    });
  });

  describe('references, labels and paths', () => {
    it('every referenced holder must pass; an erased or suspended marker withholds the item', async () => {
      const ref = (messageId: string) => ({ authorId: ALICE, holders: [{ messageId, contentRev: 0 }] });
      store.chat({ sessionId: 'gone', live: false, audience: privateTo(ALICE) }).message('g1', 'gone');
      const items = [
        item('ok', 'm1', { references: [ref('m2')] }),
        item('lost', 'm1', { references: [ref('g1')] }),
        item('erased', 'm1', { references: ['erased'] }),
        item('suspended', 'm1', { references: ['suspended'] }),
      ];
      const result = await gate().gate(subject(), items);
      expect(result).to.deep.include({ withheld: { reference: 3 } });
      expect(result.outcome === 'checked' && result.served.map((i) => i.itemId)).to.deep.equal(['ok']);
    });

    it('a reference to a chat the run’s readers cannot all read withholds the item', async () => {
      store.chats.get('run-chat')!.audience = { owner: ALICE, shareUsers: [BOB], shareTeams: [] };
      store.chats.get('x')!.audience = { owner: ALICE, shareUsers: [BOB], shareTeams: [] };
      store.chat({ sessionId: 'priv', audience: privateTo(ALICE) }).message('p1', 'priv');
      const refsPrivate = item('a', 'm1', { references: [{ authorId: ALICE, holders: [{ messageId: 'p1', contentRev: 0 }] }] });
      expect(await servedIds(subject(), [refsPrivate, item('b', 'm1')])).to.deep.equal(['b']);
    });

    it('the label check withholds what the person can no longer read, and is asked only for the rest', async () => {
      let asked: string[] = [];
      labels = (turns) => {
        asked = turns.map((t) => t.id);
        return new Set(['a']);
      };
      const result = await gate().gate(subject(), [item('a', 'm1'), item('b', 'm2'), item('h', 'm1', { status: 'hidden' })]);
      expect(asked).to.deep.equal(['a', 'b']);
      expect(result).to.deep.include({ withheld: { label: 1, path: 1 } });
    });

    it('a hook takes only typed, first-party, kept statements of the person', async () => {
      const items = [
        item('kept', 'm1'),
        item('stale', 'm1', { status: 'stale' }),
        item('pasted', 'm1', { origin: 'pasted' }),
        item('answer', 'm1', { speaker: 'assistant' }),
      ];
      expect(await servedIds(subject({ path: 'hook' }), items)).to.deep.equal(['kept']);
      expect(await servedIds(subject({ path: 'tool' }), items)).to.deep.equal(['kept', 'stale', 'pasted', 'answer']);
    });

    it('run recall only: the person\'s own export is refused before anything is read', async () => {
      const exporting = { ...subject({ sessionId: undefined, requestMessageId: undefined }), path: 'export' } as unknown as GateSubject;
      let refused: unknown;
      try {
        await gate().gate(exporting, [item('a', 'm1')]);
      } catch (error) {
        refused = error;
      }
      expect(refused).to.be.instanceOf(Error);
      expect(store.reads).to.equal(0);
    });

    it('run recall only: the Memories page and the memory service never reach the gate', () => {
      // Pause answers `off` here and a runless read cannot pass the conversation scope, so a personal control on the
      // gate would hide a paused person's own memories (MEMSW-2 pins that their page still lists them).
      const src = path.resolve(__dirname, '../../../src');
      const importers: string[] = [];
      const walk = (dir: string): void => {
        for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
          const full = path.join(dir, entry.name);
          if (entry.isDirectory()) walk(full);
          else if (entry.name.endsWith('.ts') && /memory-serve-gate['"]/.test(fs.readFileSync(full, 'utf8'))) {
            importers.push(path.relative(src, full).split(path.sep).join('/'));
          }
        }
      };
      walk(src);
      expect(importers.sort()).to.deep.equal([
        'modules/agent-harness/application/memory-agent-consent.ts',
        'modules/agent-harness/application/memory-packet.ts',
        'modules/agent-harness/binders/execution.ts',
      ]);
    });

    it('no items: no label check and nothing served', async () => {
      labels = new Error('not asked');
      expect(await gate().gate(subject(), [])).to.deep.equal({ outcome: 'checked', served: [], withheld: {}, flowSources: [] });
    });
  });
});
