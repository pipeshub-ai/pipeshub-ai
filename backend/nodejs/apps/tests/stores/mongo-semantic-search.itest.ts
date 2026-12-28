/**
 * MongoSemanticSearchRepository against a real MongoDB, replica set and single server.
 *
 *   MONGO_IT_URI=mongodb://localhost:27017/?replicaSet=rs0 REPLICA_SET_AVAILABLE=true
 *   MONGO_IT_URI=mongodb://localhost:27017                 REPLICA_SET_AVAILABLE=false
 */
import 'reflect-metadata';
import { randomUUID } from 'crypto';
import { expect } from 'chai';
import mongoose from 'mongoose';
import sinon from 'sinon';
import { MongoService } from '../../src/libs/services/mongo.service';
import { MongoUnitOfWork } from '../../src/libs/repositories/mongo';
import { MongoSemanticSearchRepository } from '../../src/libs/repositories/semantic-search/mongo';
import Citation from '../../src/modules/enterprise_search/schema/citation.schema';
import EnterpriseSemanticSearch from '../../src/modules/enterprise_search/schema/search.schema';
import { describeSemanticSearchContract } from './contract/semantic-search.contract';
import { MongoCitationVerificationStore } from '../../src/libs/repositories/citation-verification/mongo';
import { CitationVerificationModel } from '../../src/modules/enterprise_search/schema/citation.verification.schema';
import { inOrg } from './pg-store-harness';
import { mostExamined } from './most-examined';
import { ServiceUnavailableError } from '../../src/libs/errors/http.errors';

function requireEnv(name: string): string {
  const value = process.env[name];
  if (!value) throw new Error(`${name} must be set for the MongoDB tests`);
  return value;
}

describe('MongoSemanticSearchRepository against a real MongoDB', function () {
  this.timeout(60000);
  const uri = requireEnv('MONGO_IT_URI');
  const rsFlag = requireEnv('REPLICA_SET_AVAILABLE');
  if (rsFlag !== 'true' && rsFlag !== 'false') {
    throw new Error(`REPLICA_SET_AVAILABLE must be true or false, got '${rsFlag}'`);
  }
  const dbName = `pipeshub_it_${randomUUID().slice(0, 8)}`;
  let mongo: MongoService;
  const repo = new MongoSemanticSearchRepository();
  const newId = () => new mongoose.Types.ObjectId().toHexString();

  before(async () => {
    mongo = new MongoService({ uri, db: dbName });
    await mongo.initialize(); // also sets strictQuery, as the app does
    // Collections must exist before a transaction touches them.
    await EnterpriseSemanticSearch.createCollection();
    await Citation.createCollection();
    await CitationVerificationModel.createCollection();
  });

  after(async () => {
    if (mongo?.isConnected()) {
      await mongo.getConnection().dropDatabase();
      await mongo.destroy();
    }
  });

  describeSemanticSearchContract({
    repo,
    uow: new MongoUnitOfWork(rsFlag === 'true'),
    newId,
    countHits: (ids) => Citation.countDocuments({ _id: { $in: ids } }),
    setCreatedAt: async (id, at) => {
      await EnterpriseSemanticSearch.collection.updateOne(
        { _id: new mongoose.Types.ObjectId(id) },
        { $set: { createdAt: at } },
      );
    },
    verifications: new MongoCitationVerificationStore(),
    transactional: rsFlag === 'true',
  });

  describe('a record redaction while a search is saved (Mongo, no transaction)', () => {
    it("a redaction that finds a hit's citation finds the search too: its entry for the record goes", async () => {
      const orgId = newId();
      const userId = newId();
      const insertMany = Citation.insertMany.bind(Citation);
      // The redaction runs just after the hits are written: it found the hit, and its last dropRecords runs now.
      const race = sinon.stub(Citation, 'insertMany').callsFake((async (...args: Parameters<typeof insertMany>) => {
        const written = await insertMany(...args);
        await repo.dropRecords(orgId, ['gone']);
        return written;
      }) as never);
      try {
        const created = await repo.create({
          orgId,
          userId,
          query: 'race',
          limit: 3,
          hits: [{ content: 'c', chunkIndex: 0, citationType: 'vector', metadata: { orgId, mimeType: 'text/plain', recordId: 'gone', recordName: 'n', origin: 'UPLOAD' } }],
          records: new Map([['gone', '{"name":"salaries.pdf"}'], ['kept', '{"name":"q3.pdf"}']]),
        });
        expect(race.calledOnce).to.equal(true);
        expect((await repo.findVisible(orgId, userId, created._id))!.records).to.deep.equal({ kept: '{"name":"q3.pdf"}' });
      } finally {
        race.restore();
      }
    });

    it('a search whose hits could not be written is not kept', async () => {
      const orgId = newId();
      const userId = newId();
      const failing = sinon.stub(Citation, 'insertMany').rejects(new Error('write failed'));
      try {
        let error: unknown;
        try {
          await repo.create({ orgId, userId, query: 'fails', limit: 3, hits: [{ content: 'c', chunkIndex: 0, citationType: 'vector', metadata: { orgId, mimeType: 'text/plain', recordId: 'r', recordName: 'n', origin: 'UPLOAD' } }], records: new Map() });
        } catch (e) {
          error = e;
        }
        expect(error).to.be.instanceOf(Error);
        expect(await EnterpriseSemanticSearch.countDocuments({ orgId, userId })).to.equal(0);
      } finally {
        failing.restore();
      }
    });
  });

  describe("a deleted record leaves the saved searches (Mongo)", () => {
    const searches = EnterpriseSemanticSearch.collection;
    const oid = (id: string) => new mongoose.Types.ObjectId(id);
    /** Searches as an older release saved them: without `recordKeys`. */
    const olderSearches = (orgId: string, n: number, records: (i: number) => Record<string, string>) =>
      searches.insertMany(
        Array.from({ length: n }, (_, i) => ({
          query: `q${i}`, limit: 5, orgId: oid(orgId), userId: oid(newId()), citationIds: [], records: records(i),
          isShared: false, sharedWith: [], isArchived: false, createdAt: new Date(0), updatedAt: new Date(0), __v: 0,
        })) as never[],
      );
    const listing = (orgId: string, id: string) =>
      searches.countDocuments({ orgId: oid(orgId), $or: [{ [`records.${id}`]: { $exists: true } }, { [`records.records/${id}`]: { $exists: true } }] });
    const examinedBy = (fn: () => Promise<unknown>) => mostExamined(mongo.getConnection(), 'searches', fn);

    before(async () => {
      await EnterpriseSemanticSearch.syncIndexes();
    });

    it('drops a record named by its graph document id from a search that lists it by its key', async () => {
      const orgId = newId();
      const userId = newId();
      const { _id } = await repo.create({ orgId, userId, query: 'q', limit: 1, records: new Map([['x', '{}'], ['kept', '{}']]) });
      expect(await repo.dropRecords(orgId, ['records/x'])).to.equal(1);
      expect((await repo.findVisible(orgId, userId, _id))!.records).to.deep.equal({ kept: '{}' });
    });

    it("reads only the searches that list it, not the organisation's", async () => {
      const orgId = newId();
      for (let i = 0; i < 400; i++) {
        await repo.create({ orgId, userId: newId(), query: 'q', limit: 1, records: new Map([[`r${i}`, '{}'], [`s${i}`, '{}'], ...(i < 150 ? [['often', '{}'] as const] : [])]) });
      }
      await repo.dropRecords(orgId, ['warm-up']);
      let changed = 0;
      const none = await examinedBy(async () => {
        changed = await repo.dropRecords(orgId, Array.from({ length: 200 }, (_, i) => `never-${i}`));
      });
      expect(changed).to.equal(0);
      // One index probe for each of the 200 records.
      expect(none).to.be.at.most(201);
      const some = await examinedBy(async () => {
        changed = await repo.dropRecords(orgId, ['r1', 's1', 'r2']);
      });
      expect(changed).to.equal(2);
      expect(some).to.be.at.most(10);
      // Listed by the organisation's first searches: MongoDB leaves the ids of an update for the index on `orgId` when both are named.
      const often = await examinedBy(async () => {
        changed = await repo.dropRecords(orgId, ['often']);
      });
      expect(changed).to.equal(150);
      expect(often).to.be.at.most(152);
    });

    it("cleans searches an older release saved, prepares each once, and leaves the others' time of change alone", async () => {
      const orgId = newId();
      await olderSearches(orgId, 1200, (i) => (i % 2 ? { gone: '{"name":"a"}', kept: '{}' } : { 'records/gone': '{"name":"a"}' }));
      await olderSearches(orgId, 5, () => ({ kept: '{}' }));
      await olderSearches(orgId, 1, () => ({}));
      expect(await repo.dropRecords(orgId, ['gone', 'never-listed'])).to.equal(1200);
      expect(await listing(orgId, 'gone')).to.equal(0);
      expect(await listing(orgId, 'kept')).to.equal(605);
      expect(await searches.countDocuments({ orgId: oid(orgId), updatedAt: new Date(0) })).to.equal(6);
      const again = await examinedBy(async () => {
        expect(await repo.dropRecords(orgId, ['gone'])).to.equal(0);
      });
      expect(again).to.be.at.most(2);
      // One saved later by an older release running beside this one.
      await olderSearches(orgId, 1, () => ({ 'records/kept': '{}' }));
      expect(await repo.dropRecords(orgId, ['kept'])).to.equal(606);
      expect(await listing(orgId, 'kept')).to.equal(0);
    });

    it('a call that runs out of time over older searches answers a 503, and the next one goes on from there', async () => {
      const orgId = newId();
      await olderSearches(orgId, 1600, () => ({ gone: '{}' }));
      const real = Date.now.bind(Date);
      let skipped = 0;
      const clock = sinon.stub(Date, 'now').callsFake(() => real() + (skipped += 9_000));
      let refused: unknown;
      try {
        await repo.dropRecords(orgId, ['gone']).catch((e: unknown) => { refused = e; });
      } finally {
        clock.restore();
      }
      expect(refused).to.be.instanceOf(ServiceUnavailableError);
      expect((refused as ServiceUnavailableError).metadata).to.deep.equal({ retryAfter: '1' });
      const left = await searches.countDocuments({ orgId: oid(orgId), recordKeys: { $exists: false } });
      expect(left, 'nothing was prepared, or everything').to.be.within(1, 1599);
      expect(await listing(orgId, 'gone'), 'cleaned before every search was prepared').to.equal(1600);
      expect(await repo.dropRecords(orgId, ['gone'])).to.equal(1600);
      expect(await listing(orgId, 'gone')).to.equal(0);
    });

    it('no read or change returns the keys', async () => {
      const orgId = newId();
      const userId = newId();
      const make = () => repo.create({ orgId, userId, query: 'keys', limit: 3, hits: [], records: new Map([['a', '{}']]) });
      const s = await make();
      const other = await make();
      const seen: unknown[] = [s];
      await inOrg(orgId, async () => {
        seen.push(
          await repo.findVisible(orgId, userId, s._id),
          await repo.findVisible(orgId, userId, s._id, { populateCitations: true }),
          await repo.listVisible(orgId, userId, { skip: 0, limit: 5 }),
          await repo.setSharing(s._id, { isShared: true, sharedWith: [{ userId: newId(), accessLevel: 'read' }] }),
          await repo.unshare(s._id, []),
          await repo.archive(s._id, userId),
          await repo.unarchive(orgId, userId, s._id),
          await repo.delete(orgId, userId, other._id),
        );
      });
      const stored = (await searches.findOne({ _id: oid(s._id) }))!;
      expect(stored.recordKeys, 'the case needs a stored key').to.have.length(1);
      expect(JSON.stringify(stored.recordKeys), 'an older release returns the field: no id in it').to.not.include('"a"');
      for (const answer of seen) {
        expect(answer).to.be.an('object');
        expect(JSON.stringify(answer)).to.not.include('recordKeys');
      }
    });
  });

  describe('row shape (Mongo)', () => {
    it('has the same key set and values as the lean row, ids as strings', async () => {
      const orgId = newId();
      const userId = newId();
      const created = await repo.create({
        orgId,
        userId,
        query: 'shape',
        limit: 3,
        hits: [],
        records: new Map([['a', 'b']]),
      });
      await inOrg(orgId, () => repo.setSharing(created._id, { isShared: true, shareLink: 'l', sharedWith: [{ userId: newId(), accessLevel: 'read' }] }));
      const lean = (await EnterpriseSemanticSearch.findById(created._id).lean())!;
      const dto = await repo.findVisible(orgId, userId, created._id);
      expect(Object.keys(dto!).sort()).to.deep.equal(Object.keys(lean).sort());
      expect(Object.keys(dto!.sharedWith[0]).sort()).to.deep.equal(Object.keys(lean.sharedWith[0]).sort());
      expect(JSON.parse(JSON.stringify(dto))).to.deep.equal(JSON.parse(JSON.stringify(lean)));
      expect(dto!.__v).to.be.a('number');
      // populated read: same as lean + populate
      const leanPop = (await EnterpriseSemanticSearch.findById(created._id)
        .populate({ path: 'citationIds', model: 'citation', select: '-__v' })
        .lean())!;
      const pop = await repo.findVisible(orgId, userId, created._id, { populateCitations: true });
      expect(JSON.parse(JSON.stringify(pop))).to.deep.equal(JSON.parse(JSON.stringify(leanPop)));
    });

    it('serialises a listed row like the document did', async () => {
      const orgId = newId();
      const userId = newId();
      const hitMeta = { orgId, mimeType: 'text/plain', recordId: 'r', recordName: 'n', origin: 'UPLOAD' };
      await repo.create({
        orgId,
        userId,
        query: 'list',
        limit: 3,
        hits: [{ content: 'c', chunkIndex: 0, citationType: 'vector', metadata: hitMeta }],
        records: new Map([['a', 'b']]),
      });
      const doc = (await EnterpriseSemanticSearch.findOne({ orgId, userId }))!;
      const { rows } = await repo.listVisible(orgId, userId, { skip: 0, limit: 5 });
      expect(JSON.parse(JSON.stringify(rows[0]))).to.deep.equal(JSON.parse(JSON.stringify(doc.toJSON())));
    });
  });
});
