/**
 * Unique values that changed hands in PostgreSQL, on the way back to MongoDB, on real servers whose collections have the indexes a
 * running install has: every unique index the application declares, one by one, and whole moves back with ordinary use behind them.
 */
import 'reflect-metadata';
import { expect } from 'chai';
import { type Db, type Document, ObjectId } from 'mongodb';
import mongoose from 'mongoose';
import * as controlPlaneIndexes from '../../../src/libs/repositories/control-plane/migrations/mongo';
import * as harnessIndexes from '../../../src/libs/repositories/agent-harness/migrations/mongo';
import type { HarnessMigration, IndexDefinition } from '../../../src/libs/utils/mongo-index-migration';
import { hashUsedAddress } from '../../../src/libs/repositories/used-address/types';
import { ACTIVE_GROUP_NAME_INDEX } from '../../../src/modules/user_management/schema/userGroup.schema';
import { mongoCarry } from '../../../src/scripts/docstore-migrate/carry/run';
import type { SourceDoc } from '../../../src/scripts/docstore-migrate/carry/types';
import { MONGO_COLLECTIONS } from '../../../src/scripts/docstore-migrate/mongo-collections';
import { idString } from '../../../src/scripts/docstore-migrate/mongo-read';
import { type ReplaceOp, writeOver } from '../../../src/scripts/docstore-migrate/write-over';
import { PG_BINS, haveStack } from '../../stores/pg-store-harness';
import { runCommand } from './cli-run';
import { contentDocs } from './fixtures/content';
import { conversationDocs } from './fixtures/conversation';
import { ORG_A, identityDocs } from './fixtures/identity';
import { type TestMongo, haveMongod, startMongo } from './mongo-harness';
import { type World, startWorld } from './world';

type UniqueIndex = Pick<IndexDefinition, 'collection' | 'key' | 'partialFilterExpression'>;

/** Every unique index of the application: the ones the schemas declare and the ones the index migrations build. */
export function uniqueIndexes(): UniqueIndex[] {
  const found = new Map<string, UniqueIndex>();
  const add = (i: UniqueIndex): void => void found.set(`${i.collection} ${JSON.stringify(i.key)}`, i);
  const declared = Object.values(mongoose.models).filter((m) => MONGO_COLLECTIONS.includes(m.collection.name));
  for (const m of declared)
    for (const [key, o] of m.schema.indexes() as Array<[Record<string, 1 | -1>, IndexDefinition]>)
      if (o.unique) add({ collection: m.collection.name, key, partialFilterExpression: o.partialFilterExpression });
  for (const m of [...Object.values(harnessIndexes), ...Object.values(controlPlaneIndexes)] as Array<Partial<HarnessMigration>>) for (const i of m?.indexes ?? []) if (i.unique) add(i);
  add({ collection: 'userGroups', key: ACTIVE_GROUP_NAME_INDEX.keys, partialFilterExpression: ACTIVE_GROUP_NAME_INDEX.options.partialFilterExpression });
  return [...found.values()];
}

const put = (doc: Document, path: string, value: unknown): void => {
  const keys = path.split('.');
  const last = keys.pop() as string;
  let at = doc;
  for (const k of keys) at = at[k] ??= {};
  at[last] = value;
};
/** A document the index covers, whose value of it is `value`. */
const covered = (i: UniqueIndex, value: string): Document => {
  const doc: Document = {};
  const only: Document = i.partialFilterExpression ?? {};
  const free = Object.keys(i.key).filter((f) => only[f] === undefined || only[f]?.$type || only[f]?.$exists || only[f]?.$gte !== undefined);
  const last = free[free.length - 1];
  const isText = (f: string): boolean => only[f]?.$gte === undefined && (!only[f]?.$type || only[f].$type === 'string');
  for (const f of Object.keys(i.key)) put(doc, f, f !== last ? 'same' : isText(f) ? value : ['one', 'two', 'three'].indexOf(value) + 1);
  for (const [f, want] of Object.entries(only)) if (!(f in i.key)) put(doc, f, want?.$in ? want.$in[0] : want);
  return doc;
};
const opOf = (_id: ObjectId, doc: Document): ReplaceOp => ({ replaceOne: { filter: { _id }, replacement: doc, upsert: true } });
/** PostgreSQL as these writes have it. */
const rowsOf = (ops: ReplaceOp[], refused: ObjectId[] = []) => ({
  current: async (ids: Array<ObjectId | string>) => ops.filter((o) => ids.some((id) => idString(id) === idString(o.replaceOne.filter._id))),
  refused: async () => new Set(refused.map(String)),
  owe: async () => undefined,
});

(haveMongod ? describe : describe.skip)('docstore-migrate: unique values written back', function () {
  let mongo: TestMongo;
  let db: Db;
  before(async () => {
    mongo = await startMongo(process.env.PG_TEST_WORK ?? '/tmp', false);
    db = mongo.client.db('es_unique');
  });
  after(async () => mongo?.stop());
  beforeEach(async () => {
    await db.dropDatabase();
  });

  const seed = async (i: UniqueIndex, docs: Document[]) => {
    const col = db.collection(i.collection);
    await col.createIndex(i.key, { unique: true, ...(i.partialFilterExpression ? { partialFilterExpression: i.partialFilterExpression } : {}) });
    await col.insertMany(docs);
    return col;
  };
  const held = async (name: string): Promise<Document[]> => db.collection(name).find().sort({ _id: 1 }).toArray();
  const [a, b, c] = [1, 2, 3].map((n) => new ObjectId(String(n).padStart(24, '0'))) as [ObjectId, ObjectId, ObjectId];

  it('every unique index the application has lets a value go from a deleted document to a new one, and lets two documents exchange theirs', async () => {
    const all = uniqueIndexes();
    expect(all.map((i) => i.collection)).to.include.members(['users', 'userGroups', 'documents', 'notifications', 'agentRuns', 'cpBindings', 'chatSessionMessages']);
    for (const i of all) {
      await db.dropDatabase();
      const [one, two, three] = ['one', 'two', 'three'].map((v) => covered(i, v)) as [Document, Document, Document];
      const label = `${i.collection} ${JSON.stringify(i.key)}`;
      const before = [{ _id: a, ...one }, { _id: b, ...two }, { _id: c, ...three }];
      // `c` was deleted and a new document has its value; `a` and `b` exchanged theirs
      const fresh = new ObjectId('00000000000000000000000f');
      const ops = [opOf(fresh, three), opOf(a, two), opOf(b, one)];
      const plainly = await (await seed(i, before)).bulkWrite(ops as never[], { ordered: false }).then(() => null, (e: { code?: number }) => e.code);
      expect(plainly, `${label}: written without care, the index refuses it`).to.equal(11000);
      await db.dropDatabase();
      await writeOver(await seed(i, before), ops, rowsOf(ops));
      expect(await held(i.collection), label).to.deep.equal([{ _id: a, ...two }, { _id: b, ...one }, { _id: fresh, ...three }]);
    }
  });

  it('a value handed along a chain of documents, one write at a time, ends as PostgreSQL has it', async () => {
    const i: UniqueIndex = { collection: 'users', key: { email: 1 } };
    const ids = Array.from({ length: 30 }, (_, n) => new ObjectId(String(n + 1).padStart(24, '0')));
    const col = await seed(i, ids.map((_id, n) => ({ _id, email: `p${String(n)}` })));
    const ops = ids.map((id, n) => opOf(id, { email: `p${String((n + 1) % 30)}` }));
    for (const op of ops) await writeOver(col, [op], rowsOf(ops));
    expect((await held('users')).map((d) => d.email)).to.deep.equal(ops.map((o) => o.replaceOne.replacement.email));
  });

  it('a document the copy left out is never removed: the way back stops and names it, not its value', async () => {
    const i: UniqueIndex = { collection: 'users', key: { email: 1 } };
    const col = await seed(i, [{ _id: a, email: 'left-out@example.com' }]);
    const ops = [opOf(b, { email: 'left-out@example.com' })];
    const error = await writeOver(col, ops, rowsOf(ops, [a])).then(() => null, (e: Error) => e);
    expect(error?.message).to.include(String(a)).and.include('left it out').and.not.include('left-out@');
    expect(await held('users')).to.deep.equal([{ _id: a, email: 'left-out@example.com' }]);
  });

  it('a value PostgreSQL holds twice is said, and does not run for ever', async () => {
    const i: UniqueIndex = { collection: 'users', key: { email: 1 } };
    const col = await seed(i, [{ _id: a, email: 'x' }]);
    const ops = [opOf(a, { email: 'twice@example.com' }), opOf(b, { email: 'twice@example.com' })];
    const error = await writeOver(col, ops, rowsOf(ops)).then(() => null, (e: Error) => e);
    expect(error?.message).to.include('MongoDB can hold only one').and.not.include('twice@');
  });

  it('says which documents it is about to take out before it does, and how many of them PostgreSQL no longer has', async () => {
    const col = await seed({ collection: 'users', key: { email: 1 } }, [{ _id: a, email: 'p1' }, { _id: b, email: 'p2' }, { _id: c, email: 'p3' }]);
    // `c` is deleted; `a` and `b` move on
    const ops = [opOf(a, { email: 'p2' }), opOf(b, { email: 'p3' })];
    const owed: string[][] = [];
    const owe = async (ids: Array<ObjectId | string>): Promise<void> => {
      expect(await col.countDocuments({ _id: { $in: ids as never[] } }), 'still there').to.equal(ids.length);
      owed.push(ids.map(String));
    };
    expect(await writeOver(col, [ops[0] as ReplaceOp], { ...rowsOf(ops), owe })).to.equal(1);
    expect(owed).to.deep.equal([[String(b)], [String(c)]]);
    expect(await writeOver(col, ops, { ...rowsOf(ops), owe }), 'nothing in the way any more').to.equal(0);
  });

  it('an ObjectId and a string of the same text are two documents, also while they exchange a value', async () => {
    const id = String(a);
    await seed({ collection: 'agentRuns', key: { activeSessionKey: 1 } }, [{ _id: a, activeSessionKey: 's1' }, { _id: id, activeSessionKey: 's2' }]);
    const docs: SourceDoc[] = [{ id, oid: true, doc: { activeSessionKey: 's2' } }, { id, oid: false, doc: { activeSessionKey: 's1' } }];
    await mongoCarry(db).replace('agentRuns', docs, docs);
    expect(Object.fromEntries((await held('agentRuns')).map((d) => [typeof d._id, d.activeSessionKey]))).to.deep.equal({ object: 's2', string: 's1' });
  });

  it('a document that changes two unique values at once ends as PostgreSQL has it, in one run', async () => {
    for (const batch of [1, 3]) {
      await db.dropDatabase();
      const col = await seed({ collection: 'users', key: { email: 1 } }, [{ _id: a, email: 'p1', slug: 's1' }, { _id: b, email: 'p2', slug: 's2' }, { _id: c, email: 'p3', slug: 's3' }]);
      await col.createIndex({ slug: 1 }, { unique: true });
      // `a` is refused by both indexes, one after the other, and `b` meets the old `a` in between: nothing is held twice
      const ops = [opOf(a, { email: 'p2', slug: 's3' }), opOf(b, { email: 'p1', slug: 's2' }), opOf(c, { email: 'p3', slug: 's1' })];
      for (let i = 0; i < ops.length; i += batch) await writeOver(col, ops.slice(i, i + batch), rowsOf(ops));
      expect(await held('users')).to.deep.equal(ops.map((o) => ({ _id: o.replaceOne.filter._id, ...o.replaceOne.replacement })));
    }
  });

  it('finds the document in the way as the index reads it: a missing value is null, one outside the filter is none, a collation decides what is equal', async () => {
    const cases: Array<[string, Record<string, 1>, Record<string, unknown>, Document[], Document[]]> = [
      ['missing', { orgId: 1, dedupeKey: 1 }, {}, [{ orgId: 1 }, { orgId: 1, dedupeKey: 'k' }], [{ orgId: 1, dedupeKey: 'k' }, { orgId: 1 }]],
      ['outside the filter', { name: 1 }, { partialFilterExpression: { isDeleted: false } }, [{ name: 'x', isDeleted: true }, { name: 'x', isDeleted: false }, { name: 'y', isDeleted: false }],
        [{ name: 'x', isDeleted: true }, { name: 'y', isDeleted: false }, { name: 'x', isDeleted: false }]],
      ['a collation', { email: 1 }, { collation: { locale: 'en', strength: 2 } }, [{ email: 'Ada@example.com' }, { email: 'bob@example.com' }], [{ email: 'BOB@example.com' }, { email: 'ada@example.com' }]],
    ];
    for (const [what, key, options, before_, now] of cases) {
      await db.dropDatabase();
      const col = db.collection('users');
      await col.createIndex(key, { unique: true, ...options });
      const ids = [a, b, c].slice(0, now.length);
      await col.insertMany(ids.map((_id, n) => ({ _id, ...before_[n] })));
      const ops = ids.map((_id, n) => opOf(_id, now[n] as Document));
      await writeOver(col, ops, rowsOf(ops));
      expect(await held('users'), what).to.deep.equal(ids.map((_id, n) => ({ _id, ...now[n] })));
    }
  });

  it('a refusal nobody can be found for is said, and does not run for ever', async () => {
    // a value inside a list: none of the application's unique indexes looks there
    const col = await seed({ collection: 'users', key: { 'items.sku': 1 } }, [{ _id: a, items: [{ sku: 'x' }] }]);
    const ops = [opOf(b, { items: [{ sku: 'x' }] })];
    const error = await writeOver(col, ops, rowsOf(ops)).then(() => null, (e: Error) => e);
    expect(error?.message).to.include('no document was found in its way');
    expect(await held('users')).to.have.length(1);
  });

  it('any other failure of a write is thrown as it is', async () => {
    await db.createCollection('users', { validator: { name: { $type: 'string' } } });
    const ops = [opOf(a, { name: 7 })];
    expect((await writeOver(db.collection('users'), ops, rowsOf(ops)).then(() => null, (e: Error) => e))?.message).to.include('validation');
  });

  it('a carried group whose documents exchanged a value is written back, over more documents than one batch', async () => {
    const i: UniqueIndex = { collection: 'agentRuns', key: { activeSessionKey: 1 } };
    const id = (n: number): string => String(n + 1).padStart(24, '0');
    await seed(i, Array.from({ length: 1100 }, (_, n) => ({ _id: new ObjectId(id(n)), activeSessionKey: `s${String(n)}` })));
    const docs = Array.from({ length: 1100 }, (_, n) => ({ id: id(n), oid: true, doc: { activeSessionKey: `s${String(1099 - n)}` } }));
    await mongoCarry(db).replace('agentRuns', docs, docs);
    expect((await held('agentRuns')).map((d) => d.activeSessionKey)).to.deep.equal(Array.from({ length: 1100 }, (_, n) => `s${String(1099 - n)}`));
  });

  it('a carried document that did not change is not taken out for another that has its value in PostgreSQL too: it is said', async () => {
    await seed({ collection: 'agentRuns', key: { activeSessionKey: 1 } }, [{ _id: a, activeSessionKey: 's1' }, { _id: b, activeSessionKey: 's2' }]);
    const withS1 = (id: ObjectId): SourceDoc => ({ id: String(id), oid: true, doc: { activeSessionKey: 's1' } });
    const [same, changed] = [withS1(a), withS1(b)];
    const error = await mongoCarry(db).replace('agentRuns', [changed], [same, changed]).then(() => null, (e: Error) => e);
    expect(error?.message).to.include('MongoDB can hold only one').and.include(String(a)).and.include(String(b));
  });
});

for (const bin of PG_BINS.length ? PG_BINS : ['none'])
  (haveStack && haveMongod ? describe : describe.skip)(`docstore-migrate: the way back after unique values changed hands (${bin})`, function () {
    const DB = 'es_unique_back';
    const ONLINE = { MIGRATE_TEST_HOOKS: '1' };
    const TEST_ENV = { MIGRATE_TEST_HOOKS: '1', MIGRATE_FENCE_CLIENT_OPTIONS: JSON.stringify({ waitQueueTimeoutMS: 100, serverSelectionTimeoutMS: 100, socketTimeoutMS: 100, retryWrites: true, maxAdaptiveRetries: 0 }), MIGRATE_FENCE_TEST_MS: '200' };
    const saved = Object.keys(TEST_ENV).map((k) => [k, process.env[k]] as const);
    let store: string | undefined;
    let w: World;
    before(async () => {
      // not when the file is loaded: a file that ran before this one may have set it since
      store = process.env.DOC_STORE;
      Object.assign(process.env, TEST_ENV);
      w = await startWorld(bin, 'migrate_unique', DB);
    });
    after(async () => {
      try {
        await w?.stop();
      } finally {
        for (const [k, v] of saved) if (v === undefined) delete process.env[k]; else process.env[k] = v;
      }
      expect(process.env.DOC_STORE, 'the next file finds the store it would have found').to.equal(store);
    });
    const mongo = (): Db => w.mongo.client.db(DB);
    const sql = async (q: string, p: unknown[] = []): Promise<any[]> => (await w.stack.admin((k) => k.query(q, p))).rows;
    beforeEach(async () => {
      const people = identityDocs();
      // in MongoDB an address is unique over all organisations
      const users = (people.users as Document[]).map((u, n) => ({ ...u, email: `person${String(n)}@example.com` }));
      await w.reseed({ ...people, users, ...conversationDocs(), ...contentDocs() });
      await mongo().collection('chatSessions').updateMany({}, { $set: { conversationErrors: [] } });
      await w.truncate();
      await sql("UPDATE platform.store_epoch SET backend = 'mongo', readonly = true");
      for (const i of uniqueIndexes()) await mongo().collection(i.collection).createIndex(i.key, { unique: true, ...(i.partialFilterExpression ? { partialFilterExpression: i.partialFilterExpression } : {}) });
    });

    /** Two people exchange their addresses, which no order of the writes gets right, and a group is deleted and made again under its name. */
    const use = async (): Promise<{ users: Record<string, string>; group: { id: string; name: string; made: string } }> => {
      const [first, second] = await sql('SELECT id, email FROM identity.users ORDER BY id LIMIT 2');
      for (const [id, email] of [[second.id, 'between@example.com'], [first.id, second.email], [second.id, first.email]]) await sql('UPDATE identity.users SET email = $2 WHERE id = $1', [id, email]);
      const [g] = await sql("SELECT id, name FROM identity.user_groups WHERE NOT is_deleted AND type = 'custom' LIMIT 1");
      const made = '0000000000000000000000aa';
      const cols = (await sql("SELECT column_name AS c FROM information_schema.columns WHERE table_schema = 'identity' AND table_name = 'user_groups' AND is_generated = 'NEVER'")).map((r) => r.c as string);
      await sql('UPDATE identity.user_groups SET is_deleted = true WHERE id = $1', [g.id]);
      await sql(
        `INSERT INTO identity.user_groups (${cols.join()}) SELECT ${cols.map((x) => (x === 'id' ? '$2' : x === 'is_deleted' ? 'false' : x === 'slug' ? "'usergroup-again'" : x)).join()} FROM identity.user_groups WHERE id = $1`,
        [g.id, made],
      );
      return { users: { [first.id]: second.email, [second.id]: first.email }, group: { id: g.id, name: g.name, made } };
    };
    const expectBack = async (now: Awaited<ReturnType<typeof use>>): Promise<void> => {
      for (const [id, email] of Object.entries(now.users)) expect((await mongo().collection('users').findOne({ _id: new ObjectId(id) }))?.email).to.equal(email);
      const groups = await mongo().collection('userGroups').find({ name: now.group.name, orgId: (await mongo().collection('userGroups').findOne({ _id: new ObjectId(now.group.made) }))?.orgId }).toArray();
      expect(Object.fromEntries(groups.map((g) => [String(g._id), g.isDeleted]))).to.deep.equal({ [now.group.id]: true, [now.group.made]: false });
      const counts = async (c: string, t: string): Promise<[number, number]> => [await mongo().collection(c).countDocuments(), (await sql(`SELECT count(*)::int AS n FROM ${t}`))[0].n];
      for (const [c, t] of [['users', 'identity.users'], ['userGroups', 'identity.user_groups']] as const) {
        const [there, here] = await counts(c, t);
        expect(there, c).to.equal(here);
      }
    };

    it('rollback --reverse, the copy in full', async () => {
      expect((await runCommand(w, ['migrate', '--offline'])).code).to.equal(0);
      const now = await use();
      // PostgreSQL never had this one, whose address somebody has now: it goes, and is counted
      await mongo().collection('users').insertOne({ _id: new ObjectId('ffffffffffffffffffffffff'), email: 'gone@example.com', slug: 'user-gone' });
      await sql("UPDATE identity.users SET email = 'gone@example.com' WHERE id = (SELECT id FROM identity.users ORDER BY id OFFSET 2 LIMIT 1)");
      const r = await runCommand(w, ['rollback', '--reverse']);
      expect(r.code, JSON.stringify(r.out).slice(0, 600)).to.equal(0);
      expect(r.out.reversed.users.removed).to.equal(1);
      await expectBack(now);
    });

    /** An app without an organisation has no row in PostgreSQL, so MongoDB alone holds it; then somebody takes its client id. */
    const stray = new ObjectId('00000000000000000000dead');
    const leaveOut = (): Promise<unknown> => mongo().collection('oauthApps').insertOne({ _id: stray, clientId: 'stray-client', slug: 'oauthapp-stray', name: 'No organisation' });
    const takeItsValue = async (): Promise<ObjectId> => {
      const [app] = await sql('SELECT id FROM oauth.apps ORDER BY id LIMIT 1');
      await sql('UPDATE oauth.apps SET client_id = $2 WHERE id = $1', [app.id, 'stray-client']);
      return new ObjectId(app.id as string);
    };
    /** `args` stops and names both apps, the one left out stays; once that one has another client id, the same command ends right. */
    const expectItToStay = async (args: string[], extra: NodeJS.ProcessEnv, taker: ObjectId): Promise<void> => {
      const said = await runCommand(w, args, extra).then((r) => (r.code === 0 ? 'done' : JSON.stringify(r.out)), (e: Error) => e.message);
      expect(said).to.include(String(stray)).and.include(String(taker)).and.include('left it out').and.not.include('stray-client');
      const apps = mongo().collection('oauthApps');
      expect(await apps.findOne({ _id: stray })).to.include({ name: 'No organisation', clientId: 'stray-client' });
      await apps.updateOne({ _id: stray }, { $set: { clientId: 'another-client' } });
      const again = await runCommand(w, args, extra);
      expect(again.code, JSON.stringify(again.out).slice(0, 600)).to.equal(0);
      expect((await apps.findOne({ _id: taker }))?.clientId).to.equal('stray-client');
      expect((await apps.findOne({ _id: stray }))?.name).to.equal('No organisation');
    };

    it('rollback --reverse never removes a document the copy left out, though somebody has its value now', async () => {
      await leaveOut();
      expect((await runCommand(w, ['migrate', '--offline'])).code).to.equal(0);
      await expectItToStay(['rollback', '--reverse'], {}, await takeItsValue());
    });

    it('nor does the reverse follower', async () => {
      await leaveOut();
      expect((await runCommand(w, ['migrate', '--online'], ONLINE)).code).to.equal(0);
      expect((await runCommand(w, ['cutover', '--fence-armed', '--shadow-clean', '--drain-wait', '20', '--grace', '0.3'], ONLINE)).out.ok).to.equal(true);
      await expectItToStay(['reverse', '--until-idle', '3'], ONLINE, await takeItsValue());
    });

    it('a follower that stops at an address two organisations have loses neither person, also when only the other one changes after', async () => {
      expect((await runCommand(w, ['migrate', '--online'], ONLINE)).code).to.equal(0);
      expect((await runCommand(w, ['cutover', '--fence-armed', '--shadow-clean', '--drain-wait', '20', '--grace', '0.3'], ONLINE)).out.ok).to.equal(true);
      const [stays] = await sql('SELECT id, email, org_id FROM identity.users ORDER BY id LIMIT 1');
      const [takes] = await sql('SELECT id FROM identity.users WHERE org_id <> $1 ORDER BY id LIMIT 1', [stays.org_id]);
      await sql('UPDATE identity.users SET email = $2 WHERE id = $1', [takes.id, stays.email]);
      // PostgreSQL gives the rows as they lie: the taker first, so that it is written and the other one refused. Not a change, so not logged
      await w.stack.admin(async (k) => {
        await k.query('BEGIN');
        await k.query('SET LOCAL session_replication_role = replica');
        await k.query('UPDATE identity.users SET email = email WHERE id = $1', [stays.id]);
        await k.query('COMMIT');
      });
      const follow = (): Promise<string> => runCommand(w, ['reverse', '--until-idle', '3'], ONLINE).then((r) => (r.code === 0 ? 'done' : JSON.stringify(r.out)), (e: Error) => e.message);
      for (let run = 1; run <= 2; run += 1) expect(await follow(), `run ${String(run)}`).to.include('MongoDB can hold only one');
      await sql("UPDATE identity.users SET email = 'moved-on@example.com' WHERE id = $1", [takes.id]);
      expect(await follow()).to.equal('done');
      const emailOf = async (id: string): Promise<unknown> => (await mongo().collection('users').findOne({ _id: new ObjectId(id) }))?.email;
      expect([await emailOf(stays.id), await emailOf(takes.id)]).to.deep.equal([stays.email, 'moved-on@example.com']);
    });

    const offline = async (): Promise<void> => void expect((await runCommand(w, ['migrate', '--offline'])).code).to.equal(0);
    const online = async (): Promise<void> => {
      expect((await runCommand(w, ['migrate', '--online'], ONLINE)).code).to.equal(0);
      expect((await runCommand(w, ['cutover', '--fence-armed', '--shadow-clean', '--drain-wait', '20', '--grace', '0.3'], ONLINE)).out.ok).to.equal(true);
    };
    for (const [args, move, extra] of [[['rollback', '--reverse'], offline, {}], [['rollback', '--online'], online, ONLINE]] as const)
      it(`${args.join(' ')}: an address somebody gave up on PostgreSQL is a used one in MongoDB, where a note still said whose it is`, async () => {
        const notes = mongo().collection('usedAddresses');
        const [left, stays] = await mongo().collection('users').find({ orgId: ORG_A, isDeleted: { $ne: true } }).sort({ _id: 1 }).limit(2).toArray();
        const noteOf = (u: Document | undefined): Document => ({ orgId: ORG_A, addressHash: hashUsedAddress(String(ORG_A), u?.email as string) });
        for (const u of [left, stays]) await notes.insertOne({ ...noteOf(u), accountId: u?._id, createdAt: new Date(), updatedAt: new Date() });
        await move();
        await sql("INSERT INTO identity.used_addresses (org_id, id, address_hash, created_at, updated_at) VALUES ($1, $2, $3, date_trunc('milliseconds', now()), date_trunc('milliseconds', now()))", [String(ORG_A), new ObjectId().toHexString(), noteOf(left).addressHash]);
        const back = await runCommand(w, [...args], extra).then((r) => (r.code === 0 ? 'done' : JSON.stringify(r.out).slice(0, 600)), (e: Error) => e.message);
        expect(back).to.equal('done');
        const accounts = async (u: Document | undefined): Promise<unknown[]> => (await notes.find(noteOf(u)).toArray()).map((d) => d.accountId ?? null);
        expect(await accounts(left), 'given up').to.deep.equal([null]);
        expect((await accounts(stays)).map(String), 'its account has it').to.deep.equal([String(stays?._id)]);
      });

    it('what every document of a collection gets on the way back it also gets when it is written a second time', async () => {
      await offline();
      const [one, two] = await sql('SELECT id, ip_address AS ip FROM identity.user_activities ORDER BY id LIMIT 2');
      for (const [id, ip] of [[one.id, two.ip], [two.id, one.ip]]) await sql('UPDATE identity.user_activities SET ip_address = $2 WHERE id = $1', [id, ip]);
      const activities = mongo().collection('userActivities');
      await activities.createIndex({ ipAddress: 1 }, { name: 'only_here', unique: true });
      try {
        expect((await runCommand(w, ['rollback', '--reverse'])).code).to.equal(0);
        const found = await activities.find({ _id: { $in: [new ObjectId(one.id as string), new ObjectId(two.id as string)] } }).sort({ _id: 1 }).toArray();
        expect(found.map((d) => [d.ipAddress, d.holdsDone])).to.deep.equal([[two.ip, true], [one.ip, true]]);
      } finally {
        await activities.dropIndex('only_here');
      }
    });

    it('the reverse follower, then rollback --online', async () => {
      expect((await runCommand(w, ['migrate', '--online'], ONLINE)).code).to.equal(0);
      expect((await runCommand(w, ['cutover', '--fence-armed', '--shadow-clean', '--drain-wait', '20', '--grace', '0.3'], ONLINE)).out.ok).to.equal(true);
      const now = await use();
      const followed = await runCommand(w, ['reverse', '--until-idle', '3'], ONLINE);
      expect(followed.code, JSON.stringify(followed.out).slice(0, 600)).to.equal(0);
      await expectBack(now);
      const back = await runCommand(w, ['rollback', '--online'], ONLINE);
      expect(back.code, JSON.stringify(back.out).slice(0, 600)).to.equal(0);
      await expectBack(now);
    });
  });
