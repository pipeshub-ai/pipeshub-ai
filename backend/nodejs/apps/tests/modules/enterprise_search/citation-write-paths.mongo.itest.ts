/**
 * MEM-V2-CIT-1a (QA M1, H1, M2): every Mongoose write form keeps the citation rules of `citation-fields.ts` on a real
 * MongoDB: a chat citation is stored with no text, a malformed verification field is dropped and the citation kept.
 *
 *   MONGO_IT_URI=mongodb://localhost:27017/?replicaSet=rs0 mocha --no-config … this file
 * (in `test:itest`; a standalone server works too).
 */
import 'reflect-metadata';
import { expect } from 'chai';
import mongoose from 'mongoose';
import Citation from '../../../src/modules/enterprise_search/schema/citation.schema';

const URI = process.env.MONGO_IT_URI;
// Loosely typed: these writes send shapes the typed model forbids on purpose (malformed and chat-text fields).
const M = Citation as unknown as mongoose.Model<Record<string, unknown>>;
type Inserted = { insertedIds: Record<string, unknown> };
const HASH = 'sha256-n4bQgYhMfWWaL+qgxVrQFaO/TxsrC4Is0V1sFbDwCgg=';

const base = (sourceKind: string) => ({
  orgId: 'o1',
  mimeType: 'text/plain',
  recordId: 'chat-1',
  recordName: '',
  origin: 'chat',
  sourceKind,
  blockId: 'pv-1',
  quoteHash: HASH,
});
const chatDoc = (sourceKind = 'chat') => ({
  content: 'SECRET',
  chunkIndex: 0,
  citationType: 't',
  metadata: { ...base(sourceKind), quote: { exact: 'SECRET' }, blockText: 'SECRET', blockHash: {} },
});
const malformedRecord = () => ({
  content: 'kept',
  chunkIndex: 0,
  citationType: 't',
  metadata: { ...base('indexed'), recordName: 'n', span: 'x', quote: 'q', blockHash: {}, quoteHash: 'deadbeef' },
});

/** What a chat citation must look like after any write: references and hashes, no text. */
async function expectTextFree(id: unknown): Promise<void> {
  const raw = (await Citation.collection.findOne({ _id: id as mongoose.Types.ObjectId }))!;
  expect(raw.content ?? '').to.equal('');
  expect(raw.metadata).to.not.have.any.keys('quote', 'blockText', 'blockHash', 'recordName');
  expect(raw.metadata).to.include({ sourceKind: 'chat', blockId: 'pv-1', quoteHash: HASH });
  expect(JSON.stringify(raw)).to.not.include('SECRET');
}

async function expectMalformedDropped(id: unknown): Promise<void> {
  const raw = (await Citation.collection.findOne({ _id: id as mongoose.Types.ObjectId }))!;
  expect(raw.content).to.equal('kept');
  expect(raw.metadata).to.not.have.any.keys('span', 'quote', 'blockHash', 'quoteHash');
  expect(raw.metadata).to.include({ blockId: 'pv-1' });
}

/** A stored record citation that an update then turns into, or writes text onto, a chat citation. */
async function seed(): Promise<mongoose.Types.ObjectId> {
  const [d] = await M.insertMany([
    { content: 'x', chunkIndex: 0, citationType: 't', metadata: { ...base('indexed'), recordName: 'n' } },
  ]);
  return d!._id as mongoose.Types.ObjectId;
}

(URI ? describe : describe.skip)('citation write paths on MongoDB (MEM-V2-CIT-1a)', function () {
  this.timeout(60_000);

  before(async () => {
    await mongoose.connect(URI!, { dbName: `cit1a_${Date.now()}` });
    await Citation.init();
  });
  after(async () => {
    await mongoose.connection.db?.dropDatabase();
    await mongoose.disconnect();
  });

  describe('inserts', () => {
    it('save (new + save), with a chat kind in any case', async () => {
      const d = await new Citation(chatDoc(' Chat ')).save();
      await expectTextFree(d._id);
    });
    it('create', async () => {
      const d = await M.create(chatDoc());
      await expectTextFree(d._id);
    });
    it('insertMany', async () => {
      const [d] = await M.insertMany([chatDoc()]);
      await expectTextFree(d!._id);
    });
    it('insertMany lean', async () => {
      const r = (await M.insertMany([chatDoc()], { lean: true, rawResult: true })) as unknown as Inserted;
      await expectTextFree(Object.values(r.insertedIds)[0]);
    });
    it('bulkWrite insertOne', async () => {
      const r = await M.bulkWrite([{ insertOne: { document: chatDoc() as never } }]);
      await expectTextFree(Object.values(r.insertedIds)[0]);
    });
    it('find, set and save', async () => {
      const id = await seed();
      const d = (await M.findById(id))!;
      d.set('metadata.sourceKind', 'chat');
      d.set('content', 'SECRET');
      d.set('metadata.quote', { exact: 'SECRET' });
      await d.save();
      await expectTextFree(id);
    });
    it('a malformed field: save, insertMany, lean insertMany and bulkWrite keep the citation and drop the field', async () => {
      const ids = [
        (await new Citation(malformedRecord()).save())._id,
        (await M.insertMany([malformedRecord()]))[0]!._id,
        Object.values(((await M.insertMany([malformedRecord()], { lean: true, rawResult: true })) as unknown as Inserted).insertedIds)[0],
        Object.values((await M.bulkWrite([{ insertOne: { document: malformedRecord() as never } }])).insertedIds)[0],
      ];
      for (const id of ids) await expectMalformedDropped(id);
    });
  });

  describe('updates and replacements', () => {
    const toChat = { $set: { content: 'SECRET', metadata: chatDoc().metadata } };
    const replacement = () => chatDoc();

    for (const [name, run] of [
      ['updateOne', (id: unknown) => M.updateOne({ _id: id }, toChat)],
      ['updateOne with runValidators', (id: unknown) => M.updateOne({ _id: id }, toChat, { runValidators: true })],
      ['updateMany', (id: unknown) => M.updateMany({ _id: id }, toChat)],
      ['findOneAndUpdate', (id: unknown) => M.findOneAndUpdate({ _id: id }, toChat)],
      ['replaceOne', (id: unknown) => M.replaceOne({ _id: id }, replacement())],
      ['findOneAndReplace', (id: unknown) => M.findOneAndReplace({ _id: id }, replacement())],
      ['bulkWrite updateOne', (id: unknown) => M.bulkWrite([{ updateOne: { filter: { _id: id }, update: toChat as never } }])],
      ['bulkWrite updateMany', (id: unknown) => M.bulkWrite([{ updateMany: { filter: { _id: id }, update: toChat as never } }])],
      ['bulkWrite replaceOne', (id: unknown) => M.bulkWrite([{ replaceOne: { filter: { _id: id }, replacement: replacement() as never } }])],
      ['dotted $set naming the kind', (id: unknown) =>
        M.updateOne({ _id: id }, { $set: { 'metadata.sourceKind': 'chat', content: 'SECRET', 'metadata.quote': { exact: 'SECRET' }, 'metadata.blockText': 'SECRET' } })],
    ] as const) {
      it(`${name} stores a chat citation with no text`, async () => {
        const id = await seed();
        await run(id);
        await expectTextFree(id);
      });
    }

    it('turning a record citation that holds text into a chat citation clears that text (QA r2 N2)', async () => {
      const [d] = await M.insertMany([
        {
          content: 'SECRET',
          chunkIndex: 0,
          citationType: 't',
          metadata: { ...base('indexed'), recordName: 'n', quote: { exact: 'SECRET' }, blockText: 'SECRET' },
        },
      ]);
      await M.updateOne({ _id: d!._id }, { $set: { 'metadata.sourceKind': 'chat' } });
      await expectTextFree(d!._id);
      const [e] = await M.insertMany([
        { content: 'SECRET', chunkIndex: 0, citationType: 't', metadata: { ...base('indexed'), recordName: 'n', blockText: 'SECRET' } },
      ]);
      await M.bulkWrite([{ updateOne: { filter: { _id: e!._id }, update: { $set: { 'metadata.sourceKind': 'chat' } } } }]);
      await expectTextFree(e!._id);
    });

    it('a dotted chat conversion run with validators passes and leaves no text or name (review)', async () => {
      const [d] = await M.insertMany([
        { content: 'SECRET', chunkIndex: 0, citationType: 't', metadata: { ...base('indexed'), recordName: 'SECRET', quote: { exact: 'SECRET' } } },
      ]);
      await M.updateOne({ _id: d!._id }, { $set: { 'metadata.sourceKind': 'chat' } }, { runValidators: true });
      await expectTextFree(d!._id);
    });

    it('an operator-free partial update keeps the stored metadata (review)', async () => {
      const id = await seed();
      await M.updateOne({ _id: id }, { citationType: 'changed' });
      const raw = (await Citation.collection.findOne({ _id: id }))!;
      expect(raw.citationType).to.equal('changed');
      expect(raw.metadata).to.include({ orgId: 'o1', recordId: 'chat-1', recordName: 'n' });
    });

    it('refuses $rename into the text and a name written without the kind (review)', async () => {
      const id = await seed();
      const refused = async (work: Promise<unknown>) => work.then(() => false, () => true);
      expect(await refused(M.updateOne({ _id: id }, { $rename: { 'metadata.blockId': 'content' } }).exec())).to.equal(true);
      expect(await refused(M.updateOne({ _id: id }, { $set: { 'metadata.recordName': 'SECRET' } }).exec())).to.equal(true);
      expect(JSON.stringify(await Citation.collection.findOne({ _id: id }))).to.not.include('SECRET');
    });

    it('refuses every upsert, so no filter text can reach a new chat citation (review)', async () => {
      const refused = async (work: Promise<unknown>) => work.then(() => false, () => true);
      const insert = { $setOnInsert: { 'metadata.sourceKind': 'chat', chunkIndex: 0, citationType: 't' } };
      for (const filter of [{ content: 'SECRET' }, { $and: [{ content: 'SECRET' }, { chunkIndex: 0 }] }, { $or: [{ 'metadata.recordName': 'SECRET' }] }]) {
        expect(await refused(M.updateOne(filter, insert, { upsert: true }).exec()), JSON.stringify(filter)).to.equal(true);
        expect(
          await refused(M.bulkWrite([{ updateOne: { filter: filter as never, update: insert as never, upsert: true } }])),
          JSON.stringify(filter),
        ).to.equal(true);
      }
      expect(await Citation.collection.countDocuments({ citationType: 't', 'metadata.sourceKind': 'chat', 'metadata.orgId': { $exists: false } })).to.equal(0);
      expect(JSON.stringify(await Citation.collection.find({ 'metadata.orgId': { $exists: false } }).toArray())).to.not.include('SECRET');
    });

    it('cleans a document passed to a lean insertMany or to bulkWrite with validation skipped (review)', async () => {
      const lean = (await M.insertMany([new Citation(chatDoc())], { lean: true, rawResult: true })) as unknown as Inserted;
      await expectTextFree(Object.values(lean.insertedIds)[0]);
      const bulk = await M.bulkWrite([{ insertOne: { document: new Citation(chatDoc()) as never } }], { skipValidation: true } as never);
      await expectTextFree(Object.values(bulk.insertedIds)[0]);
      const id = await seed();
      const replacement = new Citation({ ...chatDoc(), _id: id });
      await M.bulkWrite([{ replaceOne: { filter: { _id: id }, replacement: replacement as never } }], { skipValidation: true } as never);
      await expectTextFree(id);
    });

    it('a plain key beside an operator is a $set key: text without the kind is refused (review)', async () => {
      const id = await seed();
      const refused = await M.updateOne({ _id: id }, { content: 'SECRET', $inc: { chunkIndex: 1 } } as never).exec().then(() => false, () => true);
      expect(refused).to.equal(true);
      expect(JSON.stringify(await Citation.collection.findOne({ _id: id }))).to.not.include('SECRET');
    });

    it('refuses text written without naming the kind, and changes nothing', async () => {
      const id = await seed();
      const refused = async (work: Promise<unknown>) => work.then(() => false, () => true);
      expect(await refused(M.updateOne({ _id: id }, { $set: { 'metadata.quote': { exact: 'SECRET' } } }).exec())).to.equal(true);
      expect(await refused(M.bulkWrite([{ updateOne: { filter: { _id: id }, update: { $set: { content: 'SECRET' } } } }]))).to.equal(true);
      expect(await refused(M.updateOne({ _id: id }, [{ $set: { content: 'SECRET' } }], { updatePipeline: true } as never).exec())).to.equal(true);
      const raw = (await Citation.collection.findOne({ _id: id }))!;
      expect(JSON.stringify(raw)).to.not.include('SECRET');
    });

    it('an update of the deletion fields passes unchanged (what the repositories send today)', async () => {
      const id = await seed();
      await M.updateMany({ _id: id }, { $set: { isDeleted: true } }, { strict: false });
      expect((await Citation.collection.findOne({ _id: id }))!.isDeleted).to.equal(true);
    });
  });
});
