/**
 * P9 BR-2, BR-4, BR-5 on a MongoDB replica set: one session of two exported
 * from a source database and restored into a fresh one; a restore into a
 * database that holds the session, and a changed archive, are refused before
 * anything is written. (The drill with a resumed engine run is BR-3, Python.)
 *
 *   MONGO_IT_URI=mongodb://localhost:<port>/?replicaSet=rs0 npx mocha --no-config \
 *     --require reflect-metadata --require ts-node/register --exit \
 *     tests/modules/agent-harness/session-backup.mongo.itest.ts
 */
import { expect } from 'chai';
import { mkdir, mkdtemp, readdir, readFile, rm, stat, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import mongoose, { Connection } from 'mongoose';
import { BSON, ObjectId } from 'mongodb';
import { MongoSessionBackup } from '../../../src/libs/repositories/agent-harness/session-backup/mongo';
import {
  archiveFileDigest,
  manifestDigest,
  SessionBackupManifest,
  SessionBackupRefused,
} from '../../../src/modules/agent-harness/domain/session-backup';

const { EJSON } = BSON;
import { runSessionBackupCli } from '../../../src/modules/agent-harness/ops/session-backup-cli';
import { harnessMongoUri } from './support/harness-mongo';

const ORG = new ObjectId().toHexString();
const KEEP = new ObjectId().toHexString();
const OTHER = new ObjectId().toHexString();

async function seed(db: NonNullable<Connection['db']>, sessionId: string, tag: string): Promise<void> {
  const runId = `run-${tag}`;
  const citation = new ObjectId();
  await db.collection('agentRuns').insertOne({ orgId: ORG, sessionId, runId, status: 'queued' });
  await db.collection('sessionEvents').insertMany([
    { orgId: ORG, sessionId, streamId: sessionId, seq: 1, type: 'run.admitted', runId, sealed: Buffer.from(tag) },
    { orgId: ORG, sessionId, streamId: `${sessionId}:child`, seq: 1, type: 'child.spawned', runId },
  ]);
  await db.collection('sessionStreamCounters').insertMany([
    { orgId: ORG, streamId: sessionId, lastSeq: 1 },
    { orgId: ORG, streamId: `${sessionId}:child`, lastSeq: 1 },
  ]);
  await db.collection('chatSessions').insertOne({ _id: new ObjectId(sessionId), orgId: new ObjectId(ORG), title: tag });
  await db.collection('chatSessionMessages').insertOne({
    sessionId: new ObjectId(sessionId),
    orgId: new ObjectId(ORG),
    citations: [{ citationId: citation }],
  });
  await db.collection('citations').insertOne({ _id: citation, metadata: { orgId: ORG } });
  await db.collection('agentCommandReceipts').insertOne({ orgId: ORG, runId, commandId: `cmd-${tag}` });
  await db.collection('agentJournalPayloads').insertOne({ _id: `p-${tag}` as never, orgId: ORG, owner: { sessionId, runId } });
  await db.collection('agentWorkspaceManifests').insertMany([
    { orgId: ORG, workspaceId: `ws:${sessionId}`, revision: 1 },
    { orgId: ORG, workspaceId: `ws:${sessionId}:skills:abc`, revision: 1 },
  ]);
  await db.collection('agentWorkspaceHeads').insertOne({ orgId: ORG, workspaceId: `ws:${sessionId}`, revision: 1 });
  await db.collection('agentWorkspaceKeys').insertOne({ orgId: ORG, sessionId, keyId: `k-${tag}` });
  await db.collection('agentEventCounters').insertOne({ orgId: ORG, sessionId, next: 2 });
}

describe('session backup and restore (P9, Mongo replica set)', function () {
  this.timeout(60_000);
  let source: Connection;
  let target: Connection;
  let archive: string;

  before(async () => {
    const uri = harnessMongoUri();
    source = await mongoose.createConnection(uri, { dbName: `pxh_p9_backup_src_${process.pid}` }).asPromise();
    target = await mongoose.createConnection(uri, { dbName: `pxh_p9_backup_dst_${process.pid}` }).asPromise();
    await seed(source.db!, KEEP, 'keep');
    await seed(source.db!, OTHER, 'other');
    await source.db!.collection('agentHarnessDataKeys').insertOne({ orgId: ORG, version: 1, wrapped: 'w' });
    await source.db!.collection('agentAuditRecords').insertOne({ orgId: ORG, sessionId: KEEP });
    await source.db!.collection('outbox_events').insertOne({ orderingKey: 'run-keep' });
    archive = await mkdtemp(join(tmpdir(), 'pxh-p9-backup-'));
  });

  after(async () => {
    await source.dropDatabase();
    await target.dropDatabase();
    await source.close();
    await target.close();
    await rm(archive, { recursive: true, force: true });
  });

  it('BR-2: exports exactly one session (and its org keys) and restores it into a fresh database', async () => {
    const manifest = await new MongoSessionBackup(source.db!).export(ORG, KEEP, archive);
    const counts = Object.fromEntries(Object.entries(manifest.collections).map(([k, v]) => [k, v.documents]));
    expect(counts).to.include({
      agentRuns: 1,
      sessionEvents: 2,
      sessionStreamCounters: 2,
      chatSessions: 1,
      chatSessionMessages: 1,
      citations: 1,
      agentCommandReceipts: 1,
      agentJournalPayloads: 1,
      agentWorkspaceManifests: 2,
      agentWorkspaceHeads: 1,
      agentWorkspaceKeys: 1,
      agentEventCounters: 1,
      agentHarnessDataKeys: 1,
    });
    expect(manifest.collections).to.not.have.property('agentAuditRecords');
    expect(manifest.collections).to.not.have.property('outbox_events');
    const text = await readFile(join(archive, 'sessionEvents.ndjson'), 'utf-8');
    expect(text).to.not.include(OTHER);

    await new MongoSessionBackup(target.db!).restore(archive);
    const restored = target.db!;
    expect(await restored.collection('agentRuns').countDocuments({ sessionId: KEEP })).to.equal(1);
    expect(await restored.collection('agentRuns').countDocuments({ sessionId: OTHER })).to.equal(0);
    const event = await restored.collection('sessionEvents').findOne({ sessionId: KEEP, seq: 1, streamId: KEEP });
    expect(Buffer.from((event!['sealed'] as { buffer: Uint8Array }).buffer).toString()).to.equal('keep');
    const chat = await restored.collection('chatSessions').findOne({ _id: new ObjectId(KEEP) });
    expect(chat?.['title']).to.equal('keep');
    expect(await restored.collection('agentAuditRecords').countDocuments({})).to.equal(0);
  });

  it('CLEANUP-S2: the archive (plaintext messages and citations) is readable by its maker only: directory 0700, files 0600, also when overwritten', async () => {
    await mkdir(archive, { recursive: true, mode: 0o755 });
    await writeFile(join(archive, 'chatSessions.ndjson'), 'old', { mode: 0o644 });
    await new MongoSessionBackup(source.db!).export(ORG, KEEP, archive);
    expect((await stat(archive)).mode & 0o777).to.equal(0o700);
    const names = await readdir(archive);
    expect(names).to.include.members(['manifest.json', 'chatSessions.ndjson']);
    for (const name of names) {
      expect((await stat(join(archive, name))).mode & 0o777, name).to.equal(0o600);
    }
  });

  it('BR-4: a database that already holds the session is refused, nothing written', async () => {
    const before = await target.db!.collection('sessionEvents').countDocuments({});
    try {
      await new MongoSessionBackup(target.db!).restore(archive);
      expect.fail('restored over an existing session');
    } catch (error) {
      expect(error).to.be.instanceOf(SessionBackupRefused);
      expect((error as SessionBackupRefused).reasonCode).to.equal('session_exists');
    }
    expect(await target.db!.collection('sessionEvents').countDocuments({})).to.equal(before);
  });

  it('restores a chat citation an older write left with text as references and hashes only (MEM-V2-CIT-1a)', async () => {
    const from = await mongoose.createConnection(harnessMongoUri(), { dbName: `pxh_cit1a_backup_src_${process.pid}` }).asPromise();
    const into = await mongoose.createConnection(harnessMongoUri(), { dbName: `pxh_cit1a_backup_dst_${process.pid}` }).asPromise();
    const dir = await mkdtemp(join(tmpdir(), 'pxh-cit1a-backup-'));
    try {
      await seed(from.db!, KEEP, 'keep');
      // A document written before the rules (raw driver, as an older Node or a hand-made archive could hold it).
      await from.db!.collection('citations').updateMany({}, {
        $set: { content: 'SECRET', metadata: { orgId: ORG, recordId: 'chat-1', sourceKind: 'Chat', blockId: 'pv-1', quote: { exact: 'SECRET' }, blockText: 'SECRET' } },
      });
      await new MongoSessionBackup(from.db!).export(ORG, KEEP, dir);
      await new MongoSessionBackup(into.db!).restore(dir);
      const restored = await into.db!.collection('citations').find({}).toArray();
      expect(restored).to.have.length(1);
      expect(restored[0]!['content']).to.equal('');
      expect(restored[0]!['metadata']).to.deep.equal({ orgId: ORG, recordId: 'chat-1', sourceKind: 'chat', blockId: 'pv-1' });
    } finally {
      await from.dropDatabase();
      await into.dropDatabase();
      await from.close();
      await into.close();
      await rm(dir, { recursive: true, force: true });
    }
  });

  it('BR-5: a changed archive is refused before any write', async () => {
    const fresh = await mongoose
      .createConnection(harnessMongoUri(), { dbName: `pxh_p9_backup_bad_${process.pid}` })
      .asPromise();
    try {
      const file = join(archive, 'agentRuns.ndjson');
      const original = await readFile(file, 'utf-8');
      await writeFile(file, original.replace('queued', 'running'));
      try {
        await new MongoSessionBackup(fresh.db!).restore(archive);
        expect.fail('restored a changed archive');
      } catch (error) {
        expect((error as SessionBackupRefused).reasonCode).to.equal('archive_corrupt');
      }
      expect(await fresh.db!.collection('agentRuns').countDocuments({})).to.equal(0);
      await writeFile(file, original);
    } finally {
      await fresh.dropDatabase();
      await fresh.close();
    }
  });

  /** The archive with one more document in `name`, its digests made to match, restored into a fresh database. */
  async function restoreWithAdded(name: string, document: Record<string, unknown>, from = archive): Promise<{ refused: unknown; written: number }> {
    const copy = await mkdtemp(join(tmpdir(), 'pxh-p9-added-'));
    const fresh = await mongoose
      .createConnection(harnessMongoUri(), { dbName: `pxh_p9_backup_added_${process.pid}` })
      .asPromise();
    try {
      for (const file of await readdir(from)) await writeFile(join(copy, file), await readFile(join(from, file)));
      const manifest = JSON.parse(await readFile(join(copy, 'manifest.json'), 'utf-8')) as SessionBackupManifest;
      const file = join(copy, `${name}.ndjson`);
      const before = name in manifest.collections ? await readFile(file, 'utf-8') : '';
      const text = [before, EJSON.stringify(document, { relaxed: false })].filter((line) => line !== '').join('\n');
      await writeFile(file, text);
      manifest.collections[name] = { documents: (manifest.collections[name]?.documents ?? 0) + 1, sha256: archiveFileDigest(text) };
      manifest.digest = manifestDigest(manifest.collections, archiveFileDigest);
      await writeFile(join(copy, 'manifest.json'), JSON.stringify(manifest));
      const refused = await new MongoSessionBackup(fresh.db!).restore(copy).then(() => null, (error: unknown) => error);
      let written = 0;
      for (const collection of await fresh.db!.listCollections().toArray()) {
        written += await fresh.db!.collection(collection.name).countDocuments({});
      }
      return { refused, written };
    } finally {
      await fresh.dropDatabase();
      await fresh.close();
      await rm(copy, { recursive: true, force: true });
    }
  }

  it("a document of another org in the archive is refused before any write, as on PostgreSQL", async () => {
    const foreign = new ObjectId().toHexString();
    for (const [name, document] of [
      ['agentRuns', { orgId: foreign, sessionId: KEEP, runId: 'run-foreign', status: 'queued' }],
      ['chatSessionMessages', { sessionId: new ObjectId(KEEP), orgId: new ObjectId(foreign) }],
      ['citations', { _id: new ObjectId(), metadata: { orgId: foreign } }],
      ['agentHarnessDataKeys', { orgId: foreign, version: 1, wrapped: 'w' }],
    ] as const) {
      const { refused, written } = await restoreWithAdded(name, document);
      expect(refused, name).to.be.instanceOf(SessionBackupRefused);
      expect((refused as SessionBackupRefused).reasonCode, name).to.equal('archive_corrupt');
      expect(written, name).to.equal(0);
    }
  });

  it("an export given the ids in capitals is the whole session: the org's id as stored, the session's as given", async () => {
    const upper = await mkdtemp(join(tmpdir(), 'pxh-p9-backup-upper-'));
    try {
      // The session was stored in lowercase, as the server makes it; the operator names it in capitals.
      const manifest = await new MongoSessionBackup(source.db!).export(ORG.toUpperCase(), KEEP.toUpperCase(), upper);
      expect(manifest.orgId).to.equal(ORG);
      expect(manifest.sessionId).to.equal(KEEP.toUpperCase());
      const counts = Object.fromEntries(Object.entries(manifest.collections).map(([k, v]) => [k, v.documents]));
      // The string-keyed stores too, not only the ObjectId-keyed ones.
      expect(counts).to.include({ agentRuns: 1, sessionEvents: 2, agentWorkspaceManifests: 2, chatSessions: 1, chatSessionMessages: 1, citations: 1, agentHarnessDataKeys: 1 });
    } finally {
      await rm(upper, { recursive: true, force: true });
    }
  });

  it('an export of a session a run stored in capitals has that run: the session id is kept as given', async () => {
    const upperSession = new ObjectId().toHexString().toUpperCase();
    const dir = await mkdtemp(join(tmpdir(), 'pxh-p9-backup-upper-session-'));
    await source.db!.collection('agentRuns').insertOne({ orgId: ORG, sessionId: upperSession, runId: 'run-upper-session', status: 'queued' });
    try {
      const manifest = await new MongoSessionBackup(source.db!).export(ORG, upperSession, dir);
      expect(manifest.sessionId).to.equal(upperSession);
      expect(manifest.collections.agentRuns?.documents).to.equal(1);
    } finally {
      await source.db!.collection('agentRuns').deleteOne({ runId: 'run-upper-session' });
      await rm(dir, { recursive: true, force: true });
    }
  });

  it("an older archive that names the org in capitals restores its ObjectId-keyed documents, and refuses a string org in other capitals", async () => {
    // As an export made before the ids were lowercased: the manifest in capitals, the string-keyed stores missing.
    const older = await mkdtemp(join(tmpdir(), 'pxh-p9-backup-older-'));
    const base = await mkdtemp(join(tmpdir(), 'pxh-p9-backup-older-base-'));
    const fresh = await mongoose
      .createConnection(harnessMongoUri(), { dbName: `pxh_p9_backup_older_${process.pid}` })
      .asPromise();
    try {
      // Its own export, so the test runs alone too (`--grep`).
      const manifest = await new MongoSessionBackup(source.db!).export(ORG, KEEP, base);
      const kept = ['chatSessions', 'chatSessionMessages'];
      for (const name of kept) await writeFile(join(older, `${name}.ndjson`), await readFile(join(base, `${name}.ndjson`)));
      manifest.collections = Object.fromEntries(kept.map((name) => [name, manifest.collections[name]!]));
      manifest.digest = manifestDigest(manifest.collections, archiveFileDigest);
      manifest.orgId = ORG.toUpperCase();
      await writeFile(join(older, 'manifest.json'), JSON.stringify(manifest));
      await new MongoSessionBackup(fresh.db!).restore(older);
      expect(await fresh.db!.collection('chatSessions').countDocuments({ _id: new ObjectId(KEEP) })).to.equal(1);
      const { refused, written } = await restoreWithAdded(
        'agentRuns', { orgId: ORG, sessionId: KEEP, runId: 'run-lowercase', status: 'queued' }, older,
      );
      expect(refused).to.be.instanceOf(SessionBackupRefused);
      expect((refused as SessionBackupRefused).reasonCode).to.equal('archive_corrupt');
      expect(written).to.equal(0);
    } finally {
      await fresh.dropDatabase();
      await fresh.close();
      await rm(older, { recursive: true, force: true });
      await rm(base, { recursive: true, force: true });
    }
  });

  it('a collection the backup does not write is refused before any write, as on PostgreSQL', async () => {
    const { refused, written } = await restoreWithAdded('users', { orgId: new ObjectId(ORG), email: 'x' });
    expect(refused).to.be.instanceOf(SessionBackupRefused);
    expect((refused as SessionBackupRefused).reasonCode).to.equal('archive_format');
    expect(written).to.equal(0);
  });

  it('the CLI exports and refuses with exit codes', async () => {
    const out = await mkdtemp(join(tmpdir(), 'pxh-p9-cli-'));
    const uri = harnessMongoUri();
    const dbName = `pxh_p9_backup_src_${process.pid}`;
    try {
      expect(await runSessionBackupCli(['export', '--mongo-uri', uri, '--db', dbName, '--org', ORG, '--session', KEEP, '--out', out])).to.equal(0);
      expect(
        await runSessionBackupCli(['restore', '--mongo-uri', uri, '--db', `pxh_p9_backup_dst_${process.pid}`, '--in', out]),
      ).to.equal(1);
      expect(await runSessionBackupCli(['restore', '--mongo-uri', uri])).to.equal(2);
    } finally {
      await rm(out, { recursive: true, force: true });
    }
  });
});
