/**
 * Chat records over each store's ConversationRepository (memory v2, design 3.13; CHAT-03, CHAT-04): a durable harness
 * chat with memory on resolves to the session's fields and one block per current part version, read again on every
 * resolve; a chat citation resolves to its record and block, and the block's hash is the part's.
 */
import { expect } from 'chai';
import type { ConversationRepository, NewMessage, NewSession } from '../../../src/libs/repositories/conversation';
import { makeOrgContext, runWithOrgContext } from '../../../src/libs/context/orgContext';
import { ChatRecords } from '../../../src/modules/agent-harness/application/chat-records';
import { chatRecordIdOf } from '../../../src/modules/agent-harness/domain/chat-records';
import { canonicalSha256 } from '../../../src/libs/utils/canonical-json';
import { registrationOf } from '../../../src/modules/agent-harness/domain/memory-parts';
import { chatMemoryAllowance } from '../../../src/modules/agent-harness/application/chat-records';
import { ChatNodeReconciler } from '../../../src/modules/agent-harness/application/memory-parts/chat-node-reconciler';
import { InMemoryChatNodes } from '../../../src/modules/agent-harness/adapters/in-memory-chat-nodes';
import { MEMORY_OFF, PERSONAL_MEMORY } from '../../../src/modules/agent-harness/domain/memory';

export interface ChatRecordsFixture {
  repo: ConversationRepository;
  newId(): string;
}

/** The part's hash in the one digest scheme (RFC 8785 + SHA-256), written out here so a change on either side fails. */
const partHash = (content: string, parts: unknown = null): string => canonicalSha256(['ch1', content, parts]);
/** A part version id as the part registry names it: session, message, kind, revision and a hash prefix. */
const versionId = (session: string, message: string, kind: string, rev: number, content: string): string =>
  `${session}:${message}:${kind}:${String(rev)}:${partHash(content).slice(0, 16)}`;

export function describeChatRecordsContract(fx: ChatRecordsFixture): void {
  const { repo } = fx;
  const records = new ChatRecords(repo, { allows: async () => true });
  const msg = (messageType: 'user_query' | 'bot_response', content: string, over: Partial<NewMessage> = {}): NewMessage => ({
    messageType,
    content,
    createdAt: new Date(),
    updatedAt: new Date(),
    ...over,
  });
  const asOrg = <T>(org: string, user: string, fn: () => Promise<T>): Promise<T> =>
    runWithOrgContext(makeOrgContext({ orgId: org, userId: user, kind: 'user', source: 'jwt' }), fn);
  const chat = async (over: Partial<NewSession> = {}) => {
    const org = fx.newId(), user = fx.newId();
    const s = await repo.openSession(
      {
        orgId: org, userId: user, initiator: user, title: 'chat', lastActivityAt: Date.now(), status: 'Complete',
        sessionType: 'chat', harnessVersion: 'durable-v1', ...over,
      },
      msg('user_query', 'the launch is when?'),
    );
    const [answer] = await repo.appendMessages(s._id, org, [msg('bot_response', 'the launch is on the 3rd')]);
    const question = (await repo.listMessages(s._id, { orgId: org }))[0]!.dto._id;
    return { org, user, id: s._id, recordId: chatRecordIdOf(s._id), question, answer: answer!._id };
  };

  describe('chat records (CHAT-03, CHAT-04)', () => {
    it("CHAT-03: a chat record's fields equal the session's", async () => {
      const w = await chat({ sessionType: 'agent', agentKey: 'agent-1' });
      const row = (await repo.findHarnessSession(w.id, w.org))!;
      const record = await records.resolve(w.org, w.recordId);
      expect(record).to.not.equal(null);
      expect(record).to.deep.include({
        recordId: w.recordId,
        recordType: 'CHAT',
        sessionId: w.id,
        chatKind: 'agent',
        agentKey: 'agent-1',
        projectId: null,
        projectVisibility: null,
        ownerId: w.user,
        audience: { owner: w.user, shareUsers: [], shareTeams: [] },
        lastActivityAt: row.session.lastActivityAt,
        rev: row.session.rev ?? 0,
      });
      expect(record!.createdAt).to.equal(new Date(row.session.createdAt!).getTime());
      expect(record!.blocks.map((b) => [b.messageId, b.partKind, b.contentRev])).to.deep.equal([
        [w.question, 'user', 0],
        [w.answer, 'answer', 0],
      ]);
      expect(record!.blocks.map((b) => b.blockId)).to.deep.equal([
        versionId(w.id, w.question, 'user', 0, 'the launch is when?'),
        versionId(w.id, w.answer, 'answer', 0, 'the launch is on the 3rd'),
      ]);
      const plain = await chat();
      expect((await records.resolve(plain.org, plain.recordId))?.chatKind).to.equal('default');
    });

    it('CHAT-03: a move, a share and a visibility change show on the next read (negative control: a cached audience)', async () => {
      const w = await chat();
      const [p1, p2, bob] = [fx.newId(), fx.newId(), fx.newId()];
      await asOrg(w.org, w.user, () => repo.setProjectLink({ kind: 'chat' }, w.id, { projectId: p1, projectVisibility: 'private' }));
      expect(await records.resolve(w.org, w.recordId)).to.deep.include({
        projectId: p1,
        projectVisibility: 'private',
        audience: { owner: w.user, shareUsers: [], shareTeams: [] },
      });
      await asOrg(w.org, w.user, () => repo.setProjectVisibility({ kind: 'chat' }, w.id, 'project'));
      expect((await records.resolve(w.org, w.recordId))!.audience).to.deep.equal({
        owner: w.user, shareUsers: [], shareTeams: [], openProject: p1,
      });
      await repo.setSharing({ kind: 'chat' }, w.id, { isShared: true, sharedWith: [{ userId: bob, accessLevel: 'read' }], orgId: w.org });
      expect((await records.resolve(w.org, w.recordId))!.audience.shareUsers).to.deep.equal([bob]);
      await asOrg(w.org, w.user, () => repo.setProjectLink({ kind: 'chat' }, w.id, { projectId: p2, projectVisibility: 'private' }));
      const moved = (await records.resolve(w.org, w.recordId))!;
      expect([moved.projectId, moved.audience.openProject]).to.deep.equal([p2, undefined]);
      expect(moved.recordId).to.equal(w.recordId);
    });

    it('CHAT-03: blocks follow part versions through a regenerate, an edit and a retirement', async () => {
      const w = await chat();
      await repo.replaceMessage(w.answer, w.org, msg('bot_response', 'the launch is on the 4th'));
      await repo.updateUserQueryContent(w.question, w.org, w.id, 'when is the launch?');
      const record = (await records.resolve(w.org, w.recordId))!;
      expect(record.blocks.map((b) => [b.blockId, b.blockHash])).to.deep.equal([
        [versionId(w.id, w.question, 'user', 1, 'when is the launch?'), partHash('when is the launch?')],
        [versionId(w.id, w.answer, 'answer', 1, 'the launch is on the 4th'), partHash('the launch is on the 4th')],
      ]);
      expect(await repo.retireMessages(w.id, w.org, [w.answer], w.user)).to.equal(1);
      expect((await records.resolve(w.org, w.recordId))!.blocks.map((b) => b.messageId)).to.deep.equal([w.question]);
    });

    it('no record for a classic, temporary, memory-off, deleted or scheduled chat, another org, or an id that is not a chat', async () => {
      const classic = await chat({ harnessVersion: undefined });
      const temporary = await chat({ isTemporary: true });
      const fired = await chat({ metadata: { origin: 'schedule' } });
      const off = await chat();
      expect(await repo.setMemoryOn(off.id, { orgId: off.org, userId: off.user }, false)).to.equal(true);
      const gone = await chat();
      expect(await repo.softDelete(gone.id, { orgId: gone.org, userId: gone.user })).to.not.equal(null);
      const live = await chat();
      for (const w of [classic, temporary, fired, off, gone]) {
        expect(await records.resolve(w.org, w.recordId), w.recordId).to.equal(null);
      }
      expect(await records.resolve(fx.newId(), live.recordId)).to.equal(null);
      expect(await records.resolve(live.org, live.id)).to.equal(null);
      expect(await records.resolve(live.org, 'chat:')).to.equal(null);
      expect(await records.resolve(live.org, 'chat:not-an-id')).to.equal(null);
      // One spelling: the store matches an id in any case, the record id does not (D2).
      expect(await records.resolve(live.org, `chat:${live.id.toUpperCase()}`)).to.equal(null);
      expect(await records.resolve(live.org, live.recordId)).to.not.equal(null);
    });

    it('C1: a block hash is the same on every store, whatever order the stored parts keep their keys in', async () => {
      const w = await chat();
      const parts = [
        { content: 'gamma', type: 'text' },
        { type: 'user_input', content: 'delta', attachments: [{ recordName: 'f.pdf', recordId: 'up-1' }] },
      ];
      const [m] = await repo.appendMessages(w.id, w.org, [msg('bot_response', 'with parts', { parts } as Partial<NewMessage>)]);
      const block = (await records.resolve(w.org, w.recordId))!.blocks.find((b) => b.messageId === m!._id);
      expect(block?.blockHash).to.equal(partHash('with parts', parts));
    });

    it("C3: another member's turn copied into the chat is not a block (nor are tool rows or errors)", async () => {
      const w = await chat();
      const [theirs] = await repo.appendMessages(w.id, w.org, [
        msg('user_query', 'their words', { foreignTurn: true } as Partial<NewMessage>),
      ]);
      await repo.appendMessages(w.id, w.org, [{ messageType: 'error', content: 'e', createdAt: new Date(), updatedAt: new Date() } as NewMessage]);
      const record = (await records.resolve(w.org, w.recordId))!;
      expect(record.blocks.map((b) => b.messageId)).to.deep.equal([w.question, w.answer]);
      expect(record.blocks.map((b) => b.messageId)).to.not.include(theirs!._id);
    });

    it('C5: a chat whose parts are all retired still resolves, with no live block; a citation into it reads "block gone"', async () => {
      const w = await chat();
      expect(await repo.retireMessages(w.id, w.org, [w.question, w.answer], w.user)).to.equal(2);
      const record = await records.resolve(w.org, w.recordId);
      expect(record).to.deep.include({ recordId: w.recordId, ownerId: w.user, blocks: [] });
      expect(record!.audience).to.deep.equal({ owner: w.user, shareUsers: [], shareTeams: [] });
      const got = await records.resolveCitation(w.org, { sourceKind: 'chat', recordId: w.recordId, blockId: versionId(w.id, w.answer, 'answer', 0, 'the launch is on the 3rd') });
      expect(got).to.deep.include({ block: null });
      expect(got?.record.recordId).to.equal(w.recordId);
    });

    it("C2: an edit between the message read and the revision read never gives a block another version's hash", async () => {
      const w = await chat();
      let edited = false;
      let reads = 0;
      // The edit lands just before the second batched revision read, after the text was read: that text is a version behind.
      const racing = new Proxy(repo, {
        get(target, key, receiver) {
          if (key !== 'currentPartVersions') return Reflect.get(target, key, receiver) as unknown;
          return async (org: string, ids: readonly string[]) => {
            reads += 1;
            if (reads === 2) {
              edited = true;
              await target.replaceMessage(w.answer, w.org, msg('bot_response', 'the launch is on the 9th'));
            }
            return target.currentPartVersions(org, ids);
          };
        },
      });
      const block = (await new ChatRecords(racing, { allows: async () => true }).resolve(w.org, w.recordId))!.blocks.find((b) => b.messageId === w.answer)!;
      expect(edited).to.equal(true);
      expect([block.blockId, block.blockHash]).to.deep.equal([versionId(w.id, w.answer, 'answer', 1, 'the launch is on the 9th'), partHash('the launch is on the 9th')]);
    });

    it("a chat's blocks are the part registry's holders: same part version ids and hashes for the same parts", async () => {
      const w = await chat();
      const parts = [{ content: 'gamma', type: 'text' }];
      await repo.appendMessages(w.id, w.org, [msg('bot_response', 'with parts', { parts } as Partial<NewMessage>)]);
      await repo.replaceMessage(w.answer, w.org, msg('bot_response', 'the launch is on the 4th'));
      const record = (await records.resolve(w.org, w.recordId))!;
      const versions = new Map(
        (await repo.currentPartVersions(w.org, record.blocks.map((b) => b.messageId))).map((v) => [v.messageId, v.contentRev]),
      );
      const holders = (await repo.listMessages(w.id, { orgId: w.org })).map(({ dto }) =>
        registrationOf(w.id, w.user, { ...dto, messageId: dto._id }, {
          contentRev: versions.get(dto._id) ?? -1, suspended: false, projectId: null, agentKey: null,
        })!.holder,
      );
      expect(record.blocks.map((b) => [b.messageId, b.blockId, b.blockHash])).to.deep.equal(
        holders.map((h) => [h.messageId, h.partVersionId, h.contentHash]),
      );
      expect(record.blocks).to.have.length(3);
    });

    it('D1: a chat being appended to while it is resolved still resolves; every block it gives is its version', async () => {
      const w = await chat();
      let stop = false, appended = 0;
      const writer = (async () => {
        while (!stop) {
          await repo.appendMessages(w.id, w.org, [msg('bot_response', `x${String(appended)}`)]);
          appended += 1;
        }
      })();
      try {
        for (let i = 0; i < 20; i += 1) {
          const record = (await records.resolve(w.org, w.recordId))!;
          const rows = new Map((await repo.listMessages(w.id, { orgId: w.org })).map(({ dto }) => [dto._id, dto]));
          for (const b of record.blocks) {
            expect(b.blockHash, b.messageId).to.equal(partHash(rows.get(b.messageId)!.content));
          }
          expect(record.blocks.map((b) => b.messageId).slice(0, 2)).to.deep.equal([w.question, w.answer]);
        }
      } finally {
        stop = true;
        await writer;
      }
      expect(appended).to.be.greaterThan(0);
    });

    it('CHAT-04: a citation {sourceKind: chat, recordId, blockId} resolves to the record and the block; its hash is the part’s', async () => {
      const w = await chat();
      const blockId = versionId(w.id, w.answer, 'answer', 0, 'the launch is on the 3rd');
      const got = await records.resolveCitation(w.org, { sourceKind: 'chat', recordId: w.recordId, blockId });
      expect(got?.record.recordId).to.equal(w.recordId);
      expect(got?.block).to.deep.equal({
        blockId,
        messageId: w.answer,
        partKind: 'answer',
        contentRev: 0,
        blockHash: partHash('the launch is on the 3rd'),
      });
      await repo.replaceMessage(w.answer, w.org, msg('bot_response', 'the launch is on the 5th'));
      const stale = await records.resolveCitation(w.org, { sourceKind: 'chat', recordId: w.recordId, blockId });
      expect(stale?.record.recordId).to.equal(w.recordId);
      expect(stale?.block).to.equal(null);
      expect(await records.resolveCitation(w.org, { sourceKind: 'indexed', recordId: w.recordId, blockId })).to.equal(null);
      expect(await records.resolveCitation(fx.newId(), { sourceKind: 'chat', recordId: w.recordId, blockId })).to.equal(null);
    });

    it("CHAT-06: memory off, temporary and classic chats get no record or node; memory switched off later, the owner's switch, the org's policy and a delete remove the record, its blocks and (at the next pass, or at once by its tombstone) the node", async () => {
      const off = new Set<string>();
      let orgOff = false;
      const allowance = chatMemoryAllowance(
        { read: async () => (orgOff ? MEMORY_OFF : PERSONAL_MEMORY) },
        { memoryOff: async (_org: string, user: string) => off.has(user) },
      );
      const gated = new ChatRecords(repo, allowance);
      const nodes = new InMemoryChatNodes();
      const pass = (org: string) => new ChatNodeReconciler({ conversations: repo, allowance, nodes }).reconcileOrg(org);
      const nodeIds = (org: string) => nodes.idsAfter(org, null, 100);

      const memoryOff = await chat();
      expect(await repo.setMemoryOn(memoryOff.id, { orgId: memoryOff.org, userId: memoryOff.user }, false)).to.equal(true);
      for (const w of [memoryOff, await chat({ isTemporary: true }), await chat({ harnessVersion: undefined })]) {
        expect(await gated.resolve(w.org, w.recordId), w.recordId).to.equal(null);
        await pass(w.org);
        expect(await nodeIds(w.org), w.recordId).to.deep.equal([]);
      }

      // On: the record, its blocks and its node with its id and dates only.
      const later = await chat();
      const cite = async (w: typeof later) => {
        const record = (await gated.resolve(w.org, w.recordId))!;
        const block = record.blocks.find((b) => b.messageId === w.answer)!;
        return gated.resolveCitation(w.org, { sourceKind: 'chat', recordId: w.recordId, blockId: block.blockId });
      };
      expect((await cite(later))?.block).to.not.equal(null);
      expect(await pass(later.org)).to.deep.equal({ put: 1, removed: 0 });
      const [node] = [...nodes.nodes.get(later.org)!.values()];
      expect(Object.keys(node!).sort()).to.deep.equal(['createdAt', 'lastActivityAt', 'recordId']);
      expect(node!.recordId).to.equal(later.recordId);

      // Memory switched off for the conversation later.
      const blockOf = (await gated.resolve(later.org, later.recordId))!.blocks[0]!.blockId;
      expect(await repo.setMemoryOn(later.id, { orgId: later.org, userId: later.user }, false)).to.equal(true);
      expect(await gated.resolve(later.org, later.recordId)).to.equal(null);
      expect(await gated.resolveCitation(later.org, { sourceKind: 'chat', recordId: later.recordId, blockId: blockOf })).to.equal(null);
      expect(await pass(later.org)).to.deep.equal({ put: 0, removed: 1 });

      // The owner's own switch, then the org's policy.
      const owned = await chat();
      await pass(owned.org);
      off.add(owned.user);
      expect(await gated.resolve(owned.org, owned.recordId)).to.equal(null);
      expect(await pass(owned.org)).to.deep.equal({ put: 0, removed: 1 });
      off.delete(owned.user);
      expect(await pass(owned.org)).to.deep.equal({ put: 1, removed: 0 });
      orgOff = true;
      expect(await gated.resolve(owned.org, owned.recordId)).to.equal(null);
      expect(await pass(owned.org)).to.deep.equal({ put: 0, removed: 1 });
      orgOff = false;

      // A delete: the record and its blocks at once, the node at the next pass.
      const deleted = await chat();
      await pass(deleted.org);
      const block = (await cite(deleted))!.block!;
      expect(await repo.softDelete(deleted.id, { orgId: deleted.org, userId: deleted.user })).to.not.equal(null);
      expect(await gated.resolve(deleted.org, deleted.recordId)).to.equal(null);
      expect(await gated.resolveCitation(deleted.org, { sourceKind: 'chat', recordId: deleted.recordId, blockId: block.blockId })).to.equal(null);
      expect(await nodeIds(deleted.org)).to.deep.equal([deleted.recordId]);
      expect(await pass(deleted.org)).to.deep.equal({ put: 0, removed: 1 });
      expect(await nodeIds(deleted.org)).to.deep.equal([]);

      // The tombstone, run on the change: the node goes at once, and a live chat's stays.
      const tomb = await chat();
      await pass(tomb.org);
      const reconciler = new ChatNodeReconciler({ conversations: repo, allowance, nodes });
      expect(await reconciler.removeIfGone(tomb.org, tomb.id)).to.equal(false);
      expect(await repo.setMemoryOn(tomb.id, { orgId: tomb.org, userId: tomb.user }, false)).to.equal(true);
      expect(await reconciler.removeIfGone(tomb.org, tomb.id)).to.equal(true);
      expect(await nodeIds(tomb.org)).to.deep.equal([]);
    });
  });
}
