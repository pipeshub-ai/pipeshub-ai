/**
 * Memory v2 answer passages over real stores: an answer that was given the person's own words is served by
 * `recall_memories` while every `passage:` reference its label names still passes, re-read from the parts registry and
 * the conversation store at each call. Erasing or editing the words withdraws it, also two hops away, and so does any
 * change to a row ahead of the answer in its conversation (mark v2, `historyRevisions`). Store-neutral.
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
    expect(await mark(w, c.sessionId, runId, c.questionId, row!._id)).to.equal(true);
    const key = await keyOf(w, c.sessionId, row!._id);
    return { key, ref: `passage:${key}:0-${text.length}`, sessionId: c.sessionId, questionId: c.questionId, answerId: row!._id, runId };
  };
  /** As the run's end marks it: the answer's rows ahead as `historyRevisions` reads them now. */
  const mark = async (w: World, sessionId: string, runId: string, questionId: string, answerId: string): Promise<boolean> => {
    const [ahead] = await repo.historyRevisions(w.org, [answerId]);
    expect(ahead, 'rows ahead read').to.not.equal(undefined);
    const { rows, live, revs } = ahead!;
    return repo.markAnswerServable(w.org, sessionId, runId, { messageId: questionId, contentRev: 0 }, { messageId: answerId, history: { rows, live, revs } });
  };
  const recall = async (w: World, keys: string[], actorId = w.alice, inChat?: { sessionId: string; questionId: string }): Promise<string[]> => {
    const run = inChat ?? (await chat(w, 'what did I tell you?'));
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

    /** A chat of a question, a tool-call row and an answer, then a later question and its answer, served once. */
    const later = async (w: World) => {
      const c = await chat(w, 'my flight is AI-101');
      const earlierRun = `run-${fx.newId()}`;
      const [tool, earlier] = await repo.appendMessages(c.sessionId, w.org, [
        { messageType: 'tool_call', content: '', createdAt: at(), updatedAt: at() } as never,
        { messageType: 'bot_response', content: 'Noted.', runId: earlierRun, createdAt: at(), updatedAt: at() } as never,
      ]);
      const [asked] = await repo.appendMessages(c.sessionId, w.org, [q('when does it leave?')]);
      const a = await answer(w, 'Flight AI-101 leaves at 9', [], { sessionId: c.sessionId, questionId: asked!._id });
      expect(await recall(w, [a.key]), 'before').to.deep.equal([a.key]);
      return { c, tool: tool!._id, earlier: earlier!._id, earlierRun, asked: asked!._id, a };
    };

    type Change = (w: World, x: Awaited<ReturnType<typeof later>>) => Promise<unknown>;
    const withdrawing: Array<[string, Change]> = [
        ['earlier question rewritten', (w, x) => repo.replaceMessage(x.c.questionId, w.org, q('my flight is BA-202'))],
        ['earlier question retired', (w, x) => repo.retireMessages(x.c.sessionId, w.org, [x.c.questionId], w.alice)],
        ['earlier answer rewritten', (w, x) => repo.replaceMessage(x.earlier, w.org, { messageType: 'bot_response', content: 'Noted: AI-101.', createdAt: at(), updatedAt: at() } as never)],
        ['earlier tool-call row retired', (w, x) => repo.retireMessages(x.c.sessionId, w.org, [x.tool], w.alice)],
        ['earlier answer deleted', (w, x) => repo.deleteMessages([x.earlier], w.org, undefined, x.c.sessionId)],
    ];
    for (const [what, change] of withdrawing) {
      it(`a row ahead of the answer changed withdraws it at the next recall: ${what}`, async () => {
        const w = world();
        await w.as(async () => {
          const x = await later(w);
          await change(w, x);
          expect(await recall(w, [x.a.key]), what).to.deep.equal([]);
        });
      });
    }

    const keeping: Array<[string, Change]> = [
        ['a row appended after it', (w, x) => repo.appendMessages(x.c.sessionId, w.org, [q('and the return?')])],
        ['a row after it rewritten', async (w, x) => {
          const [next] = await repo.appendMessages(x.c.sessionId, w.org, [q('and the return?')]);
          return repo.replaceMessage(next!._id, w.org, q('and the way back?'));
        }],
        ['a row after it retired', async (w, x) => {
          const [next] = await repo.appendMessages(x.c.sessionId, w.org, [q('and the return?')]);
          return repo.retireMessages(x.c.sessionId, w.org, [next!._id], w.alice);
        }],
        ['feedback on an earlier row', (w, x) => repo.appendFeedback(x.earlier, w.org, { isHelpful: true, feedbackProvider: w.alice })],
        ['a mark on an earlier answer', async (w, x) => {
          expect(await mark(w, x.c.sessionId, x.earlierRun, x.c.questionId, x.earlier)).to.equal(true);
        }],
        ['a mark on a later answer', async (w, x) => {
          const [next] = await repo.appendMessages(x.c.sessionId, w.org, [q('and the return?')]);
          await answer(w, 'The return is at 6', [], { sessionId: x.c.sessionId, questionId: next!._id });
        }],
    ];
    for (const [what, change] of keeping) {
      it(`not over-withdrawn, the answer is still served: ${what}`, async () => {
        const w = world();
        await w.as(async () => {
          const x = await later(w);
          await change(w, x);
          expect(await recall(w, [x.a.key]), what).to.deep.equal([x.a.key]);
        });
      });
    }

    for (const what of ['row ahead rewritten', 'question retired', 'answer 1 rewritten since its mark']) {
      it(`two hops: answer 2 given answer 1 is gone when ${what}`, async () => {
        const w = world();
        await w.as(async () => {
          const p = await said(w, 'my sister is called Mira');
          const c = await chat(w, 'hello');
          const [ask] = await repo.appendMessages(c.sessionId, w.org, [q('who is Mira?')]);
          const a1 = await answer(w, 'Your sister is Mira', [p.ref], { sessionId: c.sessionId, questionId: ask!._id });
          const a2 = await answer(w, 'Mira is your sister, as I said', [a1.ref, p.ref]);
          expect(await recall(w, [a2.key]), `${what}: before`).to.deep.equal([a2.key]);
          if (what === 'row ahead rewritten') await repo.replaceMessage(c.questionId, w.org, q('hi'));
          if (what === 'question retired') await repo.retireMessages(c.sessionId, w.org, [ask!._id], w.alice);
          if (what === 'answer 1 rewritten since its mark')
            await repo.replaceMessage(a1.answerId, w.org, { messageType: 'bot_response', content: 'Your sister is Mira', runId: a1.runId, createdAt: at(), updatedAt: at() } as never);
          expect(await recall(w, [a2.key]), what).to.deep.equal([]);
        });
      });
    }

    it("the shared conversation: a source the run's readers cannot all read keeps the answer out", async () => {
      const w = world();
      await w.as(async () => {
        const bob = fx.newId();
        const share = (sessionId: string) =>
          repo.setSharing({ kind: 'chat' }, sessionId, { isShared: true, sharedWith: [{ userId: bob, accessLevel: 'read' }], orgId: w.org });
        const shared = await chat(w, 'the offsite is in May');
        await share(shared.sessionId);
        const open = `passage:${await keyOf(w, shared.sessionId, shared.questionId)}:0-21`;
        const onOpen = await answer(w, 'The offsite is in May', [open], shared);
        // Bob reads this run's chat and the answer's, not the private chat the passage was said in.
        const hidden = await said(w, 'my salary is 90k');
        const [ask] = await repo.appendMessages(shared.sessionId, w.org, [q('my pay?')]);
        const onHidden = await answer(w, 'Your salary is 90k', [hidden.ref], { sessionId: shared.sessionId, questionId: ask!._id });
        const run = await chat(w, 'what did I tell you?');
        await share(run.sessionId);
        expect(await recall(w, [onOpen.key, onHidden.key], w.alice, run)).to.deep.equal([onOpen.key]);
      });
    });
  });

  describe('historyRevisions: the rows ahead of a message, in one read', () => {
    const revs = async (w: World, ids: string[]) =>
      new Map((await repo.historyRevisions(w.org, ids)).map(({ messageId, ...h }) => [messageId, h]));

    it('counts every row ahead, whatever its type, and moves for a rewrite, a retire (an empty row too) and a delete', async () => {
      const w = world();
      await w.as(async () => {
        const c = await chat(w, 'first');
        const [tool, answerRow, second] = await repo.appendMessages(c.sessionId, w.org, [
          { messageType: 'tool_call', content: '', createdAt: at(), updatedAt: at() } as never,
          { messageType: 'bot_response', content: 'one', createdAt: at(), updatedAt: at() } as never,
          q('second'),
        ]);
        const anchor = second!._id;
        expect((await revs(w, [c.questionId, anchor])).get(c.questionId)).to.deep.equal({ rows: 0, live: 0, revs: 0 });
        expect((await revs(w, [anchor])).get(anchor)).to.deep.equal({ rows: 3, live: 3, revs: 0 });
        await repo.replaceMessage(answerRow!._id, w.org, { messageType: 'bot_response', content: 'one, again', createdAt: at(), updatedAt: at() } as never);
        expect((await revs(w, [anchor])).get(anchor), 'rewrite').to.deep.equal({ rows: 3, live: 3, revs: 1 });
        await repo.retireMessages(c.sessionId, w.org, [tool!._id], w.alice);
        const retired = (await revs(w, [anchor])).get(anchor)!;
        expect(retired.rows, 'retired empty row').to.equal(3);
        expect(retired.live).to.equal(2);
        await repo.deleteMessages([answerRow!._id], w.org, undefined, c.sessionId);
        expect((await revs(w, [anchor])).get(anchor)?.rows, 'delete').to.equal(2);
      });
    });

    it('anchors in two conversations each count their own; another org\'s id and a malformed id are left out', async () => {
      const w = world();
      const other = world();
      const theirs = await other.as(async () => {
        const c = await chat(other, 'not yours');
        const [m] = await repo.appendMessages(c.sessionId, other.org, [q('still not yours')]);
        return m!._id;
      });
      await w.as(async () => {
        const one = await chat(w, 'a');
        const [oneB] = await repo.appendMessages(one.sessionId, w.org, [q('b')]);
        const two = await chat(w, 'c');
        const [twoB, twoC] = await repo.appendMessages(two.sessionId, w.org, [q('d'), q('e')]);
        const read = await revs(w, [oneB!._id, twoC!._id, twoB!._id, theirs, 'not-an-id']);
        expect([...read.keys()]).to.have.members([oneB!._id, twoB!._id, twoC!._id]);
        expect(read.get(oneB!._id)?.rows).to.equal(1);
        expect(read.get(twoC!._id)?.rows).to.equal(2);
      });
    });

    it('one call answers 50 anchors', async () => {
      const w = world();
      await w.as(async () => {
        const c = await chat(w, 'start');
        const rows = await repo.appendMessages(c.sessionId, w.org, Array.from({ length: 49 }, (_, i) => q(`m${i}`)));
        const ids = [c.questionId, ...rows.map((r) => r._id)];
        const read = await revs(w, ids);
        expect(ids.map((id) => read.get(id)?.rows)).to.deep.equal(ids.map((_, i) => i));
      });
    });

    it('a row keeps its seq and its contentRev never goes down under replace, retire and append', async () => {
      const w = world();
      await w.as(async () => {
        const c = await chat(w, 'first');
        const [a, b] = await repo.appendMessages(c.sessionId, w.org, [q('second'), q('third')]);
        const seqs = async () => new Map((await repo.listMessages(c.sessionId, { orgId: w.org })).map((r) => [r.dto._id, r.dto.seq]));
        const rev = async (id: string) => (await repo.currentPartVersions(w.org, [id]))[0]?.contentRev ?? -1;
        const before = await seqs();
        let last = await rev(a!._id);
        await repo.replaceMessage(a!._id, w.org, q('second, again'));
        expect(await rev(a!._id)).to.be.greaterThan(last);
        last = await rev(a!._id);
        await repo.appendMessages(c.sessionId, w.org, [q('fourth')]);
        await repo.retireMessages(c.sessionId, w.org, [b!._id], w.alice);
        expect(await rev(a!._id)).to.be.at.least(last);
        const after = await seqs();
        for (const id of [c.questionId, a!._id]) expect(after.get(id), 'seq kept').to.equal(before.get(id));
        // Nothing is inserted below an existing row: the new one is after every other.
        expect(Math.max(...[...after.values()].map(Number))).to.be.greaterThan(Math.max(...[...before.values()].map(Number)));
      });
    });
  });
}
