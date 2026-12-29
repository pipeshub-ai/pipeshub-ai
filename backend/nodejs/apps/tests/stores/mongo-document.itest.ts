/**
 * MongoDocumentRepository against a real MongoDB (standalone and replica set).
 *
 *   MONGO_IT_URI=mongodb://localhost:27017/?replicaSet=rs0 REPLICA_SET_AVAILABLE=true
 *   MONGO_IT_URI=mongodb://localhost:27017                 REPLICA_SET_AVAILABLE=false
 */
import 'reflect-metadata';
import { randomUUID } from 'crypto';
import { expect } from 'chai';
import mongoose from 'mongoose';
import sinon from 'sinon';
import { BadRequestError } from '../../src/libs/errors/http.errors';
import { MongoService } from '../../src/libs/services/mongo.service';
import { MongoDocumentRepository } from '../../src/libs/repositories/document/mongo';
import { DocumentModel } from '../../src/modules/storage/schema/document.schema';
import { describeDocumentContract } from './contract/document.contract';
import { describeIngestUploadContract } from './contract/ingest-upload.contract';
import { mostExamined } from './most-examined';

function requireEnv(name: string): string {
  const value = process.env[name];
  if (!value) throw new Error(`${name} must be set for the MongoDB tests`);
  return value;
}

describe('MongoDocumentRepository against a real MongoDB', function () {
  this.timeout(60000);
  const uri = requireEnv('MONGO_IT_URI');
  const rsFlag = requireEnv('REPLICA_SET_AVAILABLE');
  if (rsFlag !== 'true' && rsFlag !== 'false') {
    throw new Error(`REPLICA_SET_AVAILABLE must be true or false, got '${rsFlag}'`);
  }
  const dbName = `pipeshub_it_${randomUUID().slice(0, 8)}`;
  let mongo: MongoService;

  before(async () => {
    mongo = new MongoService({ uri, db: dbName });
    await mongo.initialize();
    // Connecting starts building the indexes in the background. syncIndexes() takes an index that is still being built for a
    // finished one, so that build has to end before a test drops an index and builds it again.
    await DocumentModel.init();
    await DocumentModel.createCollection();
    await DocumentModel.syncIndexes();
  });

  after(async () => {
    if (mongo?.isConnected()) {
      await mongo.getConnection().dropDatabase();
      await mongo.destroy();
    }
  });

  describeIngestUploadContract(new MongoDocumentRepository(), () => String(new mongoose.Types.ObjectId()));

  describeDocumentContract({
    repo: new MongoDocumentRepository(),
    newId: () => String(new mongoose.Types.ObjectId()),
    setHiddenState: async (orgId, id, state) => {
      const r = await DocumentModel.collection.updateOne(
        { _id: new mongoose.Types.ObjectId(id), orgId: new mongoose.Types.ObjectId(orgId) },
        { $set: { writeSeq: state.writeSeq, writers: state.writers } },
      );
      if (r.matchedCount !== 1) throw new Error(`no row ${id} to set the write state on`);
    },
    getHiddenState: async (orgId, id) => {
      const raw = await DocumentModel.collection.findOne({
        _id: new mongoose.Types.ObjectId(id),
        orgId: new mongoose.Types.ObjectId(orgId),
      });
      return { writeSeq: raw?.writeSeq as number, writers: raw?.writers as { t: string; until: number }[] };
    },
  });

  describe("a connector's rows", () => {
    const repo = new MongoDocumentRepository();
    const oid = () => new mongoose.Types.ObjectId();
    const tag = (id: string) => [{ key: 'connectorId', value: id }];
    const rowsOf = (orgId: mongoose.Types.ObjectId, n: number, fields: (i: number) => Record<string, unknown>) =>
      DocumentModel.collection.insertMany(
        Array.from({ length: n }, (_, i) => ({
          orgId, documentName: `record_${i}`, isVersionedFile: false, storageVendor: 's3', isDeleted: false, ...fields(i),
        })),
      );
    const scopeOf = (orgId: mongoose.Types.ObjectId, id: string) => ({
      connectorId: id,
      prefixes: [`${orgId}/PipesHub/records/${id}`, `${orgId}/PipesHub/WebConnector/${id}`],
    });
    const examinedBy = (fn: () => Promise<unknown>) => mostExamined(mongo.getConnection(), 'documents', fn);

    it("reads and removes them without reading the organisation's other rows", async () => {
      const org = oid();
      await rowsOf(org, 6000, (i) => ({ documentPath: `${org}/PipesHub/records/busy/${i}`, customMetadata: tag('busy') }));
      await rowsOf(org, 30, (i) => ({
        documentPath: i % 2 ? `${org}/PipesHub/records/small/${i}` : `${org}/PipesHub/uploads`,
        customMetadata: i % 3 ? tag('small') : [],
      }));
      for (const id of ['small', 'gone']) {
        const scope = scopeOf(org, id);
        const examined = await examinedBy(async () => {
          await repo.pageByConnector(String(org), scope, undefined, 500);
          await repo.pageConnectorDocuments(String(org), scope, undefined, 500);
          for await (const row of repo.streamTaggedOutsidePrefixes(String(org), scope)) expect(row).to.exist;
          await repo.deleteByConnector(String(org), scope);
        });
        expect(examined, id).to.be.at.most(100);
      }
      // Untagged uploads (i = 0, 6, ...) are nobody's: they are in no folder of the connector.
      expect(await DocumentModel.collection.countDocuments({ orgId: org })).to.equal(6000 + 5);
    });

    it('no statement reads or removes more than one batch, however many rows there are', async () => {
      const org = oid();
      // More than two batches of each kind: tagged, and only filed in a folder.
      await rowsOf(org, 4500, (i) => ({ documentPath: `${org}/PipesHub/records/big/${i % 7}`, customMetadata: tag('big') }));
      await rowsOf(org, 4500, (i) => ({ documentPath: `${org}/PipesHub/records/big/${i % 7}` }));
      const scope = scopeOf(org, 'big');
      let removed = 0;
      const examined = await examinedBy(async () => {
        removed = await repo.deleteByConnector(String(org), scope);
      });
      expect(removed).to.equal(9000);
      expect(examined).to.be.at.most(4001);
      expect(await DocumentModel.collection.countDocuments({ orgId: org })).to.equal(0);
    });

    it("finds every row outside the connector's folders, however many batches they fill", async () => {
      const org = oid();
      // Every upload to a knowledge base is one: its files are named by nothing else, so a missed row strands them.
      await rowsOf(org, 4100, (i) => ({
        documentPath: i % 41 ? `${org}/PipesHub/uploads/${i % 7}` : `${org}/PipesHub/records/kb/${i}`,
        customMetadata: tag('kb'),
      }));
      const scope = scopeOf(org, 'kb');
      const ids = new Set<string>();
      for await (const r of repo.streamTaggedOutsidePrefixes(String(org), scope)) ids.add(r._id);
      expect(ids.size).to.equal(4000);
    });

    it('works the same while the tag index is not built yet', async () => {
      const org = oid();
      await rowsOf(org, 50, (i) => ({
        documentPath: i % 2 ? `${org}/PipesHub/records/c/${i}` : `${org}/PipesHub/uploads`,
        customMetadata: tag(i % 5 ? 'c' : 'other'),
      }));
      const scope = scopeOf(org, 'c');
      const all = async () => {
        const ids: string[] = [];
        let after: string | undefined;
        for (;;) {
          const page = await repo.pageByConnector(String(org), scope, after, 7);
          ids.push(...page.rows.map((r) => r._id));
          if (page.next === null) return ids.sort();
          after = page.next;
        }
      };
      const elsewhere = async () => {
        const ids: string[] = [];
        for await (const r of repo.streamTaggedOutsidePrefixes(String(org), scope)) ids.push(r._id);
        return ids;
      };
      const [listed, streamed] = [await all(), await elsewhere()];
      expect(listed).to.have.length(45);
      expect(streamed).to.have.length(20);
      const firstPage = await repo.pageByConnector(String(org), scope, undefined, 7);
      await DocumentModel.collection.dropIndex('orgId_1_customMetadata.key_1_customMetadata.value_1__id_1');
      try {
        expect(await all()).to.deep.equal(listed);
        expect(await elsewhere()).to.deep.equal(streamed);
        // A walk begun with the index goes on without it.
        const rest = await repo.pageByConnector(String(org), scope, firstPage.next!, 100);
        expect([...firstPage.rows, ...rest.rows].map((r) => r._id).sort()).to.deep.equal(listed);
        expect(await repo.deleteByConnector(String(org), scope)).to.equal(45);
        expect(await DocumentModel.collection.countDocuments({ orgId: org })).to.equal(5);
      } finally {
        await DocumentModel.createIndexes();
      }
    });

    it('a row handed over to another connector after it was read stays', async () => {
      const org = oid();
      await rowsOf(org, 3, (i) => ({ documentPath: `${org}/PipesHub/records/from/${i}`, customMetadata: tag('from') }));
      const shared = (await DocumentModel.collection.findOne({ orgId: org }))!._id;
      const remove = sinon.stub(DocumentModel.collection, 'deleteMany').callsFake((async (...args: unknown[]) => {
        await DocumentModel.collection.updateOne(
          { _id: shared },
          { $set: { documentPath: `${org}/PipesHub/records/to/x`, customMetadata: tag('to') } },
        );
        return remove.wrappedMethod.apply(DocumentModel.collection, args as never);
      }) as never);
      try {
        expect(await repo.deleteByConnector(String(org), scopeOf(org, 'from'))).to.equal(2);
      } finally {
        remove.restore();
      }
      expect((await DocumentModel.collection.find({ orgId: org }).toArray()).map((r) => String(r._id))).to.deep.equal([String(shared)]);
    });

    it("refuses a cursor that is not its own, an older release's document id included", async () => {
      const org = String(oid());
      const scope = { connectorId: 'c', prefixes: [`${org}/PipesHub/records/c`] };
      const json = (v: unknown) => Buffer.from(JSON.stringify(v)).toString('base64url');
      for (const after of [String(oid()), 'x', json(['t']), json(['t', 'zz']), json(['f', -1]), json(['f', 0, String(oid())]), json({ $gt: '' })]) {
        const refused = await repo.pageByConnector(org, scope, after, 5).then(() => undefined, (e: unknown) => e);
        expect(refused, after).to.be.instanceOf(BadRequestError);
      }
      const folder = await repo.pageConnectorDocuments(org, scope, 'x', 5, 'a/b').then(() => undefined, (e: unknown) => e);
      expect(folder).to.be.instanceOf(BadRequestError);
    });
  });

  it("a keyed create waits for its own unique index, not for the collection's others", async () => {
    // Another index of the collection cannot be built (here its name is taken), so Model.init() rejects for good.
    const db = mongo.getConnection().useDb(`pipeshub_it_${randomUUID().slice(0, 8)}`, { useCache: false });
    const uploadKeys = async () =>
      (await Model.collection.indexes()).filter((i) => 'idempotencyKey' in i.key && i.unique).map((i) => i.name!);
    await db.collection('documents').createIndex({ x: 1 }, { name: 'orgId_1_customMetadata.key_1_customMetadata.value_1__id_1' });
    const Model = db.model('Document', DocumentModel.schema);
    try {
      const init = await Model.init().then(() => 'built', () => 'rejected');
      expect(init, 'the case needs an index that cannot be built').to.equal('rejected');
      for (const name of await uploadKeys()) await Model.collection.dropIndex(name);
      sinon.stub(DocumentModel, 'collection').value(Model.collection);
      sinon.stub(DocumentModel, 'init').callsFake((() => Model.init()) as never);
      const repo = new MongoDocumentRepository();
      await repo.ensureIndexes();
      expect(await uploadKeys()).to.have.length(1);
    } finally {
      sinon.restore();
      await db.dropDatabase();
    }
  });

  // A build from before writes had their own sets declares the same unique index on (orgId, vrid, rev) and builds it at boot
  // (Model.init); a failed build would fail every keyed create. Several write sets of one revision must not stop it.
  it('rebuilds the unique artifact-set index over several stored writes of one revision', async () => {
    const orgId = new mongoose.Types.ObjectId();
    const set = (key: string, extra: Record<string, string> = {}) => ({
      orgId, documentName: `revision_${key}`, documentPath: `${orgId}/PipesHub/record-revisions/v1`, isVersionedFile: false,
      artifactSet: { virtualRecordId: 'v1', rev: key, root: `${orgId}/PipesHub/record-revisions/v1/${key}`, ...extra },
    });
    const W1 = 'a'.repeat(32);
    const W2 = 'b'.repeat(32);
    await DocumentModel.collection.insertMany([
      set('r1'),
      set(`r1-${W1}`, { contentRev: 'r1', writeId: W1 }),
      set(`r1-${W2}`, { contentRev: 'r1', writeId: W2 }),
    ]);
    const key = { orgId: 1, 'artifactSet.virtualRecordId': 1, 'artifactSet.rev': 1 };
    const named = (await DocumentModel.collection.indexes()).find((i) => JSON.stringify(i.key) === JSON.stringify(key));
    expect(named?.unique).to.equal(true);
    await DocumentModel.collection.dropIndex(named!.name!);
    await DocumentModel.syncIndexes();
    const rebuilt = (await DocumentModel.collection.indexes()).find((i) => JSON.stringify(i.key) === JSON.stringify(key));
    expect(rebuilt?.unique).to.equal(true);
    // The index still refuses a second row of one key.
    let refused: unknown;
    await DocumentModel.collection.insertOne(set(`r1-${W1}`)).catch((e: unknown) => { refused = e; });
    expect((refused as { code?: number } | undefined)?.code).to.equal(11000);
  });
});
