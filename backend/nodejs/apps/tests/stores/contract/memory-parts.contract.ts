/**
 * MEM-V2 V1.1 PR 3: the parts registry fed from a real ConversationRepository, on every store (T-13f, T-3, T-3b's
 * reconciliation case, T-24's registration half, and a revision reused at the same number).
 *
 * The change consumer is driven by hand: `sync` is what it runs for one change row, and leaving it out is "the consumer
 * is stopped". The registry never holds scope: a move, a link or an unlink re-keys nothing, a fork of the same words adds
 * a holder to the same content, and the batched read of the conversation store is right whether or not anything ran.
 */
import { expect } from 'chai';
import type {
  ConversationRepository,
  NewMessage,
  NewSession,
} from '../../../src/libs/repositories/conversation';
import { makeOrgContext, runWithOrgContext } from '../../../src/libs/context/orgContext';
import type { PartChangeMarks, PartRegistry } from '../../../src/modules/agent-harness/ports/part-registry';
import type { MemoryIndexFeed } from '../../../src/modules/agent-harness/ports/memory-index-feed';
import type { OutboxRepository } from '../../../src/libs/repositories/outbox/types';
import type { Tx } from '../../../src/libs/repositories/uow';
import { MemoryIndexMarks } from '../../../src/modules/agent-harness/application/memory-index/memory-index-marks';
import { PartIngestion } from '../../../src/modules/agent-harness/application/memory-parts/part-ingestion';
import { PartReconciler } from '../../../src/modules/agent-harness/application/memory-parts/part-reconciler';
import { contentHashOf, partitionKeyOf, partVersionIdOf } from '../../../src/modules/agent-harness/domain/memory-parts';
import { setConversationRepository } from '../../../src/libs/repositories/conversation';
import { labelContentHash } from '../../../src/modules/enterprise_search/services/conversation/privacy/label';
import { configureVisibility, resetVisibility } from '../../../src/modules/enterprise_search/services/conversation/privacy/visibility';
import { copySessionUpToMessage, createCompareBranch } from '../../../src/modules/enterprise_search/utils/fork-conversation';

export interface MemoryPartsFixture {
  repo: ConversationRepository;
  registry: PartRegistry;
  /** The document store, as `DOC_STORE` names it: the fork route's harness stores are picked by it. */
  docStore: 'mongo' | 'postgres';
  newId(): string;
  /**
   * Rewrites a message's text past the repository, as code rolled back to before content revisions did on MongoDB:
   * no revision bump and no change row, so (id, revision) names two texts.
   */
  rewriteLikeOldCode(orgId: string, messageId: string, text: string): Promise<void>;
  /** The same for a message's `parts` alone: its text and so its content key stay, its content hash changes. */
  rewritePartsLikeOldCode(orgId: string, messageId: string, parts: unknown[]): Promise<void>;
  /** Deletes a holder row behind the registry's back: what a write interrupted after its holder step leaves. */
  dropHolderRow(orgId: string, sessionId: string, messageId: string): Promise<void>;
  /** Deletes a content row behind the registry's back (a store without a foreign key: MongoDB). */
  dropContentRow?(orgId: string, contentKey: string): Promise<void>;
  /** Whether the store runs without transactions (a standalone MongoDB). */
  standalone?(): boolean;
  /** The store's registry with these marks, its memory index feed and its outbox (durable index marks, ADR-MEM-06). */
  marking: {
    registry(marks: PartChangeMarks<Tx>): PartRegistry;
    feed: MemoryIndexFeed<Tx>;
    outbox: Pick<OutboxRepository, 'append'>;
    /** The projector wake-ups stored for a partition (the outbox rows keyed by it). */
    wakeUps(partitionKey: string): Promise<number>;
  };
}

/** A feed whose mark and reset are written and then fail: the write that a mark's unit must roll back. */
const failingAfterWrite = (feed: MemoryIndexFeed<Tx>): MemoryIndexFeed<Tx> => ({
  mark: async (orgId, partitionKey, keys, tx) => {
    await feed.mark(orgId, partitionKey, keys, tx);
    throw new Error('mark failed');
  },
  reset: async (orgId, partitionKey, tx) => {
    await feed.reset(orgId, partitionKey, tx);
    throw new Error('reset failed');
  },
  seq: (orgId, partitionKey) => feed.seq(orgId, partitionKey),
  since: (orgId, partitionKey, after, limit) => feed.since(orgId, partitionKey, after, limit),
  orgs: () => feed.orgs(),
  eraseOrg: (orgId) => feed.eraseOrg(orgId),
});

/** An outbox whose append is written through the caller's unit and then fails. */
const failingOutboxAfterWrite = (outbox: Pick<OutboxRepository, 'append'>): Pick<OutboxRepository, 'append'> => ({
  append: async (event, tx) => {
    await outbox.append(event, tx);
    throw new Error('wake-up failed');
  },
});

const failed = async (work: Promise<unknown>): Promise<Error> => {
  try {
    await work;
  } catch (error) {
    return error as Error;
  }
  throw new Error('expected the write to fail');
};

const ALWAYS = { tryAcquire: () => Promise.resolve(true), release: () => Promise.resolve() };

export function describeMemoryPartsContract(fx: MemoryPartsFixture): void {
  const { repo, registry } = fx;
  const ingestion = new PartIngestion(repo, registry);
  const reconciler = new PartReconciler({
    ingestion,
    registry,
    conversations: repo,
    orgs: () => Promise.resolve([]),
    orgDeleted: () => Promise.resolve(false),
    lease: ALWAYS,
    holderId: 'contract',
    logger: { debug() {}, info() {}, warn() {}, error() {} },
  });
  let tick = Date.UTC(2026, 11, 1);
  const at = () => new Date((tick += 1_000));
  const q = (content: string): NewMessage => ({ messageType: 'user_query', content, createdAt: at(), updatedAt: at() });
  const a = (content: string): NewMessage => ({ messageType: 'bot_response', content, createdAt: at(), updatedAt: at() });

  interface World {
    org: string;
    user: string;
    as<T>(fn: () => Promise<T>): Promise<T>;
  }
  const world = (): World => {
    const org = fx.newId();
    const user = fx.newId();
    return {
      org,
      user,
      as: (fn) => runWithOrgContext(makeOrgContext({ orgId: org, userId: user, kind: 'user', source: 'jwt' }), fn),
    };
  };
  const open = async (w: World, over: Partial<NewSession> = {}, turns: Array<[string, string]> = [['where do I live?', 'In Pune.']], answer = a) => {
    const first = turns[0]!;
    const s = await repo.openSession(
      {
        orgId: w.org,
        userId: w.user,
        initiator: w.user,
        title: 'chat',
        lastActivityAt: Date.now(),
        status: 'Complete',
        sessionType: 'chat',
        harnessVersion: 'durable-v1',
        ...over,
      },
      q(first[0]),
    );
    await repo.appendMessages(s._id, w.org, [answer(first[1])]);
    for (const [question, answer] of turns.slice(1)) await repo.appendMessages(s._id, w.org, [q(question), a(answer)]);
    return s._id;
  };
  const messagesOf = async (w: World, sessionId: string) =>
    (await repo.listMessages(sessionId, { orgId: w.org })).map((row) => row.dto);
  const keysOf = async (w: World, sessionId: string) =>
    (await registry.holdersOfSession(w.org, sessionId)).map((h) => h.contentKey).sort();
  const sync = (w: World, sessionId: string, ids?: string[]) => ingestion.syncSession(w.org, sessionId, ids);

  describe('the parts registry (MEM-V2 V1.1)', () => {
    describe('T-13f: a move, a link, an unlink and a fork across projects re-key nothing', () => {
      it('keys, registration and counts stay; holders follow; the batched read is right with the consumer stopped', async () => {
        const w = world();
        const p1 = fx.newId(), p2 = fx.newId(), p3 = fx.newId();
        await w.as(async () => {
          const s = await open(w, { projectId: p1, projectVisibility: 'private' }, [
            ['where do I live?', 'In Pune.'],
            ['I prefer short answers', 'Noted.'],
          ]);
          await sync(w, s);
          const keys = await keysOf(w, s);
          expect(keys).to.have.length(4);
          const before = await registry.byContentKeys(w.org, keys);
          expect(await registry.counts(w.org)).to.deep.equal({ parts: 4, holders: 4 });
          const ids = (await messagesOf(w, s)).map((m) => m._id);

          const steps: Array<[string, () => Promise<unknown>, string | null, boolean]> = [
            ['move to P2, open to it', () => repo.setProjectLink({ kind: 'chat' }, s, { projectId: p2, projectVisibility: 'project' }), p2, true],
            ['unlink', () => repo.setProjectLink({ kind: 'chat' }, s, null), null, false],
            ['link to P1 again', () => repo.setProjectLink({ kind: 'chat' }, s, { projectId: p1, projectVisibility: 'private' }), p1, false],
          ];
          for (const [what, change, project, open_] of steps) {
            await change();
            // The consumer has not run: the conversation store already answers with the new container and audience.
            const read = await repo.currentPartVersions(w.org, ids);
            expect(read.map((v) => v.session.projectId), what).to.deep.equal(ids.map(() => project));
            expect(read.every((v) => (v.session.audience.openProject === p2) === open_), what).to.equal(true);
            await sync(w, s);
            expect(await keysOf(w, s), what).to.deep.equal(keys);
            const after = await registry.byContentKeys(w.org, keys);
            expect(after.map((r) => [r.contentKey, r.partVersionId, r.registeredAt]), what).to.deep.equal(
              before.map((r) => [r.contentKey, r.partVersionId, r.registeredAt]),
            );
            expect(after.every((r) => r.holders.length === 1 && r.holders[0]!.projectId === project), what).to.equal(true);
            expect(await registry.counts(w.org), what).to.deep.equal({ parts: 4, holders: 4 });
          }

          // A fork through the real route, then moved into another project: the same words, said at the same
          // time, by the same person.
          const source = (await repo.findHarnessSession(s, w.org))!.session;
          const last = (await messagesOf(w, s)).at(-1)!;
          setConversationRepository(repo);
          const priorStore = process.env.DOC_STORE;
          process.env.DOC_STORE = fx.docStore;
          let forkId: string;
          try {
            forkId = String((await copySessionUpToMessage(source as never, last._id, w.user, w.org, { sessionType: 'chat' })).conversation._id);
          } finally {
            setConversationRepository();
            if (priorStore === undefined) delete process.env.DOC_STORE;
            else process.env.DOC_STORE = priorStore;
          }
          const fork = { _id: forkId };
          await repo.setProjectLink({ kind: 'chat' }, fork._id, { projectId: p3, projectVisibility: 'private' });
          await sync(w, fork._id);
          expect(await keysOf(w, fork._id)).to.deep.equal(keys);
          expect(await registry.counts(w.org)).to.deep.equal({ parts: 4, holders: 8 });
          const rows = await registry.byContentKeys(w.org, keys);
          expect(rows.every((r) => r.holders.map((h) => h.sessionId).sort().join() === [s, fork._id].sort().join())).to.equal(true);
          expect(rows.map((r) => r.registeredAt)).to.deep.equal(before.map((r) => r.registeredAt));

          // Delete the original: the words stay while the fork holds them.
          await repo.softDelete(s, { orgId: w.org, userId: w.user });
          await sync(w, s);
          expect(await registry.counts(w.org)).to.deep.equal({ parts: 4, holders: 4 });
          expect(await keysOf(w, fork._id)).to.deep.equal(keys);
        });
      });
    });

    describe('the author of a copied turn', () => {
      beforeEach(() =>
        configureVisibility({
          labelRule: async () => true,
          readable: async (_who, ids) => ({ readable: new Set(ids), asked: new Set(ids), deleted: new Set<string>(), failed: false, validUntil: Date.now() + 30_000 }),
        }),
      );
      afterEach(() => resetVisibility());

      /** An answer whose label lets whoever the chat was given to read it: a fork leaves out a former owner's that has none. */
      const labelled = (content: string): NewMessage => {
        const parts = [{ type: 'text', content }];
        const ver = fx.newId();
        const direct = { records: [], vrids: [], nodes: [], saVrids: [], personal: [], agents: [], chat: [], projects: [], marks: [] };
        return {
          ...a(content),
          parts,
          labelVer: ver,
          provenance: { v: 5, ver, contentHash: labelContentHash(content, parts), direct, parents: [], complete: true, tagset: 1, pub: false },
        } as unknown as NewMessage;
      };

      /** `work` with this store as the one the chat code reads through, as a route has it. */
      const onStore = async <T>(work: () => Promise<T>): Promise<T> => {
        setConversationRepository(repo);
        const priorStore = process.env.DOC_STORE;
        process.env.DOC_STORE = fx.docStore;
        try {
          return await work();
        } finally {
          setConversationRepository();
          if (priorStore === undefined) delete process.env.DOC_STORE;
          else process.env.DOC_STORE = priorStore;
        }
      };
      /** A fork of `session` by `user`, through the route's own copy. */
      const forkOf = async (w: World, session: string, user: string): Promise<string> => {
        const source = (await repo.findHarnessSession(session, w.org))!.session;
        const last = (await messagesOf(w, session)).at(-1)!;
        return onStore(async () =>
          String((await copySessionUpToMessage(source as never, last._id, user, w.org, { sessionType: 'chat' })).conversation._id),
        );
      };
      const authorsOf = async (w: World, session: string) =>
        (await registry.holdersOfSession(w.org, session)).map((h) => h.authorId);

      it("a fork of a chat taken over keeps its former owner's words theirs, also in a fork of the fork", async () => {
        const w = world();
        const next = fx.newId();
        await w.as(async () => {
          const s = await open(w, {}, undefined, labelled);
          await sync(w, s);
          const keys = await keysOf(w, s);
          await repo.transferOwners(w.org, [s], w.user, next);
          const fork = await forkOf(w, s, next);
          const again = await forkOf(w, fork, next);
          for (const copy of [fork, again]) {
            await sync(w, copy);
            expect(await authorsOf(w, copy)).to.deep.equal([w.user, w.user]);
            expect(await keysOf(w, copy)).to.deep.equal(keys);
          }
        });
      });

      /** A chat `w.user` was given: the first turn is `former`'s, the second their own. */
      const takenOver = async (w: World, former: string) => {
        const s = await open(w, { userId: former, initiator: former }, undefined, labelled);
        await repo.transferOwners(w.org, [s], former, w.user);
        await repo.appendMessages(s, w.org, [
          { ...q('and I?'), authorUserId: w.user } as NewMessage,
          { ...a('In Goa.'), requestedBy: w.user } as NewMessage,
        ]);
        return s;
      };
      /** A chat of `w.user` that holds a copy from before copies said whose they are. */
      const oldCopy = async (w: World) => {
        const s = await open(w, {}, [['mine', 'ok']]);
        await repo.appendMessages(s, w.org, [
          { ...q('whose is this?'), copied: true } as NewMessage,
          { ...a('unknown'), copied: true } as NewMessage,
        ]);
        return s;
      };

      it("a Compare branch keeps a former owner's words theirs", async () => {
        const w = world();
        const former = fx.newId();
        await w.as(async () => {
          const s = await takenOver(w, former);
          await repo.appendMessages(s, w.org, [q('once more')]);
          const source = (await repo.findHarnessSession(s, w.org))!.session;
          const last = (await messagesOf(w, s)).at(-1)!;
          const branch = await onStore(() => createCompareBranch(source as never, { _id: last._id, seq: last.seq! }, w.user, w.org, null, repo));
          // A branch is not registered itself: what its rows say is what the chat gets when it is chosen.
          expect((await messagesOf(w, branch.conversation._id)).map((m) => m.metadata?.partAuthorId)).to.deep.equal([
            former,
            former,
            w.user,
            w.user,
          ]);
        });
      });

      it('a copy keeps that a question came with what its thread says, on what stands in for a row too', async () => {
        const w = world();
        const bob = fx.newId();
        const marked = (row: NewMessage, over: object) => ({ ...row, ...over }) as NewMessage;
        await w.as(async () => {
          const s = await open(w, {}, undefined, labelled);
          await repo.appendMessages(s, w.org, [
            marked(q('mine'), { carriedThread: true }),
            a('one'),
            marked(q('his'), { carriedThread: true, senderId: bob }),
            marked(a('two'), { senderId: bob }),
            q('once more'),
          ]);
          const source = (await repo.findHarnessSession(s, w.org))!.session;
          const last = (await messagesOf(w, s)).at(-1)!;
          const branch = await onStore(() => createCompareBranch(source as never, { _id: last._id, seq: last.seq! }, w.user, w.org, null, repo));
          const fork = await forkOf(w, s, w.user);
          for (const copy of [fork, await forkOf(w, fork, w.user), branch.conversation._id]) {
            const rows = (await repo.listMessages(copy, { orgId: w.org, withLabels: true })).map((r) => r.dto);
            expect(rows.filter((m) => m.carriedThread).map((m) => m.messageType)).to.deep.equal(['user_query', 'user_query']);
          }
        });
      });

      it("erasing a person also reaches their words in someone else's fork, and only theirs", async () => {
        const w = world();
        const former = fx.newId();
        await w.as(async () => {
          const s = await takenOver(w, former);
          const fork = await forkOf(w, s, w.user);
          await sync(w, fork);
          expect(await authorsOf(w, fork)).to.deep.equal([former, former, w.user, w.user]);
          await registry.eraseAuthor(w.org, former);
          expect(await authorsOf(w, fork)).to.deep.equal([w.user, w.user]);
        });
      });

      it('a fork that is itself handed over keeps who said each turn', async () => {
        const w = world();
        const former = fx.newId(), next = fx.newId();
        await w.as(async () => {
          const s = await takenOver(w, former);
          const fork = await forkOf(w, s, w.user);
          await repo.transferOwners(w.org, [fork], w.user, next);
          await sync(w, fork);
          expect(await authorsOf(w, fork)).to.deep.equal([former, former, w.user, w.user]);
        });
      });

      it('a copy that says nobody stays so: forked again, in a Compare branch, and when its chat is handed over', async () => {
        const w = world();
        const next = fx.newId();
        await w.as(async () => {
          const s = await oldCopy(w);
          await repo.appendMessages(s, w.org, [q('next')]);
          const source = (await repo.findHarnessSession(s, w.org))!.session;
          const last = (await messagesOf(w, s)).at(-1)!;
          const branch = await onStore(() => createCompareBranch(source as never, { _id: last._id, seq: last.seq! }, w.user, w.org, null, repo));
          const fork = await forkOf(w, s, w.user);
          await repo.transferOwners(w.org, [s], w.user, next);
          for (const [copy, known] of [[branch.conversation._id, 0], [fork, 3], [s, 3]] as const) {
            await sync(w, copy);
            expect(await authorsOf(w, copy)).to.deep.equal(Array.from({ length: known }, () => w.user));
            const unknown = (await messagesOf(w, copy)).filter((m) => m.content === 'whose is this?' || m.content === 'unknown');
            // Handed over, the rows read as those of whoever had the chat, so its next owner is not taken for them; no note
            // of who said them is made up.
            const had = copy === s ? w.user : undefined;
            expect(unknown.map((m) => [m.authorUserId, m.requestedBy, m.metadata?.partAuthorId ?? null])).to.deep.equal([
              [had, had, null],
              [undefined, had, null],
            ]);
          }
        });
      });

      it("an older copy that notes nobody, in a chat handed over, is credited to nobody when it is copied on; a noted one keeps its author", async () => {
        const w = world();
        const next = fx.newId(), former = fx.newId();
        const copied = (row: NewMessage, over: object = {}) => ({ ...row, ...over, copied: true }) as NewMessage;
        const noted = { metadata: { partAuthorId: former } };
        const chat = async () => {
          const s = await open(w, {}, [['mine', 'ok']], labelled);
          await repo.appendMessages(s, w.org, [
            copied(q('whose is this?')), copied(labelled('unknown')),
            copied(q('whose is that?')), copied(labelled('it names who asked'), { requestedBy: former }),
            copied(q('noted'), noted), copied(labelled('noted too'), noted),
          ]);
          return s;
        };
        const notesOf = async (session: string) =>
          Object.fromEntries((await messagesOf(w, session)).map((m) => [m.content, m.metadata?.partAuthorId]));
        const NOTED = { mine: w.user, ok: w.user, 'whose is this?': null, unknown: null, 'whose is that?': null, noted: former, 'noted too': former };
        await w.as(async () => {
          // Never handed over: as before.
          const own = await forkOf(w, await chat(), w.user);
          expect(await notesOf(own)).to.deep.equal({ ...NOTED, 'it names who asked': former });

          const s = await chat();
          await repo.transferOwners(w.org, [s], w.user, next);
          const fork = await forkOf(w, s, next);
          const again = await forkOf(w, fork, next);
          await repo.appendMessages(s, w.org, [q('once more')]);
          const source = (await repo.findHarnessSession(s, w.org))!.session;
          const last = (await messagesOf(w, s)).at(-1)!;
          const branch = await onStore(() => createCompareBranch(source as never, { _id: last._id, seq: last.seq! }, next, w.org, null, repo));
          for (const copy of [fork, again, branch.conversation._id])
            expect(await notesOf(copy)).to.deep.equal({ ...NOTED, 'it names who asked': null });

          // What nobody is known to have said is in nobody's memory, so removing a person leaves none of it under another's name.
          for (const copy of [fork, again]) {
            await sync(w, copy);
            expect(await authorsOf(w, copy)).to.deep.equal([w.user, w.user, former, former]);
          }
          await registry.eraseAuthor(w.org, w.user);
          await registry.eraseAuthor(w.org, former);
          for (const copy of [fork, again]) expect(await authorsOf(w, copy)).to.deep.equal([]);
        });
      });

      it('a copied card answer that says nobody stays so in a fork of the fork, and still answers its card', async () => {
        const w = world();
        await w.as(async () => {
          const s = await open(w, {}, [['mine', 'ok']]);
          const picks = 'User selections:\n1. "Which region?" → EU';
          await repo.appendMessages(s, w.org, [{ ...q(picks), copied: true } as NewMessage]);
          const fork = await forkOf(w, s, w.user);
          const again = await forkOf(w, fork, w.user);
          for (const copy of [fork, again]) {
            await sync(w, copy);
            const row = (await messagesOf(w, copy)).find((m) => m.content === picks)!;
            expect([row.authorUserId, row.metadata?.partAuthorId]).to.deep.equal([w.user, null]);
            expect((await registry.holdersOfSession(w.org, copy)).map((h) => h.messageId)).to.not.include(row._id);
          }
        });
      });

      it("an edited question is its editor's words; put back, it is its first author's again", async () => {
        const w = world();
        const former = fx.newId();
        await w.as(async () => {
          const s = await takenOver(w, former);
          const fork = await forkOf(w, s, w.user);
          const old = await oldCopy(w);
          const [question] = await messagesOf(w, fork);
          const unknown = (await messagesOf(w, old)).find((m) => m.content === 'whose is this?')!;
          const authorOf = async (session: string, id: string) =>
            (await registry.holdersOfSession(w.org, session)).find((h) => h.messageId === id)?.authorId;
          for (const [session, row, before] of [[fork, question!, former], [old, unknown, undefined]] as const) {
            await sync(w, session);
            expect(await authorOf(session, row._id)).to.equal(before);
            // The same text saved again says nothing new about its author.
            await repo.updateUserQueryContent(row._id, w.org, session, row.content, undefined, undefined, { userId: w.user, saidBy: w.user });
            await sync(w, session);
            expect(await authorOf(session, row._id)).to.equal(before);
            await repo.updateUserQueryContent(row._id, w.org, session, 'my own question', undefined, undefined, { userId: w.user, saidBy: w.user });
            await sync(w, session, [row._id]);
            expect(await authorOf(session, row._id)).to.equal(w.user);
            await repo.updateUserQueryContent(row._id, w.org, session, row.content, undefined, undefined, { userId: before ?? w.user, saidBy: before ?? null });
            await sync(w, session, [row._id]);
            expect(await authorOf(session, row._id)).to.equal(before);
          }
        });
      });

      it("a former owner's question the next owner edits becomes theirs in the row and the registry; put back, it is the former's in both", async () => {
        const w = world();
        const former = fx.newId();
        await w.as(async () => {
          const s = await takenOver(w, former);
          const [question] = await messagesOf(w, s);
          const { _id: id, content } = question!;
          for (const [text, userId] of [['my own question', w.user], [content, former]] as const) {
            await repo.updateUserQueryContent(id, w.org, s, text, undefined, undefined, { userId, saidBy: userId });
            await sync(w, s, [id]);
            const row = (await messagesOf(w, s)).find((m) => m._id === id)!;
            expect([row.authorUserId, row.metadata?.partAuthorId]).to.deep.equal([userId, userId]);
            expect((await registry.holdersOfSession(w.org, s)).find((h) => h.messageId === id)?.authorId).to.equal(userId);
          }
        });
      });

      it('a question that names who asked it is registered under whoever edited it, and goes back with its text', async () => {
        const w = world();
        const asker = fx.newId();
        await w.as(async () => {
          const s = await open(w);
          await repo.appendMessages(s, w.org, [{ ...q('where do I live?'), authorUserId: asker } as NewMessage]);
          const asked = async () => (await messagesOf(w, s)).at(-1)!;
          const { _id: id } = await asked();
          const authorOf = async () =>
            (await registry.holdersOfSession(w.org, s)).find((h) => h.messageId === id)?.authorId;
          await sync(w, s);
          expect(await authorOf()).to.equal(asker);
          for (const [text, saidBy, author] of [
            ['my own question', w.user, w.user],
            ['where do I live?', null, asker],
          ] as const) {
            await repo.updateUserQueryContent(id, w.org, s, text, undefined, undefined, { userId: author, saidBy });
            await sync(w, s, [id]);
            expect(await authorOf()).to.equal(author);
          }
          // Who may read the question goes by the row, which the edit leaves as it was.
          expect((await asked()).authorUserId).to.equal(asker);
        });
      });

      it('a copy made before copies said whose they are is not registered, and an entry it had goes', async () => {
        const w = world();
        await w.as(async () => {
          const s = await open(w);
          await sync(w, s);
          const [question, answer] = await messagesOf(w, s);
          const old = await repo.createSession({
            orgId: w.org, userId: w.user, initiator: w.user, title: 'old fork', lastActivityAt: 1, status: 'Complete',
            sessionType: 'chat', harnessVersion: 'durable-v1',
          });
          await repo.appendMessages(old._id, w.org, [
            { ...q('where do I live?'), createdAt: question!.createdAt, copied: true } as NewMessage,
            { ...a('In Pune.'), createdAt: answer!.createdAt, copied: true } as NewMessage,
            { ...q('my own words'), authorUserId: w.user, copied: true, metadata: { partAuthorId: w.user } } as NewMessage,
          ]);
          const [first] = await messagesOf(w, old._id);
          // As the version before registered it: under the owner of the copy.
          const held = (await registry.holdersOfSession(w.org, s)).find((h) => h.messageId === question!._id)!;
          const { contentKey, ...holder } = held;
          await registry.putHolders(w.org, [
            {
              part: { contentKey, authorId: w.user, partitionKey: `person:${w.user}`, speaker: 'user', saidAt: new Date(question!.createdAt!).getTime(), zone: null, origins: [] },
              holder: { ...holder, sessionId: old._id, messageId: first!._id },
            },
          ] as never);
          expect(await authorsOf(w, old._id)).to.have.length(1);
          await sync(w, old._id);
          const rows = await messagesOf(w, old._id);
          expect((await registry.holdersOfSession(w.org, old._id)).map((h) => h.messageId)).to.deep.equal([rows[2]!._id]);
        });
      });
    });

    describe('T-3: versions follow the store', () => {
      it('a regenerate retires the old answer version and registers the new one; a removed question leaves', async () => {
        const w = world();
        await w.as(async () => {
          const s = await open(w);
          await sync(w, s);
          const [question, answer] = await messagesOf(w, s);
          const old = (await registry.holdersOfSession(w.org, s)).find((h) => h.messageId === answer!._id)!;
          await repo.replaceMessage(answer!._id, w.org, a('In Mumbai now.'));
          await sync(w, s, [answer!._id]);
          const now = (await registry.holdersOfSession(w.org, s)).find((h) => h.messageId === answer!._id)!;
          expect(now.contentKey).to.not.equal(old.contentKey);
          expect(now.contentRev).to.equal(1);
          expect(now.partVersionId).to.equal(partVersionIdOf(s, answer!._id, 'answer', 1, now.contentHash));
          expect(await registry.byContentKeys(w.org, [old.contentKey])).to.deep.equal([]);
          await repo.retireMessages(s, w.org, [question!._id], w.user);
          await sync(w, s, [question!._id]);
          expect((await registry.holdersOfSession(w.org, s)).map((h) => h.messageId)).to.deep.equal([answer!._id]);
          expect(await registry.counts(w.org)).to.deep.equal({ parts: 1, holders: 1 });
        });
      });

      it('Q12: an owner hand-over re-keys nothing: a turn with no stored author keeps the author it was registered with', async () => {
        const w = world();
        const heir = fx.newId();
        await w.as(async () => {
          const s = await open(w, {}, [['where do I live?', 'In Pune.'], ['and my team?', 'Platform.']]);
          await sync(w, s);
          const keys = await keysOf(w, s);
          const before = await registry.byContentKeys(w.org, keys);
          expect(await repo.transferOwners(w.org, [s], w.user, heir)).to.deep.equal([s]);
          await sync(w, s);
          expect(await keysOf(w, s)).to.deep.equal(keys);
          // A regenerate after the hand-over: the new words are still the first owner's run, not the heir's.
          const [, answer] = await messagesOf(w, s);
          await repo.replaceMessage(answer!._id, w.org, a('In Mumbai now.'));
          await sync(w, s, [answer!._id]);
          const regenerated = (await registry.holdersOfSession(w.org, s)).find((h) => h.messageId === answer!._id)!;
          const [row] = await registry.byContentKeys(w.org, [regenerated.contentKey]);
          expect(row!.authorId).to.equal(w.user);
          expect((await registry.byContentKeys(w.org, keys.filter((k) => k !== before.find((r) => r.holders[0]!.messageId === answer!._id)!.contentKey))).map((r) => r.authorId)).to.deep.equal([w.user, w.user, w.user]);
        });
      });

      it('T-3 (rev 8): a shared conversation registers each person\'s own words under that person, and stays registered', async () => {
        const w = world();
        const guest = fx.newId();
        await w.as(async () => {
          const s = await open(w);
          await repo.setSharing({ kind: 'chat' }, s, { isShared: true, sharedWith: [{ userId: guest, accessLevel: 'write' }] });
          const [mine] = await repo.appendMessages(s, w.org, [{ ...q('I am on call this week'), senderId: guest } as unknown as NewMessage]);
          await sync(w, s);
          const held = (await registry.holdersOfSession(w.org, s)).find((h) => h.messageId === mine!._id)!;
          const [row] = await registry.byContentKeys(w.org, [held.contentKey]);
          expect([row!.authorId, row!.partitionKey]).to.deep.equal([guest, `person:${guest}`]);
          const owners = await registry.byContentKeys(w.org, (await keysOf(w, s)).filter((k) => k !== held.contentKey));
          expect(owners.map((r) => r.authorId)).to.deep.equal([w.user, w.user]);
          expect((await registry.holdersOfSession(w.org, s)).every((h) => !h.suspended)).to.equal(true);
        });
      });

      it('C-35: a message with structured parts hashes the same on every store, whatever order the store keeps its keys in', async () => {
        const w = world();
        await w.as(async () => {
          const s = await open(w);
          // Keys out of sorted order and of different lengths: PostgreSQL's jsonb gives them back reordered.
          const parts = [{ type: 'text', zeta_long_key: 1, text: 'In Pune.', a: { y: 2, xx: [1, { k2: 'v', k: 'w' }] } }];
          const [answer] = await repo.appendMessages(s, w.org, [{ ...a('In Pune.'), parts } as unknown as NewMessage]);
          await sync(w, s);
          const held = (await registry.holdersOfSession(w.org, s)).find((h) => h.messageId === answer!._id)!;
          // The same value with its keys in another order, as a store may read it back: one hash, on every store.
          const reordered = [{ a: { xx: [1, { k: 'w', k2: 'v' }], y: 2 }, text: 'In Pune.', type: 'text', zeta_long_key: 1 }];
          expect(held.contentHash).to.equal(contentHashOf({ content: 'In Pune.', parts: reordered }));
          expect(held.contentHash).to.equal('5c099953535ae9782e8b270199092e5f47588d5415926fc6a93786181c2db256');
        });
      });

      it('conversations applied in one batch, the same words in two of them included, register as when applied alone', async () => {
        const w = world();
        await w.as(async () => {
          const s = await open(w, {}, [['where do I live?', 'In Pune.']]);
          const copy = await open(w, {}, [['other', 'words']]);
          // The same words said at the same time by the same person, in a second conversation: one content, two holders.
          const [same] = await messagesOf(w, s);
          await repo.appendMessages(copy, w.org, [{ messageType: 'user_query', content: same!.content, createdAt: same!.createdAt } as unknown as NewMessage]);
          const others = await Promise.all([1, 2, 3].map((i) => open(w, {}, [[`q${String(i)}`, `a${String(i)}`]])));
          const outcomes = await ingestion.syncMany(w.org, [s, copy, ...others].map((sessionId) => ({ sessionId })));
          expect(outcomes.map((o) => ('report' in o ? o.report.put : -1)).sort()).to.deep.equal([2, 2, 2, 2, 3]);
          expect(await registry.counts(w.org)).to.deep.equal({ parts: 10, holders: 11 });
          const [row] = await registry.byContentKeys(w.org, [(await registry.holdersOfSession(w.org, s)).find((h) => h.messageId === same!._id)!.contentKey]);
          expect(row!.holders.map((h) => h.sessionId).sort()).to.deep.equal([s, copy].sort());
        });
      });

      it('temporary, classic and schedule-fired conversations register nothing', async () => {
        const w = world();
        await w.as(async () => {
          const temporary = await open(w, { isTemporary: true });
          const classic = await open(w, { harnessVersion: undefined });
          const fired = await open(w, { metadata: { origin: { kind: 'schedule', scheduleId: 'sch-1' } } });
          for (const s of [temporary, classic, fired]) await sync(w, s);
          expect(await registry.counts(w.org)).to.deep.equal({ parts: 0, holders: 0 });
        });
      });

      it('a message changed twice before the consumer runs is registered once, as it is now', async () => {
        const w = world();
        await w.as(async () => {
          const s = await open(w);
          const [, answer] = await messagesOf(w, s);
          await repo.replaceMessage(answer!._id, w.org, a('v1'));
          await repo.replaceMessage(answer!._id, w.org, a('v2'));
          // The rows arrive late, twice and out of order: each names the conversation, and the store is read again.
          for (const ids of [[answer!._id], undefined, [answer!._id]]) await sync(w, s, ids);
          const held = (await registry.holdersOfSession(w.org, s)).find((h) => h.messageId === answer!._id)!;
          expect(held.contentHash).to.equal(contentHashOf({ content: 'v2' }));
          expect(held.contentRev).to.equal(2);
          expect(await registry.counts(w.org)).to.deep.equal({ parts: 2, holders: 2 });
        });
      });
    });

    it('review #8109: a hand-over keeps the words of the previous owner theirs, after their holders are erased', async () => {
      const w = world();
      const heir = fx.newId();
      await w.as(async () => {
        const s = await open(w);
        await sync(w, s);
        const keys = await keysOf(w, s);
        expect(await repo.transferOwners(w.org, [s], w.user, heir)).to.deep.equal([s]);
        // The person's erasure took their rows; nothing else remembers who wrote turns that name no author.
        await registry.eraseAuthor(w.org, w.user);
        expect(await registry.counts(w.org)).to.deep.equal({ parts: 0, holders: 0 });
        await sync(w, s);
        const held = await registry.holdersOfSession(w.org, s);
        expect(held.map((h) => h.authorId)).to.deep.equal([w.user, w.user]);
        expect(await keysOf(w, s)).to.deep.equal(keys);
        // A later owner's own turn is theirs.
        await repo.appendMessages(s, w.org, [q('mine now'), a('ok')]);
        await sync(w, s);
        expect((await registry.holdersOfSession(w.org, s)).filter((h) => h.authorId === heir)).to.have.length(2);
      });
    });

    it('the health probe answers while the store is up', async () => {
      await registry.ping();
    });

    describe('erasure of the registry rows', () => {
      it("a person's erasure takes their words with every holder of them; the org's takes the rest; another org keeps its own", async () => {
        const w = world();
        const v = world();
        const guest = fx.newId();
        await w.as(async () => {
          const s = await open(w, {}, [['mine', 'answer']]);
          await repo.setSharing({ kind: 'chat' }, s, { isShared: true, sharedWith: [{ userId: guest, accessLevel: 'write' }] });
          await repo.appendMessages(s, w.org, [{ ...q('the guest speaks'), senderId: guest } as unknown as NewMessage]);
          await sync(w, s);
        });
        await v.as(async () => sync(v, await open(v, {}, [['theirs', 'answer']])));
        await w.as(async () => {
          expect(await registry.counts(w.org)).to.deep.equal({ parts: 3, holders: 3 });
          expect(await registry.eraseAuthor(w.org, w.user)).to.equal(2);
          const left = await registry.byContentKeys(w.org, (await registry.holdersOfSession(w.org, (await registry.sessionsAfter(w.org, null, 10))[0]!)).map((h) => h.contentKey));
          expect(left.map((r) => r.authorId)).to.deep.equal([guest]);
          expect(await registry.eraseOrg(w.org)).to.equal(1);
          expect(await registry.counts(w.org)).to.deep.equal({ parts: 0, holders: 0 });
        });
        await v.as(async () => expect(await registry.counts(v.org)).to.deep.equal({ parts: 2, holders: 2 }));
      });
    });

    describe('T-24 (registration): memory-off suspends and registers nothing new', () => {
      it('off before the first message: nothing is registered', async () => {
        const w = world();
        await w.as(async () => {
          const s = await open(w, { memoryOn: false });
          await sync(w, s);
          expect(await registry.counts(w.org)).to.deep.equal({ parts: 0, holders: 0 });
        });
      });

      it('off later: its holders are suspended and stay; on again: restored, and what was said meanwhile registered', async () => {
        const w = world();
        await w.as(async () => {
          const s = await open(w);
          await sync(w, s);
          const keys = await keysOf(w, s);
          expect(await repo.setMemoryOn(s, { orgId: w.org, userId: w.user }, false)).to.equal(true);
          await sync(w, s);
          let rows = await registry.byContentKeys(w.org, keys);
          expect(rows.every((r) => r.suspended && r.holders.every((h) => h.suspended))).to.equal(true);
          await repo.appendMessages(s, w.org, [q('said while off'), a('answered while off')]);
          await sync(w, s);
          expect(await registry.counts(w.org)).to.deep.equal({ parts: 2, holders: 2 });
          await repo.setMemoryOn(s, { orgId: w.org, userId: w.user }, true);
          await sync(w, s);
          rows = await registry.byContentKeys(w.org, keys);
          expect(rows.every((r) => !r.suspended)).to.equal(true);
          expect(await registry.counts(w.org)).to.deep.equal({ parts: 4, holders: 4 });
        });
      });

      it('sharing never suspends', async () => {
        const w = world();
        await w.as(async () => {
          const s = await open(w);
          await sync(w, s);
          await repo.setSharing({ kind: 'chat' }, s, { isShared: true, sharedWith: [{ userId: fx.newId(), accessLevel: 'read' }] });
          await sync(w, s);
          expect((await registry.holdersOfSession(w.org, s)).every((h) => !h.suspended)).to.equal(true);
        });
      });
    });

    describe('the part reconciler compares content hashes, never (id, revision)', () => {
      it('text rewritten by rolled-back code at the same revision, with no change row, is repaired by one pass', async () => {
        const w = world();
        await w.as(async () => {
          const s = await open(w);
          await sync(w, s);
          const [, answer] = await messagesOf(w, s);
          const before = (await registry.holdersOfSession(w.org, s)).find((h) => h.messageId === answer!._id)!;
          await fx.rewriteLikeOldCode(w.org, answer!._id, 'In Delhi.');
          const [version] = await repo.currentPartVersions(w.org, [answer!._id]);
          expect(version!.contentRev).to.equal(before.contentRev); // the same (id, revision), another text
          await reconciler.reconcileOrg(w.org);
          const after = (await registry.holdersOfSession(w.org, s)).find((h) => h.messageId === answer!._id)!;
          expect(after.contentHash).to.equal(contentHashOf({ content: 'In Delhi.' }));
          expect(after.contentKey).to.not.equal(before.contentKey);
          expect(await registry.byContentKeys(w.org, [before.contentKey])).to.deep.equal([]);
        });
      });

      it('parts rewritten alone by rolled-back code keep the key and are repaired by their content hash', async () => {
        const w = world();
        await w.as(async () => {
          const s = await open(w);
          await sync(w, s);
          const [, answer] = await messagesOf(w, s);
          const before = (await registry.holdersOfSession(w.org, s)).find((h) => h.messageId === answer!._id)!;
          const parts = [{ type: 'text', text: 'In Pune.' }];
          await fx.rewritePartsLikeOldCode(w.org, answer!._id, parts);
          await reconciler.reconcileOrg(w.org);
          const after = (await registry.holdersOfSession(w.org, s)).find((h) => h.messageId === answer!._id)!;
          expect(after.contentKey).to.equal(before.contentKey);
          expect(after.contentRev).to.equal(before.contentRev);
          expect(after.contentHash).to.equal(contentHashOf({ content: 'In Pune.', parts }));
          expect(after.partVersionId).to.not.equal(before.partVersionId);
        });
      });

      it('T-3b: with 5% of change rows dropped, one reconciliation makes the registry equal the conversation store', async () => {
        const w = world();
        await w.as(async () => {
          const sessions: string[] = [];
          for (let i = 0; i < 20; i += 1) sessions.push(await open(w, {}, [[`question ${i}`, `answer ${i}`]]));
          // Every conversation's rows were seen but one (5%); then more writes land whose rows were all lost.
          for (const s of sessions.slice(1)) await sync(w, s);
          const [, answer] = await messagesOf(w, sessions[1]!);
          await repo.replaceMessage(answer!._id, w.org, a('changed while the consumer lost its rows'));
          await repo.softDelete(sessions[2]!, { orgId: w.org, userId: w.user });
          await repo.setMemoryOn(sessions[3]!, { orgId: w.org, userId: w.user }, false);
          await reconciler.reconcileOrg(w.org);

          for (const s of sessions) {
            const live = s === sessions[2] ? [] : await messagesOf(w, s);
            const held = await registry.holdersOfSession(w.org, s);
            expect(held.map((h) => [h.messageId, h.contentHash, h.suspended]), s).to.deep.equal(
              live
                .map((m) => [m._id, contentHashOf(m), s === sessions[3]])
                .sort((x, y) => String(x[0]).localeCompare(String(y[0]))),
            );
          }
          expect(await registry.counts(w.org)).to.deep.equal({ parts: 38, holders: 38 });
        });
      });
    });

    // Needs a transaction to share: the harness writes no parts on a standalone MongoDB.
    if (fx.standalone?.() !== true) describeDurableMarks();
  });

  function describeDurableMarks(): void {
    const { feed, outbox } = fx.marking;
    /** The registry whose marks fail after their feed write, and the one whose marks succeed, over the same rows. */
    const failing = fx.marking.registry(new MemoryIndexMarks(failingAfterWrite(feed), outbox));
    const wakeUpFails = fx.marking.registry(new MemoryIndexMarks(feed, failingOutboxAfterWrite(outbox)));
    const marking = fx.marking.registry(new MemoryIndexMarks(feed, outbox));
    const syncWith = (r: PartRegistry, w: World, sessionId: string) => new PartIngestion(repo, r).syncSession(w.org, sessionId);
    const partitionOf = (w: World) => partitionKeyOf(w.user);

    describe('durable index marks (ADR-MEM-06): a mark is part of the registry write it is for', () => {
      it('a sync whose mark fails registers nothing and marks nothing; its retry registers and marks', async () => {
        const w = world();
        await w.as(async () => {
          const s = await open(w);
          expect((await failed(syncWith(failing, w, s))).message).to.equal('mark failed');
          expect(await registry.counts(w.org)).to.deep.equal({ parts: 0, holders: 0 });
          expect(await feed.seq(w.org, partitionOf(w))).to.equal(0);
          await syncWith(marking, w, s);
          expect((await feed.since(w.org, partitionOf(w), 0, 10))?.contentKeys).to.deep.equal(await keysOf(w, s));
        });
      });

      it('a sync whose wake-up fails after it was written rolls back the registry, the feed and the wake-up', async () => {
        const w = world();
        await w.as(async () => {
          const s = await open(w);
          expect((await failed(syncWith(wakeUpFails, w, s))).message).to.equal('wake-up failed');
          expect(await registry.counts(w.org)).to.deep.equal({ parts: 0, holders: 0 });
          expect(await feed.seq(w.org, partitionOf(w))).to.equal(0);
          expect(await fx.marking.wakeUps(partitionOf(w))).to.equal(0);
          await syncWith(marking, w, s);
          expect(await fx.marking.wakeUps(partitionOf(w))).to.equal(1);
          expect((await feed.since(w.org, partitionOf(w), 0, 10))?.contentKeys).to.deep.equal(await keysOf(w, s));
        });
      });

      it("a deleted conversation's sync whose mark fails keeps its holders; the retry removes them and marks it", async () => {
        const w = world();
        await w.as(async () => {
          const s = await open(w);
          await syncWith(marking, w, s);
          const keys = await keysOf(w, s);
          const seq = await feed.seq(w.org, partitionOf(w));
          await repo.softDelete(s, { orgId: w.org, userId: w.user });
          await failed(syncWith(failing, w, s));
          expect(await keysOf(w, s)).to.deep.equal(keys);
          expect(await feed.seq(w.org, partitionOf(w))).to.equal(seq);
          await syncWith(marking, w, s);
          expect(await keysOf(w, s)).to.deep.equal([]);
          expect((await feed.since(w.org, partitionOf(w), seq, 10))?.contentKeys).to.deep.equal(keys);
        });
      });

      it("a conversation erasure's removal whose mark fails removes nothing; its retry removes and marks", async () => {
        const w = world();
        await w.as(async () => {
          const s = await open(w);
          await syncWith(marking, w, s);
          const keys = await keysOf(w, s);
          const seq = await feed.seq(w.org, partitionOf(w));
          await failed(failing.removeHolders(w.org, s));
          expect(await keysOf(w, s)).to.deep.equal(keys);
          expect(await feed.seq(w.org, partitionOf(w))).to.equal(seq);
          expect(await marking.removeHolders(w.org, s)).to.equal(2);
          expect((await feed.since(w.org, partitionOf(w), seq, 10))?.contentKeys).to.deep.equal(keys);
        });
      });

      it('memory-off whose mark fails suspends nothing; its retry suspends and marks', async () => {
        const w = world();
        await w.as(async () => {
          const s = await open(w);
          await syncWith(marking, w, s);
          const keys = await keysOf(w, s);
          const seq = await feed.seq(w.org, partitionOf(w));
          await repo.setMemoryOn(s, { orgId: w.org, userId: w.user }, false);
          await failed(syncWith(failing, w, s));
          expect((await registry.holdersOfSession(w.org, s)).map((h) => h.suspended)).to.deep.equal([false, false]);
          expect(await feed.seq(w.org, partitionOf(w))).to.equal(seq);
          await syncWith(marking, w, s);
          expect((await registry.holdersOfSession(w.org, s)).map((h) => h.suspended)).to.deep.equal([true, true]);
          expect((await feed.since(w.org, partitionOf(w), seq, 10))?.contentKeys).to.deep.equal(keys);
        });
      });

      it("a person's erasure resets their partition even when nothing of theirs is left to erase", async () => {
        const w = world();
        await w.as(async () => {
          // An earlier erasure took the rows and its reset was lost: the retry finds nothing and must still reset.
          expect(await marking.eraseAuthor(w.org, w.user)).to.equal(0);
          expect(await feed.since(w.org, partitionOf(w), 0, 10)).to.equal(null);
        });
      });

      it("parallel writes to one person's conversations each commit their own mark, and the feed names every content", async () => {
        const w = world();
        const n = 8;
        await w.as(async () => {
          const sessions: string[] = [];
          for (let i = 0; i < n; i += 1) sessions.push(await open(w, {}, [[`question ${i}`, `answer ${i}`]]));
          await Promise.all(sessions.map((s) => syncWith(marking, w, s)));
          const keys = (await Promise.all(sessions.map((s) => keysOf(w, s)))).flat().sort();
          expect(keys).to.have.length(2 * n);
          expect(await feed.seq(w.org, partitionOf(w))).to.equal(n);
          expect((await feed.since(w.org, partitionOf(w), 0, 100))?.contentKeys).to.deep.equal(keys);
          expect(await Promise.all(sessions.map((s) => marking.removeHolders(w.org, s)))).to.deep.equal(sessions.map(() => 2));
          expect(await feed.seq(w.org, partitionOf(w))).to.equal(2 * n);
          expect((await feed.since(w.org, partitionOf(w), n, 100))?.contentKeys).to.deep.equal(keys);
        });
      });

      it("a person's erasure whose reset fails keeps their contents; its retry erases them and resets the partition", async () => {
        const w = world();
        await w.as(async () => {
          const s = await open(w);
          await syncWith(marking, w, s);
          const seq = await feed.seq(w.org, partitionOf(w));
          const wakeUps = await fx.marking.wakeUps(partitionOf(w));
          expect((await failed(wakeUpFails.eraseAuthor(w.org, w.user))).message).to.equal('wake-up failed');
          expect(await fx.marking.wakeUps(partitionOf(w))).to.equal(wakeUps);
          expect((await failed(failing.eraseAuthor(w.org, w.user))).message).to.equal('reset failed');
          expect(await registry.counts(w.org)).to.deep.equal({ parts: 2, holders: 2 });
          expect(await feed.since(w.org, partitionOf(w), seq, 10)).to.deep.equal({ seq, contentKeys: [] });
          expect(await marking.eraseAuthor(w.org, w.user)).to.equal(2);
          expect(await registry.counts(w.org)).to.deep.equal({ parts: 0, holders: 0 });
          // Reset: a watermark from before the erasure cannot catch up, so the projector reconciles the partition whole.
          expect(await feed.since(w.org, partitionOf(w), seq, 10)).to.equal(null);
        });
      });
    });
  }
}
