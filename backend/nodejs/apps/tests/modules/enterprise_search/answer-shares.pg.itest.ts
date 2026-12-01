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
  });
}
