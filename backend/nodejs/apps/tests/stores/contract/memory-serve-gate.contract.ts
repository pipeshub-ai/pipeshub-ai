/**
 * The memory serve gate over a real conversation store: it reads who can read each holder, and whether it still
 * exists, from `currentPartVersions` at the moment of the call, so a share, a move, a visibility change, a delete, a
 * regenerate or memory off takes effect at once, with no change consumer running. Store-neutral.
 */
import { expect } from 'chai';
import type { ConversationRepository, NewMessage, NewSession } from '../../../src/libs/repositories/conversation';
import { makeOrgContext, runWithOrgContext } from '../../../src/libs/context/orgContext';
import {
  MemoryServeGate,
  type GateSubject,
  type ServeItem,
} from '../../../src/modules/agent-harness/application/memory-serve-gate';

export interface MemoryServeGateFixture {
  repo: ConversationRepository;
  newId(): string;
}

export function describeMemoryServeGateContract(fx: MemoryServeGateFixture): void {
  const { repo } = fx;
  const gate = new MemoryServeGate({
    conversations: repo,
    settings: { read: async () => ({ mode: 'user', review: 'auto' }) },
    personal: { memoryOff: async () => false },
    consent: { mayReadPerson: async () => false },
    labels: { checkTurns: async (_viewer, turns) => new Set(turns.map((t) => t.id)) },
  });
  const userMsg = (content: string): NewMessage => ({ messageType: 'user_query', content, createdAt: new Date(), updatedAt: new Date() });
  const asOrg = <T>(org: string, user: string, fn: () => Promise<T>): Promise<T> =>
    runWithOrgContext(makeOrgContext({ orgId: org, userId: user, kind: 'user', source: 'jwt' }), fn);
  /** A chat of `user` with one message of theirs; its session and message ids. */
  const chat = async (org: string, user: string, text: string, over: Partial<NewSession> = {}) => {
    const s = await repo.openSession(
      { orgId: org, userId: user, initiator: user, title: 'chat', lastActivityAt: Date.now(), status: 'Complete', sessionType: 'chat', ...over },
      userMsg(text),
    );
    const [first] = await repo.listMessages(s._id, { orgId: org });
    return { sessionId: s._id, messageId: first!.dto._id };
  };
  const statement = (org: string, author: string, messageId: string): ServeItem => ({
    itemId: messageId,
    orgId: org,
    partitionKey: `person:${author}`,
    scope: { kind: 'person', id: author },
    authorId: author,
    label: { complete: true, sources: [] },
    status: 'kept',
    origin: 'typed',
    speaker: 'person',
    integrity: 'first_party',
    parts: [{ authorId: author, holders: [{ messageId, contentRev: 0 }] }],
    references: [],
  });
  const runIn = (org: string, actor: string, run: { sessionId: string; messageId: string }): GateSubject => ({
    orgId: org,
    actorId: actor,
    agentKey: null,
    sessionId: run.sessionId,
    requestMessageId: run.messageId,
    path: 'tool',
    authorization: 'Bearer x',
  });
  const served = async (subject: GateSubject, item: ServeItem) => {
    const result = await gate.gate(subject, [item]);
    if (result.outcome !== 'checked') return result.outcome;
    return result.served.length === 1;
  };
  const openToProject = (org: string, user: string, sessionId: string, projectId: string, visibility: 'project' | 'private') =>
    asOrg(org, user, () => repo.setProjectLink({ kind: 'chat' }, sessionId, { projectId, projectVisibility: visibility }));

  describe('memory serve gate over the conversation store', () => {
    it('T-13g: a private chat is not served into a project-open chat; opening it to the project changes the next call', async () => {
      const org = fx.newId(), alice = fx.newId(), project = fx.newId();
      const x = await chat(org, alice, 'I moved to Berlin');
      const y = await chat(org, alice, 'plan the offsite');
      await openToProject(org, alice, x.sessionId, project, 'private');
      await openToProject(org, alice, y.sessionId, project, 'project');
      const item = statement(org, alice, x.messageId);
      expect(await served(runIn(org, alice, y), item), 'private X into open Y').to.equal(false);
      expect(await served(runIn(org, alice, x), statement(org, alice, y.messageId)), 'open Y into private X').to.equal(true);
      await openToProject(org, alice, x.sessionId, project, 'project');
      expect(await served(runIn(org, alice, y), item), 'X opened to the project').to.equal(true);
    });

    it('T-13j: a shared chat still serves its author in a private chat, and not in a chat shared with someone else', async () => {
      const org = fx.newId(), alice = fx.newId(), bob = fx.newId(), carol = fx.newId();
      const a = await chat(org, alice, 'my budget is 40k');
      await repo.setSharing({ kind: 'chat' }, a.sessionId, { isShared: true, sharedWith: [{ userId: bob, accessLevel: 'read' }], orgId: org });
      const mine = await chat(org, alice, 'private question');
      const withCarol = await chat(org, alice, 'with carol');
      await repo.setSharing({ kind: 'chat' }, withCarol.sessionId, { isShared: true, sharedWith: [{ userId: carol, accessLevel: 'read' }], orgId: org });
      const item = statement(org, alice, a.messageId);
      expect(await served(runIn(org, alice, mine), item)).to.equal(true);
      expect(await served(runIn(org, alice, withCarol), item)).to.equal(false);
      expect(await served(runIn(org, bob, a), item), "another person's statement to a participant").to.equal(false);
    });

    it('a move into a project is followed on the next call, with no consumer running', async () => {
      const org = fx.newId(), alice = fx.newId(), project = fx.newId();
      const said = await chat(org, alice, 'the launch is on the 3rd');
      const run = await chat(org, alice, 'project run');
      await openToProject(org, alice, run.sessionId, project, 'project');
      const item = statement(org, alice, said.messageId);
      expect(await served(runIn(org, alice, run), item)).to.equal(false);
      await openToProject(org, alice, said.sessionId, project, 'project');
      expect(await served(runIn(org, alice, run), item)).to.equal(true);
    });

    it('memory off, a delete or a regenerate of the holder withholds at once; memory off on the run serves nothing', async () => {
      const org = fx.newId(), alice = fx.newId();
      const run = await chat(org, alice, 'run');
      const off = await chat(org, alice, 'one');
      const deleted = await chat(org, alice, 'two');
      const edited = await chat(org, alice, 'three');
      await repo.setMemoryOn(off.sessionId, { orgId: org, userId: alice }, false);
      await repo.softDelete(deleted.sessionId, { orgId: org, userId: alice });
      await repo.updateUserQueryContent(edited.messageId, org, edited.sessionId, 'three, edited');
      for (const held of [off, deleted, edited]) {
        expect(await served(runIn(org, alice, run), statement(org, alice, held.messageId))).to.equal(false);
      }
      const kept = await chat(org, alice, 'four');
      expect(await served(runIn(org, alice, run), statement(org, alice, kept.messageId))).to.equal(true);
      await repo.setMemoryOn(run.sessionId, { orgId: org, userId: alice }, false);
      expect(await served(runIn(org, alice, run), statement(org, alice, kept.messageId))).to.equal('off');
    });

    it('an edit and a widening between the text read and the audience read never serve the old text to the wider audience', async () => {
      const org = fx.newId(), alice = fx.newId(), project = fx.newId();
      const x = await chat(org, alice, 'I moved to Berlin');
      const y = await chat(org, alice, 'plan the offsite');
      await openToProject(org, alice, x.sessionId, project, 'private');
      await openToProject(org, alice, y.sessionId, project, 'project');
      const interleave = async () => {
        await repo.updateUserQueryContent(x.messageId, org, x.sessionId, 'I moved to Lisbon');
        await openToProject(org, alice, x.sessionId, project, 'project');
      };
      // A store that reads the conversations apart from the messages (MongoDB) gets the edit and the widening between
      // the two reads; one that reads both in one statement (PostgreSQL) has no such gap, so they land after the call.
      const target = repo as { currentSessionStates: ConversationRepository['currentSessionStates'] };
      const states = target.currentSessionStates;
      let interleaved = false;
      target.currentSessionStates = async (...args) => {
        if (!interleaved) {
          interleaved = true;
          await interleave();
        }
        return states(...args);
      };
      let first: boolean | string;
      try {
        first = await served(runIn(org, alice, y), statement(org, alice, x.messageId));
      } finally {
        delete (target as Partial<typeof target>).currentSessionStates;
      }
      if (!interleaved) await interleave();
      expect(first, 'the superseded text under the widened audience').to.equal(false);
      expect(await served(runIn(org, alice, y), statement(org, alice, x.messageId)), 'and on the next call').to.equal(false);
      expect(
        await served(runIn(org, alice, y), { ...statement(org, alice, x.messageId), parts: [{ authorId: alice, holders: [{ messageId: x.messageId, contentRev: 1 }] }] }),
        'the current text, now open to the project',
      ).to.equal(true);
    });

    it("cross-org: another org's message is never served, even named with the reader's org", async () => {
      const org = fx.newId(), other = fx.newId(), alice = fx.newId();
      const theirs = await chat(other, alice, 'other org');
      const run = await chat(org, alice, 'run');
      expect(await served(runIn(org, alice, run), statement(org, alice, theirs.messageId))).to.equal(false);
      expect(await served(runIn(org, alice, run), statement(other, alice, theirs.messageId))).to.equal(false);
    });
  });
}
