/**
 * The two ways to move the store, on a real MongoDB replica set and PostgreSQL: `migrate --offline` (the application stopped) and the
 * online path (`onlineStart`, then `cutover` while the application is still writing). Each has its happy path and a refusal.
 */
import 'reflect-metadata';
import { expect } from 'chai';
import { PassThrough } from 'node:stream';
import mongoose from 'mongoose';
import { MongoClient, ObjectId } from 'mongodb';
import { PG_BINS, haveStack } from '../../stores/pg-store-harness';
import { appClients, readMongoFence } from '../../../src/scripts/docstore-migrate/fence';
import { migrateOffline } from '../../../src/scripts/docstore-migrate/offline';
import { CutoverOptions, cutover, onlineStart, onlineVerify, precheck, verifyConverge } from '../../../src/scripts/docstore-migrate/online';
import { JobState } from '../../../src/scripts/docstore-migrate/state';
import { Client } from 'pg';
import { K_DOCS_HOLD, RUN_KIND, takeDocsHold, unlessHeld } from '../../../src/scripts/docstore-migrate/hold';
import { contentDocs } from './fixtures/content';
import { conversationDocs } from './fixtures/conversation';
import { ADMIN_A, MEMBER_A, ORG_A, identityDocs } from './fixtures/identity';
import { hashUsedAddress } from '../../../src/libs/repositories/used-address/types';
import { MongoUsedAddressRepository } from '../../../src/libs/repositories/used-address/mongo';
import { MongoUserRepository } from '../../../src/libs/repositories/user/mongo';
import { haveMongod } from './mongo-harness';
import { World, startWorld } from './world';

const suite = haveStack && haveMongod ? describe : describe.skip;
const DB = 'es_switch';
const log = (): void => undefined;

for (const bin of PG_BINS.length ? PG_BINS : ['none']) {
  suite(`docstore-migrate: offline and online switch-over (${bin})`, function () {
    this.timeout(300_000);
    let w: World;
    const hooks = { hooks: process.env.MIGRATE_TEST_HOOKS, opts: process.env.MIGRATE_FENCE_CLIENT_OPTIONS, ms: process.env.MIGRATE_FENCE_TEST_MS };
    const base = (): Record<string, unknown[]> => ({ ...identityDocs(), ...conversationDocs(), ...contentDocs() });

    before(async () => {
      // the cut waits as long as the application's client could hold a write (two minutes with the usual options); the tests shorten it
      process.env.MIGRATE_TEST_HOOKS = '1';
      process.env.MIGRATE_FENCE_CLIENT_OPTIONS = JSON.stringify({ waitQueueTimeoutMS: 100, serverSelectionTimeoutMS: 100, socketTimeoutMS: 100, retryWrites: true, maxAdaptiveRetries: 0 });
      process.env.MIGRATE_FENCE_TEST_MS = '200';
      w = await startWorld(bin, 'migrate_switch', DB, { MIGRATE_WRITER_GRACE_MS: '300' });
    });
    after(async () => {
      await w?.stop();
      for (const [k, v] of [['MIGRATE_TEST_HOOKS', hooks.hooks], ['MIGRATE_FENCE_CLIENT_OPTIONS', hooks.opts], ['MIGRATE_FENCE_TEST_MS', hooks.ms]] as const)
        if (v === undefined) delete process.env[k];
        else process.env[k] = v;
    });
    beforeEach(async () => {
      await w.reseed(base());
      await w.truncate();
      await w.stack.admin((c) => c.query("UPDATE platform.store_epoch SET backend = 'mongo', readonly = true"));
    });

    const sql = async (q: string, p: unknown[] = []): Promise<any[]> => (await w.stack.admin((c) => c.query(q, p))).rows;
    const mode = async (): Promise<string> => (await readMongoFence(w.rt)).mode;
    const store = async (): Promise<{ backend: string; readonly: boolean; epoch: number }> => (await sql('SELECT backend, readonly, epoch FROM platform.store_epoch'))[0];
    const users = (): Promise<number> => w.mongo.client.db(DB).collection('users').countDocuments();
    const pgUsers = async (): Promise<number> => Number((await sql('SELECT count(*)::int AS n FROM identity.users'))[0].n);
    const cut = (extra: Partial<CutoverOptions> = {}): ReturnType<typeof cutover> =>
      cutover(w.rt, { log, dryRun: false, drainWaitMs: 5000, force: false, maxFreezeMs: 120_000, graceMs: 300, lagMaxMs: 60_000, fenceArmed: true, shadowClean: true, ...extra });

    /** Its own address of an account, as the store of a source notes it. */
    const noteAddress = (accountId: ObjectId, address: string) =>
      w.mongo.client.db(DB).collection('usedAddresses').insertOne({ orgId: ORG_A, addressHash: hashUsedAddress(String(ORG_A), address), accountId, createdAt: new Date(), updatedAt: new Date() });
    /** What an older release writes when it changes an address. */
    const moveAddress = (id: ObjectId, email: string) =>
      w.mongo.client.db(DB).collection('users').updateOne({ _id: id as never }, { $set: { email, updatedAt: new Date() } });

    describe('offline', () => {
      it('waits until the addresses an older release took are noted, then brings them across as used ones', async () => {
        await w.mongo.client.db(DB).collection('users').updateOne({ _id: ADMIN_A as never }, { $set: { pushAddress: 'ada@acme.example' } });
        await noteAddress(ADMIN_A, 'ada@acme.example');
        await noteAddress(MEMBER_A, 'zoe@acme.example');
        await noteAddress(new ObjectId(), 'erased@acme.example');
        await moveAddress(ADMIN_A, 'ada.new@acme.example');
        const refused = await migrateOffline(w.rt, { dryRun: false, allowWriters: false, log });
        expect(refused.ok).to.equal(false);
        expect(refused.preflight!.red.map((x) => x.check)).to.deep.equal(['open_account_changes']);
        expect(await pgUsers()).to.equal(0);

        await mongoose.connect(w.mongo.uri, { dbName: DB });
        try {
          await new MongoUsedAddressRepository().noteErased(String(ORG_A));
          await new MongoUserRepository().settleOlderWrites(String(ORG_A));
        } finally {
          await mongoose.disconnect();
        }
        // the server lists a closed connection for a moment longer; the move takes it for the application
        while ((await appClients(w.rt)).length > 0) await new Promise((res) => setTimeout(res, 50));
        const r = await migrateOffline(w.rt, { dryRun: false, allowWriters: false, log });
        expect(r, JSON.stringify(r.verify ?? r.postLoad ?? r.preflight?.red)).to.include({ ok: true, stage: 'done' });
        const hashes = (await sql('SELECT address_hash FROM identity.used_addresses WHERE org_id = $1', [String(ORG_A)])).map((x) => x.address_hash);
        // the third is the fixture's; the address its account still has is not a used one
        expect(hashes.sort()).to.deep.equal(['b'.repeat(64), ...['ada@acme.example', 'erased@acme.example'].map((a) => hashUsedAddress(String(ORG_A), a))].sort());
      });

      it('copies, checks and verifies, then retires MongoDB and makes PostgreSQL the store', async () => {
        const r = await migrateOffline(w.rt, { dryRun: false, allowWriters: false, log });
        expect(r, JSON.stringify(r.verify ?? r.postLoad ?? r.preflight?.red)).to.include({ ok: true, stage: 'done' });
        expect(r.verify!.ok).to.equal(true);
        expect(await pgUsers()).to.equal(await users());
        expect(await mode()).to.equal('retired');
        expect(await store()).to.include({ backend: 'postgres', readonly: false });
        expect(await JobState.current(w.rt), 'the job is finished').to.equal(null);
      });

      it('refuses while an application is connected, and once MongoDB is retired; a dry run copies nothing', async () => {
        const app = await new MongoClient(w.mongo.uri, { appName: 'pipeshub-app' }).connect();
        await app.db(DB).command({ ping: 1 });
        try {
          const r = await migrateOffline(w.rt, { dryRun: false, allowWriters: false, log });
          expect(r).to.include({ ok: false, stage: 'quiesce' });
          expect(r.message).to.match(/application is still connected/);
        } finally {
          await app.close();
        }
        expect(await pgUsers()).to.equal(0);
        expect(await mode()).to.equal('active');
        const dry = await migrateOffline(w.rt, { dryRun: true, allowWriters: false, log });
        expect(dry).to.include({ ok: true, stage: 'dry_run' });
        expect(await pgUsers()).to.equal(0);
        await w.mongo.client.db(DB).collection<any>('docstore_fence').replaceOne({ _id: 'fence' }, { _id: 'fence', mode: 'retired', epoch: 2, at: new Date() }, { upsert: true });
        const retired = await migrateOffline(w.rt, { dryRun: false, allowWriters: false, log });
        expect(retired).to.include({ ok: false, stage: 'fence' });
        expect(await pgUsers()).to.equal(0);
      });
    });

    describe('offline, when PostgreSQL cannot be made the store', () => {
      it('a failing store_epoch update stops the move before MongoDB is retired, and the job stays open', async () => {
        await sql("CREATE FUNCTION platform.t_refuse_epoch() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'refused by the test'; END $$");
        await sql('CREATE TRIGGER t_refuse_epoch BEFORE UPDATE ON platform.store_epoch FOR EACH ROW EXECUTE FUNCTION platform.t_refuse_epoch()');
        try {
          let err: Error | undefined;
          await migrateOffline(w.rt, { dryRun: false, allowWriters: false, log }).catch((e: Error) => (err = e));
          expect(err?.message).to.contain('refused by the test');
          expect(await mode(), 'MongoDB is not retired').to.not.equal('retired');
          expect((await JobState.current(w.rt))?.status, 'the job can be resumed or rolled back').to.equal('running');
        } finally {
          await sql('DROP TRIGGER t_refuse_epoch ON platform.store_epoch');
          await sql('DROP FUNCTION platform.t_refuse_epoch()');
        }
      });

      it('a store_epoch without exactly one row is refused: the update that changed nothing is not a flip', async () => {
        const saved = (await sql('SELECT * FROM platform.store_epoch'))[0];
        await sql('DELETE FROM platform.store_epoch');
        try {
          let err: Error | undefined;
          await migrateOffline(w.rt, { dryRun: false, allowWriters: false, log }).catch((e: Error) => (err = e));
          expect(err?.message).to.contain('has 0 rows, not one');
          expect(await mode()).to.not.equal('retired');
        } finally {
          const cols = Object.keys(saved);
          await sql(`INSERT INTO platform.store_epoch (${cols.join(', ')}) VALUES (${cols.map((_, i) => `$${i + 1}`).join(', ')})`, cols.map((c) => saved[c]));
        }
      });
    });

    describe('online', () => {
      it('start refuses a fence that is not active', async () => {
        await w.mongo.client.db(DB).collection<any>('docstore_fence').replaceOne({ _id: 'fence' }, { _id: 'fence', mode: 'draining', epoch: 1, at: new Date() }, { upsert: true });
        const r = await onlineStart(w.rt, { dryRun: false, log });
        expect(r).to.include({ ok: false, stage: 'fence' });
        expect(await pgUsers()).to.equal(0);
      });

      it('copies while the application writes, then cuts over with a final catch-up and a verify', async () => {
        const started = await onlineStart(w.rt, { dryRun: false, log });
        expect(started, JSON.stringify(started.verify)).to.include({ ok: true, stage: 'online_ready' });
        expect(await mode(), 'MongoDB stays writable until the cut').to.equal('active');
        expect(await store()).to.include({ backend: 'mongo', readonly: true });
        // the application writes after the copy; the cut must bring it across
        await w.mongo.client.db(DB).collection('users').updateOne({ _id: ADMIN_A } as never, { $set: { fullName: 'Written Before The Cut' } });
        const epoch = (await store()).epoch;
        const r = await cut();
        expect(r, r.message).to.include({ ok: true, stage: 'done' });
        expect(r.precheck!.ok).to.equal(true);
        expect(r.verify!.changed).to.be.greaterThan(0);
        expect(await mode()).to.equal('retired');
        expect(await store()).to.include({ backend: 'postgres', readonly: false, epoch: epoch + 1 });
        expect((await sql('SELECT full_name FROM identity.users WHERE id = $1', [String(ADMIN_A)]))[0].full_name).to.equal('Written Before The Cut');
        expect(await pgUsers()).to.equal(await users());
      });

      it('an older release changes an address after the copy: the cut waits until it is noted and gives MongoDB back', async () => {
        await noteAddress(ADMIN_A, 'ada@acme.example');
        const started = await onlineStart(w.rt, { dryRun: false, log });
        expect(started, JSON.stringify(started.verify)).to.include({ ok: true, stage: 'online_ready' });
        await moveAddress(ADMIN_A, 'ada.new@acme.example');
        const r = await cut();
        expect(r).to.include({ ok: false, stage: 'F5', aborted: true });
        expect(r.message).to.contain('1 account changes of an older release have not been looked at yet');
        expect(await mode()).to.equal('active');
        expect(await store()).to.include({ backend: 'mongo', readonly: true });
      });

      it('a user and a group created while the copy follows leave the counters above their slugs, so the next ones do not collide', async () => {
        const started = await onlineStart(w.rt, { dryRun: false, log });
        expect(started, JSON.stringify(started.verify)).to.include({ ok: true, stage: 'online_ready' });
        // as the application does: take the next number from the shared counter, then insert under it
        const db = w.mongo.client.db(DB);
        const next = async (name: string): Promise<number> =>
          ((await db.collection<any>('counters').findOneAndUpdate({ name }, { $inc: { seq: 1 } }, { upsert: true, returnDocument: 'after' })) as any).seq;
        const u = Math.max(await next('User'), 3000);
        await db.collection('users').insertOne({ _id: new ObjectId(), slug: `user-${u}`, orgId: ORG_A, fullName: 'Made While Following', email: 'following@acme.example', createdAt: new Date(), updatedAt: new Date(), __v: 0 } as never);
        const g = Math.max(await next('UserGroup'), 3000);
        await db.collection('userGroups').insertOne({ _id: new ObjectId(), slug: `usergroup-${g}`, name: 'made while following', type: 'custom', orgId: ORG_A, users: [], isDeleted: false, createdAt: new Date(), updatedAt: new Date(), __v: 0 } as never);
        const r = await cut();
        expect(r, r.message).to.include({ ok: true, stage: 'done' });
        // next_value is the last number used: the next claim takes next_value + 1, which must not be a slug already held
        const counter = async (kind: string): Promise<number> =>
          Number((await sql('SELECT next_value FROM identity.slug_counters WHERE org_id = $1 AND kind = $2', [String(ORG_A).toLowerCase(), kind]))[0]?.next_value);
        expect(await counter('User'), 'user counter').to.be.at.least(u);
        expect(await counter('UserGroup'), 'group counter').to.be.at.least(g);
      });

      it('refuses at the pre-checks, naming the one that failed, and changes nothing', async () => {
        await onlineStart(w.rt, { dryRun: false, log });
        const r = await cut({ fenceArmed: false });
        expect(r).to.include({ ok: false, stage: 'F0' });
        expect(r.precheck!.items.filter((i) => !i.ok).map((i) => i.name)).to.deep.equal(['every writer carries the Mongo fence (attested)']);
        expect(await mode()).to.equal('active');
        expect(await store()).to.include({ backend: 'mongo', readonly: true });
      });

      it('a change made after the list of changed documents was read is still verified by the next pass', async () => {
        const started = await onlineStart(w.rt, { dryRun: false, log });
        expect(started.ok).to.equal(true);
        // the write lands when the first listing of changes closes: after its marker, before the next catch-up the stored position covers
        const real = w.rt.mongo.watch.bind(w.rt.mongo);
        let armed = true;
        (w.rt.mongo as any).watch = (pipeline: unknown, options: Record<string, unknown>) => {
          const stream = (real as any)(pipeline, options);
          if (armed && options && !('fullDocument' in options)) {
            armed = false;
            const close = stream.close.bind(stream);
            stream.close = async () => {
              await close();
              await w.mongo.client.db(DB).collection('users').updateOne({ _id: ADMIN_A } as never, { $set: { fullName: 'Written In The Gap' } });
            };
          }
          return stream;
        };
        try {
          const first = await onlineVerify(w.rt, { log });
          expect(first.ok, first.message).to.equal(true);
        } finally {
          (w.rt.mongo as any).watch = real;
        }
        const second = await onlineVerify(w.rt, { log });
        expect(second.ok, second.message).to.equal(true);
        expect(second.changed, 'the write is verified, by one pass or the other').to.be.greaterThan(0);
      });

      it('a sample that finds a difference in a document that did not change takes the verified state back: the pre-check refuses', async () => {
        await onlineStart(w.rt, { dryRun: false, log });
        expect((await onlineVerify(w.rt, { log })).ok, 'verified to begin with').to.equal(true);
        const js = await JobState.attach(w.rt);
        expect((await precheck(w.rt, js, { log, lagMaxMs: 60_000, fenceArmed: true, shadowClean: true })).items.find((i) => i.name === 'verified state')!.ok).to.equal(true);
        // a document nobody wrote to is made to differ in PostgreSQL: only a sample of all documents can see it
        await sql("UPDATE identity.users SET full_name = full_name || ' (tampered)' WHERE id = $1", [String(ADMIN_A)]);
        const r = await onlineVerify(w.rt, { log, sample: 1 });
        expect(r.ok).to.equal(false);
        const after = await JobState.attach(w.rt);
        expect(after.progress.verify).to.include({ ok: false });
        expect(after.progress.verify!.token, 'the position is kept').to.not.equal(undefined);
        const pre = await precheck(w.rt, after, { log, lagMaxMs: 60_000, fenceArmed: true, shadowClean: true });
        expect(pre.items.find((i) => i.name === 'verified state')!.ok, 'the cut would refuse').to.equal(false);
        const again = await onlineVerify(w.rt, { log });
        expect(again.ok).to.equal(false);
        expect(again.message).to.contain('no verified state').and.to.contain('migrate --online');
      });

      it('a sample that does not finish takes the verified state back as well, and the error is the one that is reported', async () => {
        await onlineStart(w.rt, { dryRun: false, log });
        expect((await onlineVerify(w.rt, { log })).ok).to.equal(true);
        // the connection is lost in the sample's catch-up: the third stream opened (the changes-only pass opens two)
        const real = w.rt.mongo.watch.bind(w.rt.mongo);
        let opened = 0;
        (w.rt.mongo as any).watch = (...args: unknown[]) => {
          opened += 1;
          if (opened === 3) throw new Error('connection lost in the sample');
          return (real as any)(...args);
        };
        let err: Error | undefined;
        try {
          await onlineVerify(w.rt, { log, sample: 1 }).catch((e: Error) => (err = e));
        } finally {
          (w.rt.mongo as any).watch = real;
        }
        expect(err?.message).to.equal('connection lost in the sample');
        const js = await JobState.attach(w.rt);
        expect(js.progress.verify).to.include({ ok: false });
        expect(js.progress.verify!.token, 'the position is kept').to.not.equal(undefined);
        const pre = await precheck(w.rt, js, { log, lagMaxMs: 60_000, fenceArmed: true, shadowClean: true });
        expect(pre.items.find((i) => i.name === 'verified state')!.ok).to.equal(false);
      });

      it('a verify that finds nothing wrong with any document, but a failed global check, is not clean', async () => {
        await onlineStart(w.rt, { dryRun: false, log });
        const js = await JobState.attach(w.rt);
        expect((await verifyConverge(w.rt, js, log)).ok, 'clean to begin with').to.equal(true);
        // a table in a document schema that the row-level security registry does not know: every document still matches its row
        await sql('CREATE TABLE identity.rogue_probe (org_id text)');
        try {
          const v = await verifyConverge(w.rt, js, log);
          expect(v.remaining).to.equal(0);
          expect(v.ok).to.equal(false);
          expect(v.failures.join(' ')).to.contain('global check catalog rls_violations is empty failed');
        } finally {
          await sql('DROP TABLE identity.rogue_probe');
        }
      });

      it('retiring MongoDB fails at the flip and PostgreSQL can be closed again: both stores are as they were', async () => {
        await onlineStart(w.rt, { dryRun: false, log });
        const r = await cut({ failAt: 'F8-retire' });
        expect(r).to.include({ ok: false, aborted: true });
        expect(r.message).to.contain('MongoDB is the store and writable again');
        expect(await mode()).to.equal('active');
        expect(await store()).to.include({ backend: 'mongo', readonly: true });
      });

      it('retiring MongoDB fails and PostgreSQL cannot be closed again: MongoDB stays frozen and the report says what to repair', async () => {
        await onlineStart(w.rt, { dryRun: false, log });
        await sql("CREATE FUNCTION platform.t_no_way_back() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN IF NEW.backend = 'mongo' AND OLD.backend = 'postgres' THEN RAISE EXCEPTION 'blocked by the test'; END IF; RETURN NEW; END $$");
        await sql('CREATE TRIGGER t_no_way_back BEFORE UPDATE ON platform.store_epoch FOR EACH ROW EXECUTE FUNCTION platform.t_no_way_back()');
        try {
          const r = await cut({ failAt: 'F8-retire' });
          expect(r).to.include({ ok: false, aborted: true });
          expect(r.message).to.contain('MANUAL REPAIR NEEDED').and.to.contain('PostgreSQL is the live store').and.to.contain('MongoDB is frozen');
          expect(await mode(), 'MongoDB was not unfrozen').to.equal('readonly');
          expect(await store()).to.include({ backend: 'postgres', readonly: false });
        } finally {
          await sql('DROP TRIGGER t_no_way_back ON platform.store_epoch');
          await sql('DROP FUNCTION platform.t_no_way_back()');
        }
      });

      it('the update commits and the connection fails: PostgreSQL is read again, closed again, and MongoDB is unfrozen', async () => {
        await onlineStart(w.rt, { dryRun: false, log });
        const r = await cut({ failAt: 'F8-after-commit' });
        expect(r).to.include({ ok: false, aborted: true });
        expect(r.message).to.contain('injected failure after the update committed').and.to.contain('MongoDB is the store and writable again');
        expect(await mode()).to.equal('active');
        expect(await store()).to.include({ backend: 'mongo', readonly: true });
      });

      it('the update commits, the connection fails and PostgreSQL cannot be closed again: MongoDB is not unfrozen while PostgreSQL is live', async () => {
        await onlineStart(w.rt, { dryRun: false, log });
        await sql("CREATE FUNCTION platform.t_no_way_back() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN IF NEW.backend = 'mongo' AND OLD.backend = 'postgres' THEN RAISE EXCEPTION 'blocked by the test'; END IF; RETURN NEW; END $$");
        await sql('CREATE TRIGGER t_no_way_back BEFORE UPDATE ON platform.store_epoch FOR EACH ROW EXECUTE FUNCTION platform.t_no_way_back()');
        try {
          const r = await cut({ failAt: 'F8-after-commit' });
          expect(r).to.include({ ok: false, aborted: true });
          expect(r.message).to.contain('MANUAL REPAIR NEEDED');
          expect(await mode(), 'MongoDB was not unfrozen').to.equal('readonly');
          expect(await store()).to.include({ backend: 'postgres', readonly: false });
        } finally {
          await sql('DROP TRIGGER t_no_way_back ON platform.store_epoch');
          await sql('DROP FUNCTION platform.t_no_way_back()');
        }
      });

      it('the update commits and the store row cannot be read again: the state is unknown, so MongoDB stays frozen and the repair is named', async () => {
        await onlineStart(w.rt, { dryRun: false, log });
        const r = await cut({ failAt: 'F8-reread-fails' });
        expect(r).to.include({ ok: false, aborted: true });
        expect(r.message).to.contain('MANUAL REPAIR NEEDED').and.to.contain('state of platform.store_epoch is unknown').and.to.contain('Read the row first').and.to.contain('If backend is mongo: run unfreeze');
        expect(r.message, 'neither store is claimed to be live').to.not.contain('is the live store');
        expect(await mode()).to.equal('readonly');
        expect(await store()).to.include({ backend: 'postgres', readonly: false });
      });

      it('the rollback of the flip commits and then fails on the client: the row is read again, PostgreSQL is closed, and MongoDB is unfrozen', async () => {
        await onlineStart(w.rt, { dryRun: false, log });
        const r = await cut({ failAt: 'F8-back-commit' });
        expect(r).to.include({ ok: false, aborted: true });
        expect(r.message).to.contain('MongoDB is the store and writable again');
        expect(r.message).to.not.contain('is the live store');
        expect(await mode()).to.equal('active');
        expect(await store()).to.include({ backend: 'mongo', readonly: true });
      });

      it('the rollback of the flip fails and the row cannot be read again: unknown state, MongoDB stays frozen, neither store is claimed live', async () => {
        await onlineStart(w.rt, { dryRun: false, log });
        const r = await cut({ failAt: 'F8-back-reread-fails' });
        expect(r).to.include({ ok: false, aborted: true });
        expect(r.message).to.contain('MANUAL REPAIR NEEDED').and.to.contain('state of platform.store_epoch is unknown');
        expect(r.message).to.not.contain('is the live store');
        expect(await mode()).to.equal('readonly');
        expect(await store(), 'the rollback did commit').to.include({ backend: 'mongo', readonly: true });
      });

      it('a failure after a successful flip is reported as done: PostgreSQL live, MongoDB retired, nothing unfrozen', async () => {
        await onlineStart(w.rt, { dryRun: false, log });
        const r = await cut({ failAt: 'F8-checkpoint' });
        expect(r.ok).to.equal(true);
        expect(r.message).to.contain('PostgreSQL is the live store').and.to.contain('MongoDB is retired');
        expect(await mode()).to.equal('retired');
        expect(await store()).to.include({ backend: 'postgres', readonly: false });
      });

      it('a freeze budget used up by the slug counters aborts before the final verify and gives MongoDB back', async () => {
        await onlineStart(w.rt, { dryRun: false, log });
        const r = await cut({ failAt: 'over-after-F6' });
        expect(r, r.message).to.include({ ok: false, stage: 'F6', aborted: true });
        expect(r.message).to.contain('the freeze budget was used up');
        expect(r.steps.map((x) => x.step)).to.include('F6 slug counters');
        expect(r.steps.some((x) => x.step.startsWith('F7')), 'no verify after the budget is gone').to.equal(false);
        expect(await mode()).to.equal('active');
        expect(await store()).to.include({ backend: 'mongo', readonly: true });
      });

      it('aborts a failed cut and gives MongoDB back to the application', async () => {
        await onlineStart(w.rt, { dryRun: false, log });
        const r = await cut({ failAt: 'F7' });
        expect(r).to.include({ ok: false, stage: 'error', aborted: true });
        expect(r.message).to.contain('injected failure at F7');
        expect(r.message).to.contain('MongoDB is the store and writable again');
        expect(await mode()).to.equal('active');
        expect(await store()).to.include({ backend: 'mongo', readonly: true });
      });
    });

    describe('online, held before the flip', () => {
      /** The caller's run row at generation `gen`, and a cut that holds after F7 and runs `when` once it is held. */
      const runRow = async (gen = 2): Promise<string> =>
        String((await sql("INSERT INTO platform.jobs (kind, status, progress) VALUES ($1, 'running', jsonb_build_object('gen', $2::int)) RETURNING id", [RUN_KIND, gen]))[0].id);
      const heldCut = async (runJob: string, when: (input: PassThrough) => Promise<void>, atHeld?: (o: CutoverOptions) => void) => {
        const started = await onlineStart(w.rt, { dryRun: false, log });
        expect(started, JSON.stringify(started.verify)).to.include({ ok: true, stage: 'online_ready' });
        const input = new PassThrough();
        let acted: Promise<void> | undefined;
        const o: CutoverOptions = {
          log: (event) => {
            if (event !== 'held') return;
            atHeld?.(o);
            // after the wait has started, so that its signal handlers are in place
            acted = new Promise<void>((r) => setImmediate(r)).then(() => when(input));
          },
          dryRun: false, drainWaitMs: 5000, force: false, maxFreezeMs: 120_000, graceMs: 300, lagMaxMs: 60_000, fenceArmed: true, shadowClean: true,
          hold: { runJob, input },
        };
        const r = await cutover(w.rt, o);
        await acted;
        return { r, acted: acted !== undefined };
      };
      const lockFree = async (): Promise<boolean> => !(await unlessHeld(w.rt, async () => undefined)).held;

      it('a flip that names the run job at its generation flips, as an unheld cut does', async () => {
        const id = await runRow(2);
        const epoch = (await store()).epoch;
        const { r, acted } = await heldCut(id, async (input) => {
          expect(await mode(), 'frozen while held').to.equal('readonly');
          input.write(`flip ${id} 2\n`);
        });
        expect(acted, 'the cut was held').to.equal(true);
        expect(r, r.message).to.include({ ok: true, stage: 'done' });
        expect(await mode()).to.equal('retired');
        expect(await store()).to.include({ backend: 'postgres', readonly: false, epoch: epoch + 1 });
        expect(await lockFree()).to.equal(true);
      });

      const stops: Array<[string, (input: PassThrough, id: string) => Promise<void>, boolean, RegExp]> = [
        ['an abort line', async (i) => void i.write('abort\n'), false, /the caller asked to abort/],
        ['a line that is not a flip', async (i) => void i.write('go\n'), false, /not `flip <run job> <generation>`/],
        ['a flip of another run job', async (i, id) => void i.write(`flip ${String(Number(id) + 1)} 2\n`), false, /names run job/],
        ['the end of the input', async (i) => void i.end(), true, /the input ended/],
        ['SIGTERM', async () => void process.emit('SIGTERM', 'SIGTERM'), true, /got SIGTERM/],
      ];
      for (const [name, act, resumable, why] of stops)
        it(`${name} gives MongoDB back and lets go of the hold${resumable ? '; the cut can be started again' : ''}`, async () => {
          const id = await runRow();
          const { r, acted } = await heldCut(id, (input) => act(input, id));
          expect(acted, 'the cut was held').to.equal(true);
          expect(r, r.message).to.include({ ok: false, stage: 'hold', aborted: true });
          expect(r.message).to.match(why).and.to.contain('MongoDB is the store and writable again');
          expect(Boolean(r.resumable)).to.equal(resumable);
          expect(await mode()).to.equal('active');
          expect(await store()).to.include({ backend: 'mongo', readonly: true });
          expect(await lockFree()).to.equal(true);
        });

      it('the freeze budget running out while held aborts and gives MongoDB back, and a flip after it is ignored', async () => {
        const id = await runRow();
        // the budget is used up as the cut is held: the wait gets what is left of it, nothing
        const { r } = await heldCut(id, async (input) => void input.write(`flip ${id} 2\n`), (o) => {
          o.maxFreezeMs = 0;
        });
        expect(r, r.message).to.include({ ok: false, stage: 'hold', aborted: true });
        expect(r.message).to.match(/budget was used up/).and.to.contain('MongoDB is the store and writable again');
        expect(r.resumable).to.equal(undefined);
        expect(await mode()).to.equal('active');
        expect(await store()).to.include({ backend: 'mongo', readonly: true });
      });

      it('a flip from a caller whose run moved to the next generation is refused in the flip transaction: nothing flips and MongoDB is given back', async () => {
        const id = await runRow(2);
        const epoch = (await store()).epoch;
        const { r } = await heldCut(id, async (input) => {
          // a new leader attached: its generation bump is an update of the same row
          await sql("UPDATE platform.jobs SET progress = jsonb_set(progress, '{gen}', '3') WHERE id = $1", [id]);
          input.write(`flip ${id} 2\n`);
        });
        expect(r, r.message).to.include({ ok: false, aborted: true });
        expect(r.message).to.contain(`run job ${id} is not running at generation 2: the flip was refused`).and.to.contain('MongoDB is the store and writable again');
        expect(await mode()).to.equal('active');
        expect(await store()).to.include({ backend: 'mongo', readonly: true, epoch });
      });

      it('a run that is no longer running cannot flip either', async () => {
        const id = await runRow(2);
        const { r } = await heldCut(id, async (input) => {
          await sql("UPDATE platform.jobs SET status = 'failed' WHERE id = $1", [id]);
          input.write(`flip ${id} 2\n`);
        });
        expect(r.message).to.contain('the flip was refused');
        expect(await mode()).to.equal('active');
        expect(await store()).to.include({ backend: 'mongo', readonly: true });
      });

      it('while a cut is held, unfreeze refuses and MongoDB stays frozen', async () => {
        const id = await runRow();
        const { r } = await heldCut(id, async (input) => {
          let ran = false;
          expect(await unlessHeld(w.rt, async () => (ran = true))).to.deep.equal({ held: true });
          expect(ran).to.equal(false);
          const second = await cut({ hold: { runJob: id, input: new PassThrough() } });
          expect(second, 'a second held cut-over').to.include({ ok: false, stage: 'fence' });
          expect(await mode()).to.equal('readonly');
          input.write('abort\n');
        });
        expect(r).to.include({ aborted: true });
        expect(await mode()).to.equal('active');
      });

      it('a held cut refuses before the freeze while another process holds the store, and changes nothing', async () => {
        const id = await runRow();
        const other = await takeDocsHold(w.rt);
        expect(other, 'the test holds the store').to.not.equal(null);
        try {
          const { r, acted } = await heldCut(id, async () => undefined);
          expect(acted, 'never held').to.equal(false);
          expect(r, r.message).to.include({ ok: false, stage: 'hold' });
          expect(r.message).to.match(/another cut-over is held on this store; nothing was changed/);
          expect(r.aborted, 'refused, not aborted: an abort would unfreeze under the other cut').to.equal(undefined);
          expect(r.steps.map((s) => s.step), 'it neither drained nor froze').to.deep.equal(['F0 precheck']);
          expect(await mode()).to.equal('active');
        } finally {
          await other?.end();
        }
      });

      it('losing the hold connection while held gives MongoDB back, reports, and can be started again', async () => {
        const id = await runRow();
        const epoch = (await store()).epoch;
        const { r, acted } = await heldCut(id, async () => {
          const killed = await sql("SELECT pg_terminate_backend(pid) AS t FROM pg_stat_activity WHERE application_name = 'docstore-migrate hold'");
          expect(killed, 'one hold session').to.deep.equal([{ t: true }]);
        });
        expect(acted, 'the cut was held').to.equal(true);
        expect(r, r.message).to.include({ ok: false, stage: 'hold', aborted: true, resumable: true });
        expect(r.message).to.match(/the hold lock was lost/).and.to.contain('MongoDB is the store and writable again');
        expect(await mode()).to.equal('active');
        expect(await store()).to.include({ backend: 'mongo', readonly: true, epoch });
        expect(await lockFree()).to.equal(true);
      });

      it('the hold is let go only after MongoDB is unfrozen: a process waiting for it never finds MongoDB frozen', async () => {
        const id = await runRow();
        const admin = w.mongo.client.db('admin');
        let seen: string | undefined;
        try {
          const { r } = await heldCut(id, async (input) => {
            // the abort's unfreeze (the cut's next update) answers only after 1.5 s: a hold let go before it is seen in that time
            await admin.command({ configureFailPoint: 'failCommand', mode: { times: 1 }, data: { failCommands: ['update'], blockConnection: true, blockTimeMS: 1500, appName: 'docstore-migrate' } });
            const waiter = new Client({ connectionString: w.rt.cfg.pgMigrateUrl, options: '-c statement_timeout=60000' });
            await waiter.connect();
            try {
              const got = waiter.query('SELECT pg_advisory_lock($1)', [K_DOCS_HOLD]).then(async () => void (seen = await mode()));
              input.write('abort\n');
              await got;
            } finally {
              await waiter.end();
            }
          });
          expect(r, r.message).to.include({ ok: false, stage: 'hold', aborted: true });
        } finally {
          await admin.command({ configureFailPoint: 'failCommand', mode: 'off' });
        }
        expect(seen, 'the fence when the hold became free').to.equal('active');
      });

      it('a write that reaches MongoDB while the cut is held fails the freeze check of the flip (regression guard)', async () => {
        const id = await runRow(2);
        const { r } = await heldCut(id, async (input) => {
          await w.rt.db().collection('users').updateOne({}, { $set: { fullName: 'written while held' } });
          input.write(`flip ${id} 2\n`);
        });
        expect(r, r.message).to.include({ ok: false, stage: 'F8', aborted: true });
        expect(r.message).to.contain('the fence leaked');
        expect(await mode()).to.equal('active');
        expect(await store()).to.include({ backend: 'mongo', readonly: true });
      });
    });
  });
}
