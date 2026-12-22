/**
 * The hidden-answer privacy path on PostgreSQL, with every Mongoose entry point trapped: an answer's share and its asks,
 * the reader check's closure store (kept closures, share marks) and the reads of the rows a run wrote all go through
 * the conversation repository, never a model.
 *
 *   PG_TEST_BINS=… PG_TEST_PGBOUNCER=… PG_TEST_MIGRATE_PYTHON=… npm run test:pg-harness
 */
import 'reflect-metadata';
import { expect } from 'chai';
import mongoose from 'mongoose';
import sinon from 'sinon';
import { PgConversationRepository } from '../../../src/libs/repositories/conversation/pg';
import { PgUnitOfWork } from '../../../src/libs/repositories/pg';
import { getConversationRepository, setConversationRepository } from '../../../src/libs/repositories/conversation';
import type { MessageDto } from '../../../src/libs/repositories/conversation';
import { repositoryClosureStore } from '../../../src/modules/enterprise_search/services/conversation/privacy/visibility';
import { PgStack, haveStack, inOrg, newId, startPgStack, PG_BINS } from '../../stores/pg-store-harness';

const suite = haveStack ? describe : describe.skip;

const MODEL_STATICS = [
  'find', 'findOne', 'findById', 'findOneAndUpdate', 'findOneAndReplace', 'updateOne', 'updateMany', 'insertMany',
  'create', 'aggregate', 'countDocuments', 'deleteOne', 'deleteMany', 'bulkWrite', 'exists', 'distinct', 'hydrate',
] as const;

function trapMongoose(sandbox: sinon.SinonSandbox): void {
  const refuse = (what: string) => () => {
    throw new Error(`Mongoose called on PostgreSQL: ${what}`);
  };
  for (const name of MODEL_STATICS) sandbox.stub(mongoose.Model, name).callsFake(refuse(`Model.${name}`) as never);
  sandbox.stub(mongoose.Model.prototype, 'save').callsFake(refuse('Model#save') as never);
  sandbox.stub(mongoose, 'startSession').callsFake(refuse('startSession') as never);
}

for (const bin of PG_BINS.length ? PG_BINS : ['none']) {
  suite(`answer shares and closures on PostgreSQL, no Mongoose (${bin})`, function () {
    this.timeout(120_000);
    let stack: PgStack;
    const sandbox = sinon.createSandbox();
    const before0 = process.env.DOC_STORE;

    before(async () => {
      stack = await startPgStack(bin, 'answer_shares');
      process.env.DOC_STORE = 'postgres';
      setConversationRepository(new PgConversationRepository());
      trapMongoose(sandbox);
    });
    after(async () => {
      sandbox.restore();
      setConversationRepository();
      if (before0 === undefined) delete process.env.DOC_STORE;
      else process.env.DOC_STORE = before0;
      await stack?.stop();
    });

    it('a share, its asks, the closure store and the rows of a run', async () => {
      const org = newId(), dana = newId(), bob = newId();
      await inOrg(org, async () => {
        const repo = getConversationRepository();
        const s = await repo.openSession(
          { orgId: org, userId: dana, initiator: dana, title: 'c', lastActivityAt: Date.now(), status: 'Complete', sessionType: 'chat' },
          { messageType: 'user_query', content: 'When is the launch?', createdAt: new Date(), updatedAt: new Date() },
        );
        const [a] = (await repo.appendMessages(s._id, org, [
          { messageType: 'bot_response', content: 'On the 3rd.', requestedBy: dana, runId: 'run-1', createdAt: new Date(), updatedAt: new Date() } as never,
        ])) as [MessageDto];
        const ref = { orgId: org, sessionId: s._id, messageId: a._id };
        const ver = a.labelVer as string;
        expect(await repo.addShareRequest(ref, ver, { by: bob, at: new Date(), ver, state: 'open' }, null)).to.equal(true);
        const consent = { by: dana, at: new Date(), ver, scope: 'everyone' as const };
        expect(await repo.setAnswerConsent(ref, { labelVer: ver, expected: null, consent, covers: 'everyone' })).to.deep.equal([bob]);

        const store = repositoryClosureStore();
        const marks = await store.shares(org, [s._id]);
        expect(marks.map((m) => m._id)).to.deep.equal([a._id]);
        const key = `${a._id}@${ver}`;
        const closure = {
          _id: key, orgId: org, sessionId: s._id, rowId: a._id, ver, rev: 1, self: {}, add: {}, chain: [], folded: [], size: 0,
          spans: [], pub: { self: false, below: false, rows: [], chats: [] }, shares: {}, digest: 'd', at: new Date(),
        };
        await store.put(org, [closure as never]);
        expect((await repo.listAnswerClosures(org, [key])).get(key)?.digest, 'kept').to.equal('d');
        expect((await repo.listMessagesOfRuns(org, [s._id], ['run-1'])).map((r) => r._id)).to.deep.equal([a._id]);
        expect(await repo.clearAnswerConsent(ref)).to.have.nested.property('consent.scope', 'everyone');
      });
    });

    /** A chat with one answer by its owner, as a turn leaves it. */
    const chatWithAnswer = async (org: string, owner: string) => {
      const repo = getConversationRepository();
      const s = await repo.openSession(
        { orgId: org, userId: owner, initiator: owner, title: 'c', lastActivityAt: Date.now(), status: 'Complete', sessionType: 'chat' },
        { messageType: 'user_query', content: 'q', createdAt: new Date(), updatedAt: new Date() },
      );
      const [a] = (await repo.appendMessages(s._id, org, [
        { messageType: 'bot_response', content: 'v1', requestedBy: owner, createdAt: new Date(), updatedAt: new Date() } as never,
      ])) as [MessageDto];
      return { s, a, repo };
    };
    const closureOf = (org: string, sessionId: string, rowId: string, ver: string) => ({
      _id: `${rowId}@${ver}`, orgId: org, sessionId, rowId, ver, rev: 1, self: {}, add: {}, chain: [], folded: [], size: 0,
      spans: [], pub: { self: false, below: false, rows: [], chats: [] }, shares: {}, digest: 'd', at: new Date(),
    });

    // The reader check saves closures in a unit of its own; one that waited on a lock another unit holds on the chat would
    // hold the read up until the lock timeout. A turn takes its stamps with an update of the counter, which leaves the
    // chat's key alone, so a closure of that chat is saved meanwhile.
    it('a closure is saved while a turn holds its chat for its stamps, without waiting', async () => {
      const org = newId(), owner = newId();
      await inOrg(org, async () => {
        const { s, a, repo } = await chatWithAnswer(org, owner);
        let release!: () => void;
        const held = new Promise<void>((r) => (release = r));
        let holding!: () => void;
        const isHolding = new Promise<void>((r) => (holding = r));
        const turn = new PgUnitOfWork().run(async (tx) => {
          await repo.reserveChangeRevs(s._id, org, 1, tx);
          holding();
          await held;
        });
        await isHolding;
        const started = Date.now();
        await repo.saveAnswerClosures(org, [closureOf(org, s._id, a._id, a.labelVer as string) as never]);
        const took = Date.now() - started;
        release();
        await turn;
        expect(took, 'the save did not wait on the turn').to.be.below(2000);
        expect((await repo.listAnswerClosures(org, [`${a._id}@${a.labelVer}`])).size).to.equal(1);
      });
    });

    // Every row write takes the chat's lock before its rows'. A unit that appended (so holds the chat) and then rewrites
    // an answer must not meet a replacement, removal or share of that answer that took the row first and now waits on
    // the chat: that is a deadlock PostgreSQL breaks by aborting one unit (counted, then retried by the unit).
    it('a unit that appends then rewrites an answer never deadlocks with a replacement, removal or share of it', async () => {
      const org = newId(), owner = newId();
      const deadlocks = async (): Promise<number> =>
        Number((await stack.admin((c) => c.query('SELECT deadlocks FROM pg_stat_database WHERE datname = current_database()'))).rows[0].deadlocks);
      const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));
      await inOrg(org, async () => {
        const before = await deadlocks();
        const rewrite = (repo: ReturnType<typeof getConversationRepository>, id: string, content: string, tx?: never) =>
          repo.replaceMessage(id, org, { messageType: 'bot_response', content, requestedBy: owner, createdAt: new Date(), updatedAt: new Date() } as never, tx);
        const others: Array<(repo: ReturnType<typeof getConversationRepository>, s: { _id: string }, a: MessageDto) => Promise<unknown>> = [
          (repo, _s, a) => rewrite(repo, a._id, 'other'),
          (repo, s, a) => repo.retireMessages(s._id, org, [a._id], owner),
          (repo, s, a) => {
            const ver = a.labelVer as string;
            return repo.setAnswerConsent({ orgId: org, sessionId: s._id, messageId: a._id }, { labelVer: ver, expected: null, consent: { by: owner, at: new Date(), ver, scope: 'everyone' }, covers: 'everyone' });
          },
        ];
        for (const other of others) {
          const { s, a, repo } = await chatWithAnswer(org, owner);
          const first = new PgUnitOfWork().run(async (tx) => {
            await repo.appendMessages(s._id, org, [{ messageType: 'user_query', content: 'q2', createdAt: new Date(), updatedAt: new Date() } as never], tx);
            await sleep(300); // holds the chat while the other write takes the answer
            await rewrite(repo, a._id, 'mine', tx as never).catch(() => null);
          });
          await sleep(100);
          await Promise.all([first, other(repo, s, a).catch(() => null)]);
        }
        expect((await deadlocks()) - before, 'deadlocks PostgreSQL broke').to.equal(0);
      });
    });

    // A share and a regeneration of the same answer, at once: each locks the answer row, then the chat, so neither
    // deadlocks the other, and the share holds only if it was made on the version that is still current.
    it('a share and a regeneration of one answer at once leave it shared only at its current version', async () => {
      const org = newId(), owner = newId();
      await inOrg(org, async () => {
        for (let round = 0; round < 5; round += 1) {
          const { a, repo } = await chatWithAnswer(org, owner);
          const ref = { orgId: org, sessionId: a.sessionId as string, messageId: a._id };
          const ver = a.labelVer as string;
          const [shared, replaced] = await Promise.allSettled([
            repo.setAnswerConsent(ref, { labelVer: ver, expected: null, consent: { by: owner, at: new Date(), ver, scope: 'everyone' }, covers: 'everyone' }),
            repo.replaceMessage(a._id, org, { messageType: 'bot_response', content: `v2-${round}`, requestedBy: owner, createdAt: new Date(), updatedAt: new Date() } as never),
          ]);
          expect(replaced.status, 'the regeneration lands').to.equal('fulfilled');
          expect(shared.status, 'the share is refused or lands, never fails').to.equal('fulfilled');
          const now = (await repo.findMessage(a.sessionId as string, org, a._id)) as MessageDto & { consent?: { ver?: string } };
          expect(now.labelVer).to.not.equal(ver);
          expect(now.consent?.ver ?? now.labelVer, 'a share names the current version, or there is none').to.equal(now.labelVer);
        }
      });
    });
  });
}
