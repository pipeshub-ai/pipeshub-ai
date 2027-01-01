/**
 * The change rows and content revisions every ConversationRepository writes, and the batched read of current versions
 * (`currentPartVersions`). Store-neutral: the store supplies how to read its outbox and count its statements, outside
 * the repository.
 *
 * A message's content revision moves on every write of its text and on nothing else; every write of a conversation's
 * rows or of who can read it appends one change row in the write's own unit of work, so the row and the write commit
 * or roll back together; a conversation's rows come out in the order they were written.
 */
import { expect } from 'chai';
import type {
  ConversationChange,
  ConversationRepository,
  NewMessage,
  NewSession,
  PartVersionDto,
} from '../../../src/libs/repositories/conversation';
import { makeOrgContext, runWithOrgContext } from '../../../src/libs/context/orgContext';
import { createCompareBranch } from '../../../src/modules/enterprise_search/utils/fork-conversation';
import type { ScopedUnitOfWork } from './unit-of-work-scope';

export interface ConversationChangeFixture {
  repo: ConversationRepository;
  uow: ScopedUnitOfWork;
  /** True when a failed unit of work rolls back (replica set, PostgreSQL). */
  transactional: boolean;
  newId(): string;
  /** The change rows of one conversation as stored in the outbox, in the order the outbox delivers them. */
  changeRowsOf(orgId: string, sessionId: string): Promise<ConversationChange[]>;
  /** Makes every change row append fail until the returned function is called. */
  breakChangeRows(): () => void;
  /**
   * The classic fork (`copySessionUpToMessage`) of `sourceId` up to `messageId`, as the fork route runs it; its id.
   * Absent where the route's harness stores do not run on this store in this suite (PostgreSQL): there the shared rule
   * it relies on (`createSession({ copyOf })`) is tested, and `conversation-copy-paths.test.ts` pins that it names its source.
   */
  classicFork?(sourceId: string, orgId: string, userId: string, messageId: string): Promise<string>;
  /**
   * Runs `read`, with `write` landing between its reads of a store that reads in more than one step (MongoDB: the
   * messages, then their sessions); on a store that reads in one statement, before it.
   */
  betweenReads<T>(read: () => Promise<T>, write: () => Promise<void>): Promise<T>;
  /**
   * Shares the conversation with a person and a team the way an edition that keeps share rows of its own does, past this
   * repository's share writes (MongoDB: rows in `sharedWith`; PostgreSQL: rows behind the replaced share seams).
   */
  shareAsEdition(orgId: string, sessionId: string, share: { userId: string; teamId: string }): Promise<void>;
  /** A session's stored memory switch, read outside the repository: null when absent (on), else as stored. */
  rawMemoryOn(sessionId: string): Promise<boolean | null>;
  /** How many statements the store was sent while `fn` ran. */
  countStatements<T>(fn: () => Promise<T>): Promise<{ out: T; statements: number }>;
}

class Rollback extends Error {}

export function describeConversationChangeContract(fx: ConversationChangeFixture): void {
  const { repo, uow } = fx;
  const userMsg = (content = 'hi'): NewMessage => ({ messageType: 'user_query', content, createdAt: new Date(), updatedAt: new Date() });
  const botMsg = (content = 'ok', over: Partial<NewMessage> = {}): NewMessage => ({
    messageType: 'bot_response',
    content,
    createdAt: new Date(),
    updatedAt: new Date(),
    ...over,
  });
  const open = (org: string, user: string, over: Partial<NewSession> = {}, first = userMsg()) =>
    repo.openSession(
      { orgId: org, userId: user, initiator: user, title: 'chat', lastActivityAt: Date.now(), status: 'Complete', sessionType: 'chat', ...over },
      first,
    );
  const asOrg = <T>(org: string, user: string, fn: () => Promise<T>): Promise<T> =>
    runWithOrgContext(makeOrgContext({ orgId: org, userId: user, kind: 'user', source: 'jwt' }), fn);
  const firstId = async (org: string, sessionId: string): Promise<string> => {
    const rows = await repo.listMessages(sessionId, { orgId: org });
    return rows[0]!.dto._id;
  };
  const versionOf = async (org: string, messageId: string): Promise<PartVersionDto | undefined> =>
    (await repo.currentPartVersions(org, [messageId]))[0];
  const kinds = async (org: string, sessionId: string): Promise<string[]> =>
    (await fx.changeRowsOf(org, sessionId)).map((c) => c.kind);
  /** A world: one chat with a question and an answer. */
  const chat = async (over: Partial<NewSession> = {}) => {
    const org = fx.newId(), user = fx.newId();
    const s = await open(org, user, over);
    const [answer] = await repo.appendMessages(s._id, org, [botMsg('the launch is on the 3rd')]);
    return { org, user, s, question: await firstId(org, s._id), answer: answer!._id };
  };

  describe('change rows and content revisions', () => {
    describe('a content revision moves on every write of a message’s text, and on nothing else', () => {
      it('a new message is at revision 0, and each regenerate moves it by one', async () => {
        const w = await chat();
        expect((await versionOf(w.org, w.answer))?.contentRev).to.equal(0);
        await repo.replaceMessage(w.answer, w.org, botMsg('the launch is on the 4th'));
        expect((await versionOf(w.org, w.answer))?.contentRev).to.equal(1);
        await repo.replaceMessage(w.answer, w.org, botMsg('the launch is on the 5th'));
        expect((await versionOf(w.org, w.answer))?.contentRev).to.equal(2);
        expect((await versionOf(w.org, w.question))?.contentRev).to.equal(0);
      });

      it('an edited question and a retired row move it; the retired row reads as removed', async () => {
        const w = await chat();
        await repo.updateUserQueryContent(w.question, w.org, w.s._id, 'when is the launch?');
        expect(await versionOf(w.org, w.question)).to.deep.include({ contentRev: 1, removed: false });
        expect(await repo.retireMessages(w.s._id, w.org, [w.answer], w.user)).to.equal(1);
        expect(await versionOf(w.org, w.answer)).to.deep.include({ contentRev: 1, removed: true });
      });

      it('writes that leave the text alone move neither the revision nor write a change row', async () => {
        const w = await chat();
        const other = await open(w.org, w.user, {}, { ...userMsg('with a file'), attachments: [{ recordId: 'up-1', recordName: 'f' }] } as NewMessage);
        const before = (await fx.changeRowsOf(w.org, w.s._id)).length;
        await repo.appendFeedback(w.answer, w.org, { isHelpful: true, feedbackProvider: w.user, source: 'user' } as never);
        await repo.markAnswerActed(w.answer, w.org);
        await repo.renameSession({ kind: 'chat' }, w.s._id, w.org, 'renamed');
        await repo.setTitle(w.s._id, 'titled');
        await repo.setHarnessFields(w.s._id, w.org, { harnessVersion: 'durable-v1' });
        await repo.setPinned(w.s._id, { orgId: w.org, userId: w.user }, true);
        await repo.recordRunState(w.s._id, { status: 'Complete', lastActivityAt: Date.now() } as never);
        expect(await repo.markAttachmentsRemoved(w.org, w.s._id, ['up-1'])).to.equal(1);
        expect((await fx.changeRowsOf(w.org, w.s._id)).length).to.equal(before);
        expect(await kinds(w.org, other._id)).to.deep.equal(['messages.added']);
        const [marked] = await repo.listMessages(other._id, { orgId: w.org });
        expect(marked!.dto.attachments![0], 'the attachment is marked removed').to.deep.include({ recordId: 'up-1', removed: true });
        expect((await versionOf(w.org, marked!.dto._id))?.contentRev, 'its message keeps its revision').to.equal(0);
        const [q, a] = await repo.currentPartVersions(w.org, [w.question, w.answer]);
        expect([q?.contentRev, a?.contentRev]).to.deep.equal([0, 0]);
      });
    });

    describe('each write of rows appends its change row, naming the rows', () => {
      it('opening a chat and appending to it', async () => {
        const w = await chat();
        const rows = await fx.changeRowsOf(w.org, w.s._id);
        expect(rows).to.deep.equal([
          { orgId: w.org, sessionId: w.s._id, kind: 'messages.added', messageIds: [w.question] },
          { orgId: w.org, sessionId: w.s._id, kind: 'messages.added', messageIds: [w.answer] },
        ]);
      });

      it('a regenerate, an edit, a retirement and a delete, in the order they were written', async () => {
        const w = await chat();
        const [extra] = await repo.appendMessages(w.s._id, w.org, [botMsg('more')]);
        await repo.replaceMessage(w.answer, w.org, botMsg('again'));
        await repo.updateUserQueryContent(w.question, w.org, w.s._id, 'edited');
        await repo.retireMessages(w.s._id, w.org, [w.answer], w.user);
        expect(await repo.deleteMessages([extra!._id], w.org)).to.equal(1);
        const rows = (await fx.changeRowsOf(w.org, w.s._id)).slice(2);
        expect(rows.map((r) => [r.kind, r.messageIds])).to.deep.equal([
          ['messages.added', [extra!._id]],
          ['messages.rewritten', [w.answer]],
          ['messages.rewritten', [w.question]],
          ['messages.removed', [w.answer]],
          ['messages.removed', [extra!._id]],
        ]);
        expect(await repo.currentPartVersions(w.org, [extra!._id])).to.deep.equal([]);
      });

      it('the same text written again is the same version: a regenerate or an edit with unchanged text keeps the revision', async () => {
        const w = await chat();
        const said = (await repo.listMessages(w.s._id, { orgId: w.org })).find((r) => r.dto._id === w.answer)!.dto.createdAt;
        await repo.replaceMessage(w.answer, w.org, botMsg('the launch is on the 3rd', { createdAt: new Date(said as Date) }));
        await repo.updateUserQueryContent(w.question, w.org, w.s._id, 'hi');
        const [q, a] = await repo.currentPartVersions(w.org, [w.question, w.answer]);
        expect([q?.contentRev, a?.contentRev]).to.deep.equal([0, 0]);
        expect(await kinds(w.org, w.s._id), 'no reader is told of unchanged text').to.deep.equal(['messages.added', 'messages.added']);
        await repo.updateUserQueryContent(w.question, w.org, w.s._id, 'hi again');
        expect((await versionOf(w.org, w.question))?.contentRev).to.equal(1);
        expect((await kinds(w.org, w.s._id)).slice(2)).to.deep.equal(['messages.rewritten']);
      });

      it('the same text said at a new time (a regenerated answer) keeps its revision but tells readers keyed by that time (review of #8109)', async () => {
        const w = await chat();
        await repo.replaceMessage(w.answer, w.org, botMsg('the launch is on the 3rd', { createdAt: new Date(Date.now() + 60_000) }));
        expect((await versionOf(w.org, w.answer))?.contentRev).to.equal(0);
        expect((await kinds(w.org, w.s._id)).slice(2)).to.deep.equal(['messages.rewritten']);
      });

      it("the same words asked by a chat's new owner tell its readers: the question is theirs now", async () => {
        const w = await chat();
        const heir = fx.newId();
        await repo.transferOwners(w.org, [w.s._id], w.user, heir);
        const before = (await kinds(w.org, w.s._id)).length;
        const edit = (userId: string) =>
          repo.updateUserQueryContent(w.question, w.org, w.s._id, 'hi', { attachments: [], putBy: userId }, undefined, { userId });
        await edit(heir);
        expect((await kinds(w.org, w.s._id)).slice(before)).to.deep.equal(['messages.rewritten']);
        expect((await fx.changeRowsOf(w.org, w.s._id)).at(-1)!.messageIds).to.deep.equal([w.question]);
        expect((await versionOf(w.org, w.question))?.contentRev, 'its words are as they were').to.equal(0);
        await edit(heir);
        expect((await kinds(w.org, w.s._id)).length, 'theirs already').to.equal(before + 1);
      });

      it('a question edit that differs only by U+0000 is the same text: no revision, no notice', async () => {
        const w = await chat();
        await repo.updateUserQueryContent(w.question, w.org, w.s._id, 'edited');
        const at = (await versionOf(w.org, w.question))?.contentRev;
        const notices = (await kinds(w.org, w.s._id)).length;
        expect(await repo.updateUserQueryContent(w.question, w.org, w.s._id, 'edi\u0000ted'), 'saved').to.not.equal(null);
        // Stored as each store keeps text: MongoDB as written, PostgreSQL without U+0000.
        const [saved] = (await repo.listMessages(w.s._id, { orgId: w.org })).map((r) => r.dto.content);
        expect(['edi\u0000ted', 'edited']).to.include(saved);
        expect((await versionOf(w.org, w.question))?.contentRev).to.equal(at);
        expect((await kinds(w.org, w.s._id)).length).to.equal(notices);
      });

      it('question text that reads like a field path is taken as written', async () => {
        const w = await chat();
        await repo.updateUserQueryContent(w.question, w.org, w.s._id, '$content');
        expect((await repo.listMessages(w.s._id, { orgId: w.org }))[0]!.dto.content, 'stored as written').to.equal('$content');
        expect((await versionOf(w.org, w.question))?.contentRev, 'new text').to.equal(1);
        expect((await kinds(w.org, w.s._id)).slice(2)).to.deep.equal(['messages.rewritten']);
        await repo.updateUserQueryContent(w.question, w.org, w.s._id, '$content');
        expect((await versionOf(w.org, w.question))?.contentRev, 'the same text again').to.equal(1);
        expect((await kinds(w.org, w.s._id)).slice(2)).to.deep.equal(['messages.rewritten']);
      });

      it("an id inside a part is the part's data: changing it alone is a new version", async () => {
        const w = await chat();
        const withRecord = (id: string) => botMsg('see the record', { parts: [{ type: 'result', resultView: { record: { _id: id, name: 'r' } } }] } as unknown as Partial<NewMessage>);
        await repo.replaceMessage(w.answer, w.org, withRecord('a'));
        const first = (await versionOf(w.org, w.answer))?.contentRev;
        await repo.replaceMessage(w.answer, w.org, withRecord('a'));
        expect((await versionOf(w.org, w.answer))?.contentRev, 'the same part again').to.equal(first);
        await repo.replaceMessage(w.answer, w.org, withRecord('b'));
        expect((await versionOf(w.org, w.answer))?.contentRev, 'only the nested id changed').to.equal((first ?? 0) + 1);
      });

      it('retiring a row whose text is already empty keeps its revision, and still reads as removed with its change row', async () => {
        const w = await chat();
        const [empty] = await repo.appendMessages(w.s._id, w.org, [botMsg('')]);
        expect(await repo.retireMessages(w.s._id, w.org, [empty!._id], w.user)).to.equal(1);
        expect(await versionOf(w.org, empty!._id)).to.deep.include({ contentRev: 0, removed: true });
        expect((await fx.changeRowsOf(w.org, w.s._id)).at(-1)).to.deep.include({ kind: 'messages.removed', messageIds: [empty!._id] });
      });

      it('a share adds the first reader, a second share replaces it, and an unshare clears it: each write answers and is stored', async () => {
        const w = await chat();
        const [bob, carol] = [fx.newId(), fx.newId()];
        const shared = await repo.setSharing({ kind: 'chat' }, w.s._id, { isShared: true, sharedWith: [{ userId: bob, accessLevel: 'read' }], orgId: w.org });
        expect(shared?.sharedWith?.map((m) => m.userId), 'first share').to.deep.equal([bob]);
        const moved = await repo.setSharing({ kind: 'chat' }, w.s._id, { isShared: true, sharedWith: [{ userId: carol, accessLevel: 'write' }], orgId: w.org });
        expect(moved?.sharedWith?.map((m) => m.userId), 'replaced').to.deep.equal([carol]);
        const cleared = await repo.setSharing({ kind: 'chat' }, w.s._id, { isShared: false, sharedWith: [], orgId: w.org, clearShareLink: true });
        expect(cleared, 'the unshare answers').to.not.equal(null);
        expect(cleared!.isShared).to.equal(false);
        expect(cleared!.sharedWith ?? []).to.deep.equal([]);
      });

      it('writes that change nothing a reader sees write no change row: a share as it was, a second erasure request', async () => {
        const w = await chat();
        const bob = fx.newId();
        const count = async () => (await fx.changeRowsOf(w.org, w.s._id)).length;
        const before = await count();
        await repo.setSharing({ kind: 'chat' }, w.s._id, { isShared: false, sharedWith: [], orgId: w.org });
        expect(await count(), 'unshared as it was').to.equal(before);
        await repo.setSharing({ kind: 'chat' }, w.s._id, { isShared: true, sharedWith: [{ userId: bob, accessLevel: 'read' }], orgId: w.org });
        expect(await count(), 'shared').to.equal(before + 1);
        await repo.setSharing({ kind: 'chat' }, w.s._id, { isShared: true, sharedWith: [{ userId: bob, accessLevel: 'read' }], orgId: w.org });
        expect(await count(), 'shared as it was').to.equal(before + 1);
        await repo.markDeletedForErasure(w.org, [w.s._id], Date.now());
        await repo.markDeletedForErasure(w.org, [w.s._id], Date.now());
        expect((await kinds(w.org, w.s._id)).filter((k) => k === 'session.deleted')).to.have.length(1);
      });

      it("a write of many conversations appends their change rows in a fixed number of statements, whatever their count", async () => {
        const statementsFor = async (n: number) => {
          const org = fx.newId(), user = fx.newId();
          const ids: string[] = [];
          for (let i = 0; i < n; i += 1) ids.push((await open(org, user))._id);
          const { out, statements } = await fx.countStatements(() => repo.softDeleteByOwner(org, user, Date.now()));
          expect(out).to.equal(n);
          for (const id of ids) expect(await kinds(org, id), id).to.include('session.deleted');
          return statements;
        };
        expect(await statementsFor(30)).to.equal(await statementsFor(2));
      });

      it('a write that matches nothing writes no change row', async () => {
        const w = await chat();
        const before = (await fx.changeRowsOf(w.org, w.s._id)).length;
        expect(await repo.replaceMessage(fx.newId(), w.org, botMsg('x'))).to.equal(null);
        expect(await repo.retireMessages(w.s._id, w.org, [fx.newId()])).to.equal(0);
        expect(await repo.deleteMessages([fx.newId()], w.org)).to.equal(0);
        await repo.retireMessages(w.s._id, w.org, [w.answer]);
        expect(await repo.retireMessages(w.s._id, w.org, [w.answer])).to.equal(0);
        expect((await fx.changeRowsOf(w.org, w.s._id)).length).to.equal(before + 1);
      });

      it("a durable run's rows", async () => {
        const w = await chat();
        const at = await repo.findHarnessSession(w.s._id, w.org);
        const stored = await uow.run(
          (tx) =>
            repo.appendDurableRows(
              { sessionId: w.s._id, orgId: w.org },
              [userMsg('q'), botMsg('a')],
              { accounted: { lastSeq: at!.nextSeq, ledger: null, rev: at!.session.rev ?? 0 }, ledgerAfter: () => ({ seq: 0, digest: '' }) },
              tx,
            ),
          { org: w.org, user: w.user },
        );
        expect(stored!.map((m) => m.content), 'the two rows asked for').to.deep.equal(['q', 'a']);
        const kept = new Set((await repo.listMessages(w.s._id, { orgId: w.org })).map((r) => r.dto._id));
        expect(stored!.every((m) => kept.has(m._id)), 'both stored').to.equal(true);
        const rows = await fx.changeRowsOf(w.org, w.s._id);
        expect(rows.filter((r) => r.kind === 'messages.added' && r.messageIds.some((id) => stored!.some((m) => m._id === id))), 'one notice names them').to.deep.equal([
          { orgId: w.org, sessionId: w.s._id, kind: 'messages.added', messageIds: stored!.map((m) => m._id) },
        ]);
      });

      it("a deleted record's redaction moves the revision of each row it rewrites", async () => {
        const org = fx.newId(), user = fx.newId();
        const s = await open(org, user);
        const parts = [
          { type: 'tool_call', toolCallId: 't1', toolName: 'search', status: 'completed', resultPreview: 'secret' },
          { type: 'text', content: 'answer', isFinal: true },
        ];
        const [reader, untouched] = await repo.appendMessages(s._id, org, [
          botMsg('read it', { parts, sourcesRead: { recordIds: ['gone'], complete: true } } as Partial<NewMessage>),
          botMsg('read another', { parts, sourcesRead: { recordIds: ['kept'], complete: true } } as Partial<NewMessage>),
        ]);
        expect((await repo.redactRecordText(org, ['gone'])).messages).to.equal(1);
        expect((await versionOf(org, reader!._id))?.contentRev).to.equal(1);
        expect((await versionOf(org, untouched!._id))?.contentRev).to.equal(0);
        expect((await fx.changeRowsOf(org, s._id)).at(-1)).to.deep.include({ kind: 'messages.rewritten', messageIds: [reader!._id] });
      });
    });

    describe('each change of who can read a conversation, or of whether it exists, appends its change row', () => {
      it('sharing, moving into a project, opening it to the project, unlinking, handing over and deleting', async () => {
        const w = await chat();
        const [bob, carol] = [fx.newId(), fx.newId()].sort();
        const project = fx.newId(), heir = fx.newId();
        const read = async () => (await versionOf(w.org, w.answer))!.session;
        const alone = (owner: string) => ({ owner, shareUsers: [], shareTeams: [] });
        expect(await read()).to.deep.equal({
          live: true,
          temporary: false,
          memoryOn: true,
          ownerId: w.user,
          agentKey: null,
          projectId: null,
          audience: alone(w.user),
        });

        await asOrg(w.org, w.user, () => repo.setProjectLink({ kind: 'chat' }, w.s._id, { projectId: project, projectVisibility: 'private' }));
        // In a project but private to its owner: no project in its audience.
        expect(await read()).to.deep.include({ projectId: project, audience: alone(w.user) });
        await asOrg(w.org, w.user, () => repo.setProjectVisibility({ kind: 'chat' }, w.s._id, 'project'));
        expect(await read()).to.deep.include({ projectId: project, audience: { ...alone(w.user), openProject: project } });
        await repo.setSharing({ kind: 'chat' }, w.s._id, {
          isShared: true,
          sharedWith: [{ userId: carol!, accessLevel: 'write' }, { userId: bob!, accessLevel: 'read' }],
          orgId: w.org,
        });
        expect((await read()).audience).to.deep.equal({ owner: w.user, shareUsers: [bob, carol], shareTeams: [], openProject: project });
        await repo.setSharing({ kind: 'chat' }, w.s._id, { isShared: false, sharedWith: [], orgId: w.org });
        expect((await read()).audience).to.deep.equal({ ...alone(w.user), openProject: project });
        await repo.unlinkFromProject(w.org, w.s._id, project);
        expect(await read()).to.deep.include({ projectId: null, audience: alone(w.user) });
        expect(await repo.transferOwners(w.org, [w.s._id], w.user, heir)).to.deep.equal([w.s._id]);
        expect(await read()).to.deep.include({ ownerId: heir, audience: alone(heir) });
        await repo.softDeleteByOwner(w.org, heir, Date.now());
        expect(await read()).to.deep.include({ live: false });

        expect((await kinds(w.org, w.s._id)).slice(2)).to.deep.equal([
          'session.project',
          'session.visibility',
          'session.sharing',
          'session.sharing',
          'session.project',
          'session.owner',
          'session.deleted',
        ]);
      });

      it('an agent chat moved out of its project: one row when it moves, none when there is nothing to move', async () => {
        const project = fx.newId();
        const w = await chat({ sessionType: 'agent', agentKey: 'agent-out', conversationSource: 'agent_chat', projectId: project, projectVisibility: 'project' });
        const before = await kinds(w.org, w.s._id);
        const move = (org = w.org) => repo.moveAgentSessionOutOfProject({ orgId: org, id: w.s._id, projectId: project }, {});
        expect(await move(fx.newId()), 'another org').to.equal(false);
        expect(await kinds(w.org, w.s._id)).to.deep.equal(before);
        expect(await move()).to.equal(true);
        expect((await fx.changeRowsOf(w.org, w.s._id)).at(-1)).to.deep.equal({
          orgId: w.org,
          sessionId: w.s._id,
          kind: 'session.project',
          messageIds: [],
        });
        expect((await versionOf(w.org, w.answer))!.session).to.deep.include({ projectId: null, agentKey: 'agent-out' });
        expect(await move(), 'already out').to.equal(false);
        expect(await kinds(w.org, w.s._id)).to.deep.equal([...before, 'session.project']);
      });

      it('every way a conversation is deleted, discarded, expired or erased', async () => {
        const deleted = async (remove: (w: Awaited<ReturnType<typeof chat>>) => Promise<unknown>, over: Partial<NewSession> = {}) => {
          const w = await chat(over);
          await remove(w);
          expect((await fx.changeRowsOf(w.org, w.s._id)).at(-1), String(remove)).to.deep.equal({
            orgId: w.org,
            sessionId: w.s._id,
            kind: 'session.deleted',
            messageIds: [],
          });
          return w;
        };
        const soft = await deleted((w) => repo.softDelete(w.s._id, { orgId: w.org, userId: w.user }));
        expect((await versionOf(soft.org, soft.answer))?.session.live).to.equal(false);
        await deleted((w) => repo.softDeleteGranted(w.s._id, w.org, w.user, {}));
        await deleted((w) => repo.markDeletedForErasure(w.org, [w.s._id], Date.now()));
        await deleted((w) => repo.expireIdleSession(w.org, w.s._id, Date.now() + 60_000, Date.now()));
        await deleted((w) => repo.markEphemeral(w.org, w.s._id, w.user));
        await deleted((w) => repo.softDeleteAgent(w.s._id, w.org, w.user, 'agent-1'), { sessionType: 'agent', agentKey: 'agent-1' });
        await deleted((w) => repo.softDeleteByAgent(w.org, 'agent-2', w.user), { sessionType: 'agent', agentKey: 'agent-2' });
        await deleted((w) => repo.softDeleteByProject(w.org, w.s.projectId!, w.user), { projectId: fx.newId(), projectVisibility: 'private' });
        await deleted((w) => repo.softDeleteProjectSessions(w.org, w.s.projectId!, w.user), { projectId: fx.newId(), projectVisibility: 'project' });
        const gone = await deleted((w) => repo.discardSession(w.s._id, w.org));
        expect(await repo.currentPartVersions(gone.org, [gone.question, gone.answer])).to.deep.equal([]);
        const temporary = await deleted((w) => repo.hardDeleteTemporary(w.s._id, { orgId: w.org, userId: w.user }), { isTemporary: true });
        expect(await repo.currentPartVersions(temporary.org, [temporary.answer])).to.deep.equal([]);
      });

      it("the conversation's memory switch: on by default, turned off and on by its owner only, each change with its row", async () => {
        const w = await chat();
        const memoryOn = async () => (await versionOf(w.org, w.answer))!.session.memoryOn;
        const rows = async () => (await kinds(w.org, w.s._id)).filter((k) => k === 'session.memory').length;
        expect(await memoryOn()).to.equal(true);
        expect(await repo.setMemoryOn(w.s._id, { orgId: w.org, userId: fx.newId() }, false), 'not the owner').to.equal(false);
        expect(await memoryOn()).to.equal(true);
        expect(await repo.setMemoryOn(w.s._id, { orgId: w.org, userId: w.user }, false)).to.equal(true);
        expect(await memoryOn()).to.equal(false);
        // Already off: nothing changed, no row.
        expect(await repo.setMemoryOn(w.s._id, { orgId: w.org, userId: w.user }, false)).to.equal(true);
        expect(await rows()).to.equal(1);
        expect((await repo.findHarnessSession(w.s._id, w.org))?.memoryOff).to.equal(true);
        expect(await repo.setMemoryOn(w.s._id, { orgId: w.org, userId: w.user }, true)).to.equal(true);
        expect(await memoryOn()).to.equal(true);
        expect(await rows()).to.equal(2);
        expect(await repo.findHarnessSession(w.s._id, w.org)).to.not.have.property('memoryOff');
        expect(await repo.setMemoryOn(fx.newId(), { orgId: w.org, userId: w.user }, false), 'no such conversation').to.equal(false);
        expect(await repo.setMemoryOn('not-an-id', { orgId: w.org, userId: w.user }, false)).to.equal(false);
      });

      it('the switch stays as set through a move between projects, and a conversation created off (a copy of one) is off', async () => {
        const w = await chat();
        await repo.setMemoryOn(w.s._id, { orgId: w.org, userId: w.user }, false);
        await asOrg(w.org, w.user, () => repo.setProjectLink({ kind: 'chat' }, w.s._id, { projectId: fx.newId(), projectVisibility: 'project' }));
        await asOrg(w.org, w.user, () => repo.setProjectLink({ kind: 'chat' }, w.s._id, { projectId: fx.newId(), projectVisibility: 'private' }));
        expect((await versionOf(w.org, w.answer))?.session.memoryOn).to.equal(false);
        const copy = await chat({ memoryOn: false });
        expect((await versionOf(copy.org, copy.answer))?.session.memoryOn).to.equal(false);
        expect(copy.s).to.not.have.property('memoryOn');
      });

      it('every path that copies a conversation carries its memory switch: a copy, a Compare branch, a classic fork', async () => {
        for (const off of [true, false]) {
          const w = await chat();
          if (off) await repo.setMemoryOn(w.s._id, { orgId: w.org, userId: w.user }, false);
          const [second] = await repo.appendMessages(w.s._id, w.org, [userMsg('a second question')]);
          const source = (await repo.findHarnessSession(w.s._id, w.org))!.session;
          const copy = await repo.createSession({
            orgId: w.org,
            userId: w.user,
            initiator: w.user,
            title: 'copy',
            lastActivityAt: Date.now(),
            status: 'Complete',
            sessionType: 'chat',
            copyOf: w.s._id,
          });
          await repo.appendMessages(copy._id, w.org, [userMsg('copied')]);
          const copies: Record<string, string> = {
            'createSession({ copyOf })': copy._id,
            'Compare branch': (
              await createCompareBranch(source, { _id: second!._id, seq: second!.seq as number }, w.user, w.org, undefined, repo)
            ).conversation._id,
            ...(fx.classicFork ? { 'classic fork': await fx.classicFork(w.s._id, w.org, w.user, w.answer) } : {}),
          };
          for (const [path, id] of Object.entries(copies)) {
            expect(id, `${path} is a new conversation`).to.not.equal(w.s._id);
            const rows = (await repo.listMessages(id, { orgId: w.org })).map((r) => r.dto._id);
            expect(rows, path).to.not.be.empty;
            const read = await repo.currentPartVersions(w.org, rows);
            expect(read.map((v) => v.session.memoryOn), `${path} of a conversation with memory ${off ? 'off' : 'on'}`).to.deep.equal(rows.map(() => !off));
          }
        }
      });

      it("a copy whose source cannot be read (another org's, gone, deleted, a malformed id) is refused, and nothing is written", async () => {
        const theirs = await chat();
        const w = await chat();
        // The org's own conversation, deleted while a fork of it was being prepared.
        const deleted = await repo.createSession({
          orgId: w.org, userId: w.user, initiator: w.user, title: 'deleted', lastActivityAt: Date.now(), status: 'Complete', sessionType: 'chat',
        });
        await repo.softDelete(deleted._id, { orgId: w.org, userId: w.user });
        // Whatever the copy's own switch: a copy kept out of memory still names a source that must be readable.
        for (const [copyOf, memoryOn] of [theirs.s._id, fx.newId(), deleted._id, 'not-an-id'].flatMap((c) => [[c, undefined], [c, false]] as const)) {
          const id = fx.newId();
          let refused: unknown;
          try {
            await repo.createSession({
              id,
              orgId: w.org,
              userId: w.user,
              initiator: w.user,
              title: 'copy',
              lastActivityAt: Date.now(),
              status: 'Complete',
              sessionType: 'chat',
              copyOf,
              ...(memoryOn === false && { memoryOn }),
            });
          } catch (e) {
            refused = e;
          }
          expect(refused, copyOf).to.be.instanceOf(Error);
          expect((refused as Error).message, copyOf).to.match(/not found/i);
          expect(await repo.findHarnessSession(id, w.org), copyOf).to.equal(null);
        }
      });

      it("a conversation named by an id in either case has one stream: its change rows carry the id as stored", async () => {
        const w = await chat();
        expect(await repo.setMemoryOn(w.s._id.toUpperCase(), { orgId: w.org, userId: w.user }, false)).to.equal(true);
        expect(await repo.setMemoryOn(w.s._id, { orgId: w.org, userId: w.user }, true)).to.equal(true);
        const memory = (await fx.changeRowsOf(w.org, w.s._id)).filter((c) => c.kind === 'session.memory');
        expect(memory.map((c) => c.sessionId)).to.deep.equal([w.s._id, w.s._id]);
      });

      it('a deleted conversation\'s switch is not changed', async () => {
        const w = await chat();
        await repo.softDelete(w.s._id, { orgId: w.org, userId: w.user });
        expect(await repo.setMemoryOn(w.s._id, { orgId: w.org, userId: w.user }, false)).to.equal(false);
      });

      it('a temporary chat reads as temporary, and an agent chat names its agent', async () => {
        const t = await chat({ isTemporary: true });
        expect((await versionOf(t.org, t.answer))?.session).to.deep.include({ temporary: true });
        const a = await chat({ sessionType: 'agent', agentKey: 'agent-9' });
        expect((await versionOf(a.org, a.answer))?.session).to.deep.include({ agentKey: 'agent-9' });
      });
    });

    describe('under concurrency, and who may turn the switch (QA r1 probes)', () => {
      it('concurrent regenerates: the revision counts the committed rewrites, one change row each', async () => {
        const w = await chat();
        const rewritten = async () => (await kinds(w.org, w.s._id)).filter((k) => k === 'messages.rewritten').length;
        const settled = await Promise.allSettled(
          Array.from({ length: 6 }, (_, i) => repo.replaceMessage(w.answer, w.org, botMsg(`version ${String(i)}`))),
        );
        const committed = settled.filter((r) => r.status === 'fulfilled' && r.value !== null).length;
        expect(committed).to.be.greaterThan(0);
        expect((await versionOf(w.org, w.answer))?.contentRev).to.equal(committed);
        expect(await rewritten()).to.equal(committed);
      });

      it('concurrent appends to one conversation: each commits with its own change row', async () => {
        const w = await chat();
        const before = (await fx.changeRowsOf(w.org, w.s._id)).length;
        const settled = await Promise.allSettled(
          Array.from({ length: 8 }, (_, i) => repo.appendMessages(w.s._id, w.org, [botMsg(`row ${String(i)}`)])),
        );
        expect(settled.filter((r) => r.status === 'rejected')).to.deep.equal([]);
        const ids = settled.flatMap((r) => (r.status === 'fulfilled' ? r.value.map((m) => m._id) : []));
        expect(new Set(ids).size, 'eight distinct rows').to.equal(8);
        const stored = new Set((await repo.listMessages(w.s._id, { orgId: w.org })).map((r) => r.dto._id));
        expect(ids.every((id) => stored.has(id)), 'each one stored').to.equal(true);
        const added = (await fx.changeRowsOf(w.org, w.s._id)).slice(before);
        expect(added.every((c) => c.kind === 'messages.added')).to.equal(true);
        // One notice per append, each naming its own row, in whatever order the writes committed.
        expect(added.map((c) => c.messageIds.length), 'one row per notice').to.deep.equal(ids.map(() => 1));
        expect(added.map((c) => c.messageIds[0]).sort()).to.deep.equal([...ids].sort());
      });

      it('the switch is stored only when off, and absent or NULL reads as on', async () => {
        const w = await chat();
        expect(await fx.rawMemoryOn(w.s._id)).to.equal(null);
        await repo.setMemoryOn(w.s._id, { orgId: w.org, userId: w.user }, false);
        expect(await fx.rawMemoryOn(w.s._id)).to.equal(false);
        await repo.setMemoryOn(w.s._id, { orgId: w.org, userId: w.user }, true);
        expect(await fx.rawMemoryOn(w.s._id)).to.equal(null);
      });

      it('a share member, the owner acting in another org, and a former owner cannot turn the switch; the new owner can', async () => {
        const w = await chat();
        const bob = fx.newId(), heir = fx.newId();
        await repo.setSharing({ kind: 'chat' }, w.s._id, { isShared: true, sharedWith: [{ userId: bob, accessLevel: 'write' }], orgId: w.org });
        const memoryNotices = async () => (await kinds(w.org, w.s._id)).filter((k) => k === 'session.memory').length;
        const stillOn = async (who: string) => {
          expect((await versionOf(w.org, w.answer))?.session.memoryOn, `${who}: still on`).to.equal(true);
          expect(await memoryNotices(), `${who}: no notice`).to.equal(0);
        };
        expect(await repo.setMemoryOn(w.s._id, { orgId: w.org, userId: bob }, false), 'a member who may write').to.equal(false);
        await stillOn('a member');
        expect(await repo.setMemoryOn(w.s._id, { orgId: fx.newId(), userId: w.user }, false), 'another org').to.equal(false);
        await stillOn('another org');
        expect(await repo.transferOwners(w.org, [w.s._id], w.user, heir)).to.deep.equal([w.s._id]);
        expect(await repo.setMemoryOn(w.s._id, { orgId: w.org, userId: w.user }, false), 'the former owner').to.equal(false);
        await stillOn('the former owner');
        expect(await repo.setMemoryOn(w.s._id, { orgId: w.org, userId: heir }, false)).to.equal(true);
        expect((await versionOf(w.org, w.answer))?.session.memoryOn).to.equal(false);
      });

      it('a switch whose change row cannot be written is not changed (transactional stores); on standalone the write stands and the call goes on', async () => {
        const w = await chat();
        const memoryRows = async () => (await kinds(w.org, w.s._id)).filter((k) => k === 'session.memory').length;
        const restore = fx.breakChangeRows();
        const outcome = await repo
          .setMemoryOn(w.s._id, { orgId: w.org, userId: w.user }, false)
          .then((value) => ({ value }), (error: unknown) => ({ error }))
          .finally(restore);
        // A standalone server has no transaction to take the write back: the write stands, the caller is told it did
        // (so the work after it, cleanup or an erasure request, is not lost), and the reconciliation repairs the row.
        if (fx.transactional) expect((outcome as { error?: Error }).error?.message).to.equal('the outbox is down');
        else expect(outcome).to.deep.equal({ value: true });
        expect((await versionOf(w.org, w.answer))?.session.memoryOn).to.equal(fx.transactional);
        expect(await memoryRows(), 'no notice either way').to.equal(0);
      });
    });

    describe('the change row commits or rolls back with its write', () => {
      it('a unit of work that fails after the write leaves neither the rows nor their change row', async function () {
        const w = await chat();
        const before = await fx.changeRowsOf(w.org, w.s._id);
        let failed = false;
        try {
          await uow.run(
            async (tx) => {
              await repo.appendMessages(w.s._id, w.org, [botMsg('never kept')], tx);
              await repo.replaceMessage(w.answer, w.org, botMsg('never kept either'), tx);
              throw new Rollback();
            },
            { org: w.org, user: w.user },
          );
        } catch (e) {
          failed = e instanceof Rollback;
        }
        expect(failed).to.equal(true);
        const contents = (await repo.listMessages(w.s._id, { orgId: w.org })).map((r) => r.dto.content);
        if (fx.transactional) {
          expect(contents).to.deep.equal(['hi', 'the launch is on the 3rd']);
          expect(await fx.changeRowsOf(w.org, w.s._id)).to.deep.equal(before);
          expect((await versionOf(w.org, w.answer))?.contentRev).to.equal(0);
        } else {
          // No transactions on a standalone server: each write and its change row stand alone, as every write there does.
          expect(contents).to.include('never kept');
          expect((await fx.changeRowsOf(w.org, w.s._id)).length).to.equal(before.length + 2);
        }
      });

      it('a change row that cannot be written takes its write with it (on standalone the write stands and the call goes on)', async () => {
        const w = await chat();
        const before = await fx.changeRowsOf(w.org, w.s._id);
        const restore = fx.breakChangeRows();
        const outcome = await repo
          .appendMessages(w.s._id, w.org, [botMsg('without a change row')])
          .then((value) => ({ value }), (error: unknown) => ({ error }))
          .finally(restore);
        const stored = (await repo.listMessages(w.s._id, { orgId: w.org })).map((r) => r.dto);
        expect(await fx.changeRowsOf(w.org, w.s._id)).to.deep.equal(before);
        // A standalone server has no transaction to take the write back: the reconciliation repairs that window.
        if (fx.transactional) {
          expect((outcome as { error?: Error }).error?.message, 'refused by the outbox').to.equal('the outbox is down');
          expect(stored.map((m) => m.content)).to.not.include('without a change row');
        } else {
          const kept = stored.find((m) => m.content === 'without a change row');
          expect(kept, 'stored').to.not.equal(undefined);
          expect(((outcome as { value?: Array<{ _id: string }> }).value ?? []).map((m) => m._id), 'the stored row is what it answers').to.deep.equal([kept!._id]);
        }
      });
    });

    describe('currentSessionStates', () => {
      it("is the state currentPartVersions gives, the edition's teams included, and stands with no live message", async () => {
        const w = await chat();
        const [person, team] = [fx.newId(), `team-${fx.newId()}`];
        await fx.shareAsEdition(w.org, w.s._id, { userId: person, teamId: team });
        const { session } = (await versionOf(w.org, w.answer))!;
        const row = (await repo.findHarnessSession(w.s._id, w.org))!;
        expect(await repo.currentSessionStates(w.org, [w.s._id, w.s._id])).to.deep.equal([
          { sessionId: w.s._id, ...session, projectVisibility: null, rev: row.session.rev ?? 0, sessionType: 'chat' },
        ]);
        const project = fx.newId();
        await asOrg(w.org, w.user, () => repo.setProjectLink({ kind: 'chat' }, w.s._id, { projectId: project, projectVisibility: 'project' }));
        const [linked] = await repo.currentSessionStates(w.org, [w.s._id]);
        expect(linked).to.deep.include({ projectId: project, projectVisibility: 'project', rev: (await repo.findHarnessSession(w.s._id, w.org))!.session.rev });
        await repo.retireMessages(w.s._id, w.org, [w.question, w.answer], w.user);
        expect((await repo.currentSessionStates(w.org, [w.s._id]))[0]?.audience.shareTeams).to.deep.equal([team]);
      });

      it("answers the org's conversations only, and leaves out unknown and malformed ids", async () => {
        const a = await chat(), b = await chat();
        const got = await repo.currentSessionStates(a.org, [a.s._id, b.s._id, fx.newId(), 'not-an-id']);
        expect(got.map((g) => g.sessionId)).to.deep.equal([a.s._id]);
        expect(await repo.currentSessionStates(a.org, [])).to.deep.equal([]);
      });
    });

    describe('currentPartVersions', () => {
      it("an edition's shares, people and teams, are in the audience: the read goes through the share seams", async () => {
        const w = await chat();
        const [person, team] = [fx.newId(), `team-${fx.newId()}`];
        await fx.shareAsEdition(w.org, w.s._id, { userId: person, teamId: team });
        expect((await versionOf(w.org, w.answer))?.session.audience).to.deep.equal({
          owner: w.user,
          shareUsers: [person],
          shareTeams: [team],
        });
      });

      it('share rows a chat keeps while not shared are no readers; archiving ends the project, and an agent chat\'s shares, with a change row', async () => {
        for (const agent of [false, true]) {
          const w = await chat(agent ? { sessionType: 'agent', agentKey: 'ag' } : {});
          const scope = agent ? ({ kind: 'agent', agentKey: 'ag' } as const) : ({ kind: 'chat' } as const);
          const bob = fx.newId(), project = fx.newId();
          await asOrg(w.org, w.user, () => repo.setProjectLink(scope, w.s._id, { projectId: project, projectVisibility: 'project' }));
          const rows = [{ userId: bob, accessLevel: 'read' as const }];
          await repo.setSharing(scope, w.s._id, { isShared: true, sharedWith: rows, orgId: w.org });
          const audience = async () => (await versionOf(w.org, w.answer))?.session.audience;
          expect(await audience(), String(agent)).to.deep.equal({ owner: w.user, shareUsers: [bob], shareTeams: [], openProject: project });
          // Unshared, the row stays (the chat can be shared again with the same people) but gives no access.
          await repo.setSharing(scope, w.s._id, { isShared: false, sharedWith: rows, orgId: w.org });
          expect(await audience(), String(agent)).to.deep.equal({ owner: w.user, shareUsers: [], shareTeams: [], openProject: project });
          await repo.setSharing(scope, w.s._id, { isShared: true, sharedWith: rows, orgId: w.org });
          const before = (await fx.changeRowsOf(w.org, w.s._id)).length;
          await asOrg(w.org, w.user, () => repo.setArchived(scope, w.s._id, w.org, { by: w.user }));
          // Archived: out of its project; an agent chat also out of reach of the people it was shared with.
          expect(await audience(), String(agent)).to.deep.equal({ owner: w.user, shareUsers: agent ? [] : [bob], shareTeams: [] });
          expect((await fx.changeRowsOf(w.org, w.s._id)).slice(before).map((c) => c.kind)).to.deep.equal(['session.visibility']);
          await asOrg(w.org, w.user, () => repo.setArchived(scope, w.s._id, w.org, null));
          expect(await audience(), String(agent)).to.deep.equal({ owner: w.user, shareUsers: [bob], shareTeams: [], openProject: project });
          expect((await fx.changeRowsOf(w.org, w.s._id)).slice(before).map((c) => c.kind)).to.deep.equal(['session.visibility', 'session.visibility']);
        }
      });

      it('T-3c: a share or a move that lands while the read is under way is seen in its newer state', async () => {
        const w = await chat();
        const bob = fx.newId(), project = fx.newId();
        const read = await fx.betweenReads(
          () => repo.currentPartVersions(w.org, [w.question, w.answer]),
          async () => {
            await repo.setSharing({ kind: 'chat' }, w.s._id, { isShared: true, sharedWith: [{ userId: bob, accessLevel: 'read' }], orgId: w.org });
            await asOrg(w.org, w.user, () => repo.setProjectLink({ kind: 'chat' }, w.s._id, { projectId: project, projectVisibility: 'project' }));
          },
        );
        expect(read.map((v) => v.messageId).sort()).to.deep.equal([w.question, w.answer].sort());
        for (const v of read) {
          expect(v.session.projectId).to.equal(project);
          expect(v.session.audience).to.deep.equal({ owner: w.user, shareUsers: [bob], shareTeams: [], openProject: project });
        }
      });

      it('an owner hand-over that lands while the read is under way pairs the new owner with the author it recorded', async () => {
        const w = await chat();
        const heir = fx.newId();
        const read = await fx.betweenReads(
          () => repo.currentPartVersions(w.org, [w.question, w.answer]),
          async () => {
            expect(await repo.transferOwners(w.org, [w.s._id], w.user, heir)).to.deep.equal([w.s._id]);
          },
        );
        expect(read).to.have.length(2);
        for (const v of read) {
          // A row naming no author is registered under the owner beside it unless it carries the recorded one.
          expect(v.session.ownerId, v.messageType).to.equal(heir);
          expect((v.metadata as Record<string, unknown> | undefined)?.partAuthorId, v.messageType).to.equal(w.user);
        }
      });

      it("answers the org's messages only, and leaves out unknown and malformed ids", async () => {
        const a = await chat(), b = await chat();
        const got = await repo.currentPartVersions(a.org, [a.question, a.answer, b.answer, fx.newId(), 'not-an-id', a.answer]);
        expect(got.map((v) => v.messageId).sort()).to.deep.equal([a.question, a.answer].sort());
        expect(got.every((v) => v.sessionId === a.s._id)).to.equal(true);
        expect(await repo.currentPartVersions(a.org, [])).to.deep.equal([]);
      });

      it('reads many messages of many conversations in as many statements as one', async () => {
        const org = fx.newId(), user = fx.newId();
        const ids: string[] = [];
        for (let i = 0; i < 5; i += 1) {
          const s = await open(org, user);
          const rows = await repo.appendMessages(s._id, org, Array.from({ length: 40 }, (_, n) => botMsg(`answer ${String(n)}`)));
          ids.push(...rows.map((r) => r._id));
        }
        const one = await fx.countStatements(() => repo.currentPartVersions(org, ids.slice(0, 1)));
        const all = await fx.countStatements(() => repo.currentPartVersions(org, ids));
        expect(one.out).to.have.length(1);
        expect(all.out).to.have.length(200);
        expect(all.statements).to.equal(one.statements);
      });

      it('sees a change at once: it reads the store, not the change rows', async () => {
        const w = await chat();
        await repo.softDelete(w.s._id, { orgId: w.org, userId: w.user });
        expect((await versionOf(w.org, w.answer))?.session.live).to.equal(false);
      });
    });

    describe("an answer's label and its memory mark (memory v2, answer passages)", () => {
      const label = { complete: true, sources: [], integrity: 'first_party' as const };
      const answered = async () => {
        const w = await chat();
        const runId = `run-${fx.newId()}`;
        const [answer] = await repo.appendMessages(w.s._id, w.org, [botMsg('the venue is by the lake', { runId, label } as never)]);
        return { ...w, runId, answer: answer!._id };
      };

      it('the current version carries the stored label; a row with none carries none', async () => {
        const w = await answered();
        expect((await versionOf(w.org, w.answer))?.label).to.deep.equal(label);
        expect(await versionOf(w.org, w.question)).to.not.have.property('label');
        expect(await versionOf(w.org, w.question)).to.not.have.property('memoryServable');
      });

      it("marks the run's live answer at its revision and question, writing no change row", async () => {
        const w = await answered();
        const before = await kinds(w.org, w.s._id);
        const history = { rows: 1, live: 1, revs: 0 };
        expect(await repo.markAnswerServable(w.org, w.s._id, w.runId, { messageId: w.question, contentRev: 0 }, { messageId: w.answer, history })).to.equal(true);
        expect((await versionOf(w.org, w.answer))?.memoryServable).to.deep.equal({
          v: 2,
          contentRev: 0,
          question: { messageId: w.question, contentRev: 0 },
          history,
        });
        expect((await versionOf(w.org, w.answer))?.contentRev).to.equal(0);
        expect(await kinds(w.org, w.s._id)).to.deep.equal(before);
      });

      it('a mark never names words the row does not hold: a regenerate leaves it naming the older revision or gone', async () => {
        const w = await answered();
        await repo.markAnswerServable(w.org, w.s._id, w.runId, { messageId: w.question, contentRev: 0 }, { messageId: w.answer, history: { rows: 1, live: 1, revs: 0 } });
        await repo.replaceMessage(w.answer, w.org, botMsg('the venue is in town', { runId: w.runId } as never));
        const now = await versionOf(w.org, w.answer);
        expect(now?.contentRev).to.equal(1);
        const mark = now?.memoryServable as { contentRev?: number } | undefined;
        expect(mark === undefined || mark.contentRev === 0).to.equal(true);
      });

      it('no live answer of the run, another run, another row\'s id or a retired answer: nothing is marked', async () => {
        const w = await answered();
        const q = { messageId: w.question, contentRev: 0 };
        const a = { messageId: w.answer, history: { rows: 1, live: 1, revs: 0 } };
        expect(await repo.markAnswerServable(w.org, w.s._id, 'run-other', q, a)).to.equal(false);
        expect(await repo.markAnswerServable(w.org, w.s._id, w.runId, q, { ...a, messageId: w.question })).to.equal(false);
        await repo.retireMessages(w.s._id, w.org, [w.answer], w.user);
        expect(await repo.markAnswerServable(w.org, w.s._id, w.runId, q, a)).to.equal(false);
        expect(await versionOf(w.org, w.answer)).to.not.have.property('memoryServable');
      });
    });
  });
}
