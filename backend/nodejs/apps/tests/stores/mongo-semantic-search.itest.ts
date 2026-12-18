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
