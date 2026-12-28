/**
 * Memory v2 answer passages over real stores: an answer that was given the person's own words is served by
 * `recall_memories` while every `passage:` reference its label names still passes, re-read from the parts registry and
 * the conversation store at each call. Erasing or editing the words withdraws it, also two hops away. Store-neutral.
 */
import { expect } from 'chai';
import type { ConversationRepository, NewMessage } from '../../../src/libs/repositories/conversation';
import { makeOrgContext, runWithOrgContext } from '../../../src/libs/context/orgContext';
import type { PartRegistry } from '../../../src/modules/agent-harness/ports/part-registry';
import { PartIngestion } from '../../../src/modules/agent-harness/application/memory-parts/part-ingestion';
import { MemoryPacketService } from '../../../src/modules/agent-harness/application/memory-packet';
import { MemoryServeGate } from '../../../src/modules/agent-harness/application/memory-serve-gate';

export interface AnswerOwnWordsFixture {
  repo: ConversationRepository;
  registry: PartRegistry;
  newId(): string;
}

export function describeAnswerOwnWordsContract(fx: AnswerOwnWordsFixture): void {
  const { repo, registry } = fx;
  const ingestion = new PartIngestion(repo, registry);
  const gate = new MemoryServeGate({
    conversations: repo,
    settings: { read: async () => ({ mode: 'user', review: 'auto' }) },
    personal: { memoryOff: async () => false },
    consent: { mayReadPerson: async () => false },
    labels: { checkTurns: async (_viewer, turns) => new Set(turns.filter((t) => t.label?.complete).map((t) => t.id)) },
  });
  let tick = Date.UTC(2026, 11, 2);
  const at = () => new Date((tick += 1_000));
  const q = (content: string): NewMessage => ({ messageType: 'user_query', content, createdAt: at(), updatedAt: at() });
  const label = (memories: string[]) => ({ complete: true, sources: [], integrity: 'first_party' as const, ...(memories.length > 0 && { memories }) });

  interface World {
    org: string;
    alice: string;
    as<T>(fn: () => Promise<T>): Promise<T>;
  }
  const world = (): World => {
    const org = fx.newId();
    const alice = fx.newId();
    return { org, alice, as: (fn) => runWithOrgContext(makeOrgContext({ orgId: org, userId: alice, kind: 'user', source: 'jwt' }), fn) };
  };
  const chat = async (w: World, first: string) => {
    const s = await repo.openSession(
      { orgId: w.org, userId: w.alice, initiator: w.alice, title: 'chat', lastActivityAt: Date.now(), status: 'Complete', sessionType: 'chat', harnessVersion: 'durable-v1' },
      q(first),
    );
    const [row] = await repo.listMessages(s._id, { orgId: w.org });
    return { sessionId: s._id, questionId: row!.dto._id };
  };
  const keyOf = async (w: World, sessionId: string, messageId: string): Promise<string> => {
    await ingestion.syncSession(w.org, sessionId);
    const holder = (await registry.holdersOfSession(w.org, sessionId)).find((h) => h.messageId === messageId);
    expect(holder, 'registered').to.not.equal(undefined);
    return holder!.contentKey;
  };
  /** What Alice said in a chat of its own: its `passage:` reference, and the chat. */
  const said = async (w: World, text: string) => {
    const c = await chat(w, text);
    return { ...c, ref: `passage:${await keyOf(w, c.sessionId, c.questionId)}:0-${text.length}` };
  };
  /** An answer to `question` in `sessionId` (a new chat when absent), its label naming `restsOn`, marked at its run's end. */
  const answer = async (w: World, text: string, restsOn: string[], into?: { sessionId: string; questionId: string }) => {
    const c = into ?? (await chat(w, `question before: ${text}`));
    const runId = `run-${fx.newId()}`;
    const [row] = await repo.appendMessages(c.sessionId, w.org, [
      { messageType: 'bot_response', content: text, runId, label: label(restsOn), createdAt: at(), updatedAt: at() } as never,
    ]);
    expect(await repo.markAnswerServable(w.org, c.sessionId, runId, { messageId: c.questionId, contentRev: 0 })).to.equal(true);
    const key = await keyOf(w, c.sessionId, row!._id);
    return { key, ref: `passage:${key}:0-${text.length}`, sessionId: c.sessionId };
  };
  const recall = async (w: World, keys: string[], actorId = w.alice): Promise<string[]> => {
    const run = await chat(w, 'what did I tell you?');
    const service = new MemoryPacketService({
      runs: {
        readClaimSubject: async () =>
          ({ run: { runId: 'run', orgId: w.org, sessionId: run.sessionId, actorId, userMessageKey: run.questionId }, agentDefinition: null }) as never,
      },
      registry,
      conversations: repo,
      feed: { seq: async () => 1 },
      gate,
      actors: { authorize: async () => ({ authorization: 'Bearer x' }) },
      answers: true,
    });
    const out = await service.serve(w.org, 'run', keys, 'tool');
    expect(out.outcome).to.equal('checked');
    return out.outcome === 'checked' ? out.parts.map((p) => p.contentKey) : [];
  };

  describe("memory v2: answers that rest on the person's own words (recall_memories)", () => {
    it('served while the words stand; erasing their conversation withdraws the answer at the next recall', async () => {
      const w = world();
      await w.as(async () => {
        const p = await said(w, 'I live in Pune');
        const a = await answer(w, 'You live in Pune', [p.ref]);
        expect(await recall(w, [a.key])).to.deep.equal([a.key]);
        await repo.softDelete(p.sessionId, { orgId: w.org, userId: w.alice });
        expect(await recall(w, [a.key]), 'before the registry catches up').to.deep.equal([]);
        await ingestion.syncSession(w.org, p.sessionId);
        expect(await recall(w, [a.key]), 'after').to.deep.equal([]);
      });
    });

    it('editing the words withdraws the answer', async () => {
      const w = world();
      await w.as(async () => {
        const p = await said(w, 'I live in Pune');
        const a = await answer(w, 'You live in Pune', [p.ref]);
        expect(await recall(w, [a.key])).to.deep.equal([a.key]);
        await repo.replaceMessage(p.questionId, w.org, q('I live in Mumbai'));
        expect(await recall(w, [a.key]), 'before the registry catches up').to.deep.equal([]);
        await ingestion.syncSession(w.org, p.sessionId);
        expect(await recall(w, [a.key]), 'after').to.deep.equal([]);
      });
    });

    it('two hops: answer 2 given answer 1 carries what answer 1 rested on; erasing that withdraws both', async () => {
      const w = world();
      await w.as(async () => {
        const p = await said(w, 'my sister is called Mira');
        const a1 = await answer(w, 'Your sister is Mira', [p.ref]);
        const a2 = await answer(w, 'Mira is your sister, as I said', [a1.ref, p.ref]);
        expect(await recall(w, [a1.key, a2.key])).to.have.members([a1.key, a2.key]);
        await repo.softDelete(p.sessionId, { orgId: w.org, userId: w.alice });
        expect(await recall(w, [a1.key, a2.key])).to.deep.equal([]);
      });
    });

    it("another person's recall never sees it", async () => {
      const w = world();
      await w.as(async () => {
        const p = await said(w, 'I live in Pune');
        const a = await answer(w, 'You live in Pune', [p.ref]);
        expect(await recall(w, [a.key], fx.newId())).to.deep.equal([]);
      });
    });

    it('known limit (mark v1): retiring or rewriting an earlier question of the chat leaves its later answer served', async () => {
      // The later answer drew on the earlier turn through history; its mark pins only its own question. Mark v2 (the
      // earlier questions' revisions, checked in the same read) closes this; both assertions then flip.
      const w = world();
      await w.as(async () => {
        const c = await chat(w, 'my flight is AI-101');
        await repo.appendMessages(c.sessionId, w.org, [{ messageType: 'bot_response', content: 'Noted.', createdAt: at(), updatedAt: at() } as never]);
        const [later] = await repo.appendMessages(c.sessionId, w.org, [q('when does it leave?')]);
        const a = await answer(w, 'Flight AI-101 leaves at 9', [], { sessionId: c.sessionId, questionId: later!._id });
        expect(await recall(w, [a.key])).to.deep.equal([a.key]);
        await repo.replaceMessage(c.questionId, w.org, q('my flight is BA-202'));
        expect(await recall(w, [a.key]), 'earlier question rewritten').to.deep.equal([a.key]);
        await repo.retireMessages(c.sessionId, w.org, [c.questionId], w.alice);
        expect(await recall(w, [a.key]), 'earlier question retired').to.deep.equal([a.key]);
      });
    });
  });
}
