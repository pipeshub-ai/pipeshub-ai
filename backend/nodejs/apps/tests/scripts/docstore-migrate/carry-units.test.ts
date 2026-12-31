/**
 * The carriers without a database (R45-CARRY, in `npm test`): how a document is read (`sourceDoc`), what row it becomes and what a
 * row gives back (`DocTable`), what the coding-engine carrier calls for, and the steps' logic (copy, follow events, verify,
 * rollback) against an in-memory MongoDB and a recording PostgreSQL. The same steps run on PostgreSQL in carry.itest.ts.
 */
import 'reflect-metadata';
import { expect } from 'chai';
import mongoose from 'mongoose';
import { Binary, Int32, Long, ObjectId } from 'mongodb';
import { sourceDoc, canonicalText, withObjectIds } from '../../../src/scripts/docstore-migrate/carry/plain';
import { DocTable } from '../../../src/scripts/docstore-migrate/carry/doc-table';
import { DATA_KEY_AND_WORKSPACE_TABLES } from '../../../src/scripts/docstore-migrate/carry/keys-workspaces';
import { AUDIT_TABLES } from '../../../src/scripts/docstore-migrate/carry/audit';
import { CONTROL_PLANE_TABLES } from '../../../src/scripts/docstore-migrate/carry/control-plane';
import { DURABLE_RUN_TABLES } from '../../../src/scripts/docstore-migrate/carry/durable-runs';
import { ERASURE_TABLES } from '../../../src/scripts/docstore-migrate/carry/erasure';
import { LEDGER_TABLES } from '../../../src/scripts/docstore-migrate/carry/ledgers';
import { PEOPLE_TABLES } from '../../../src/scripts/docstore-migrate/carry/people';
import { CODING_ENGINE_CHOICES } from '../../../src/scripts/docstore-migrate/carry/choices';
import { BUILT_IN_CARRIERS, CARRIERS, EDITION_CARRIERS } from '../../../src/scripts/docstore-migrate/carry';
import { EDITION_DOCSTORE_COVERAGE } from '../../../src/edition';
import {
  accountsChangedCarried,
  applyCarried,
  filterQuery,
  mongoCarry,
  releaseCarried,
  copyCarried,
  resyncCarried,
  writeWithDocuments,
  restoreCarried,
  verifyCarried,
  type CarryPg,
} from '../../../src/scripts/docstore-migrate/carry/run';
import type { Carrier, CarryFilter, CarryMongo, Doc, SourceDoc } from '../../../src/scripts/docstore-migrate/carry/types';
// the models of the collections the tables carry, for what each stamps on its documents
import '../../../src/libs/repositories/control-plane/installations/schema/installations.schema';
import '../../../src/libs/repositories/control-plane/policy/schema/policy.schema';
import '../../../src/libs/repositories/control-plane/catalog/schema/catalog.schema';
import '../../../src/libs/repositories/agent-harness/audit/schema/audit.schema';
import '../../../src/libs/repositories/agent-harness/data-protection/schema/data-protection.schema';
import '../../../src/libs/repositories/agent-harness/execution/schema/execution.schema';
import '../../../src/libs/repositories/agent-harness/inbox/schema/inbox.schema';
import '../../../src/libs/repositories/agent-harness/journal/schema/journal.schema';
import '../../../src/libs/repositories/agent-harness/memory/schema/memory-tombstone.schema';
import '../../../src/libs/repositories/agent-harness/pending-reaps/schema/pending-reaps.schema';
import '../../../src/libs/repositories/agent-harness/schedules/schema/schedules.schema';
import '../../../src/libs/repositories/agent-harness/session-forks/schema/session-forks.schema';
import { FakeCarryMongo } from './fake-carry-mongo';
import * as fx from './carry-fixtures';
import { MAPPINGS } from '../../../src/scripts/docstore-migrate/mapping';
import { SourceReport, prepareSource } from '../../../src/scripts/docstore-migrate/source';
import { decodeDoc } from '../../../src/scripts/docstore-migrate/decode';
import { fillSlackThreadOrgs } from '../../../src/scripts/docstore-migrate/slack-threads';

const table = (collection: string): DocTable => new DocTable(DATA_KEY_AND_WORKSPACE_TABLES.find((s) => s.collection === collection)!);

/** The row as `to_jsonb` gives it back: the statement's JSON text parsed. */
const asStored = (row: Record<string, unknown>): Record<string, unknown> =>
  Object.fromEntries(Object.entries(row).map(([k, v]) => [k, ['doc', 'labels', 'entries'].includes(k) && typeof v === 'string' ? JSON.parse(v) : v]));

/** A PostgreSQL that runs nothing: the carriers given to the steps here are fakes. */
const noPg: CarryPg = (fn) => fn({} as never);

describe('docstore-migrate carriers without a database (R45-CARRY)', () => {
  describe('reading a document (sourceDoc)', () => {
    it('keeps an ObjectId _id as lower-case hex and a string _id as it is (a data key id is case-sensitive)', () => {
      expect(sourceDoc({ _id: new ObjectId('ABCDEFABCDEFABCDEFABCDEF'.toLowerCase()), a: 1 }, 'c')).to.deep.include({ id: 'abcdefabcdefabcdefabcdef', oid: true });
      expect(sourceDoc({ _id: 'Kid-B2', a: 1 }, 'c')).to.deep.include({ id: 'Kid-B2', oid: false, doc: { a: 1 } });
    });

    it('reads BSON numbers and bytes as the stores keep them, and refuses a value the PostgreSQL store does not keep, naming its path', () => {
      const d = sourceDoc({ _id: 'x', i: new Int32(4), l: Long.fromNumber(5), b: new Binary(Buffer.from('hi')), at: new Date(5), n: { deep: [new Int32(1)] } }, 'c');
      expect(d.refused).to.equal(undefined);
      expect(d.doc.i).to.equal(4);
      expect(d.doc.l).to.equal(5);
      expect(Buffer.isBuffer(d.doc.b) && (d.doc.b as Buffer).toString()).to.equal('hi');
      expect(d.doc.at).to.be.instanceOf(Date);
      expect(d.doc.n).to.deep.equal({ deep: [1] });
      const bad = sourceDoc({ _id: 'x', inner: { ref: new ObjectId() } }, 'agentWorkspaceHeads');
      expect(bad.refused).to.contain('agentWorkspaceHeads x').and.contain('inner.ref').and.contain('ObjectId');
      expect(sourceDoc({ _id: 'x', big: Long.fromString('9007199254740993') }, 'c').refused).to.contain('beyond 2^53');
    });

    it('reads only the picked paths, and an organisation id that is an ObjectId as hex', () => {
      const d = sourceDoc({ _id: fx.USER, orgId: new ObjectId(fx.ORG), email: 'a@x', codingEngine: 'codex', other: new ObjectId() }, 'users', {
        pick: ['codingEngine', 'orgId'],
        idPaths: ['orgId'],
      });
      expect(d.refused).to.equal(undefined);
      expect(d.doc).to.deep.equal({ codingEngine: 'codex', orgId: fx.ORG });
    });

    it('with oids, reads every ObjectId as hex and lists where it was, and withObjectIds gives the same document back', () => {
      const [a, b, c] = [new ObjectId(), new ObjectId(), new ObjectId()];
      const raw = { _id: new ObjectId(), orgId: a, name: a.toHexString(), refs: [b, 'x', { deep: c }], at: new Date(7) };
      const d = sourceDoc(raw, 'c', { oids: true });
      expect(d.refused).to.equal(undefined);
      expect(d.doc).to.deep.equal({ orgId: a.toHexString(), name: a.toHexString(), refs: [b.toHexString(), 'x', { deep: c.toHexString() }], at: new Date(7) });
      // a string that looks like an id stays a string: only the places that held an ObjectId are listed
      expect(d.oidPaths).to.deep.equal([['orgId'], ['refs', 0], ['refs', 2, 'deep']]);
      const rest: Partial<typeof raw> = { ...raw };
      delete rest._id;
      expect(withObjectIds(structuredClone(d.doc), d.oidPaths!)).to.deep.equal(rest);
      expect(sourceDoc(raw, 'c').refused, 'without oids an ObjectId inside is still refused').to.contain('orgId');
      expect(() => withObjectIds({ a: 'nope' }, [['a']])).to.throw(/holds no ObjectId/);
      expect(() => withObjectIds({ a: {} }, [['a', 'b', 'c']])).to.throw(/holds no ObjectId/);
    });

    it('a key named __proto__ is kept as a field of its own (read and given back), never set through the prototype accessor', () => {
      const id = new ObjectId();
      const raw = JSON.parse(`{"_id": "x", "__proto__": "${id.toHexString()}", "inner": {"__proto__": {"n": 1}}}`) as Record<string, unknown>;
      Object.defineProperty(raw, '__proto__', { value: id, enumerable: true, writable: true, configurable: true });
      const d = sourceDoc(raw, 'c', { oids: true });
      expect(Object.prototype.hasOwnProperty.call(d.doc, '__proto__'), 'an own field').to.equal(true);
      expect(Object.getOwnPropertyDescriptor(d.doc, '__proto__')?.value).to.equal(id.toHexString());
      expect(Object.getOwnPropertyDescriptor(d.doc.inner as object, '__proto__')?.value).to.deep.equal({ n: 1 });
      expect(d.oidPaths).to.deep.equal([['__proto__']]);
      const back = withObjectIds(d.doc, d.oidPaths!);
      expect(Object.getOwnPropertyDescriptor(back, '__proto__')?.value).to.be.instanceOf(ObjectId);
      // without oids it is refused, as any ObjectId inside a document
      expect(sourceDoc(raw, 'c').refused).to.contain('__proto__');
    });

    it('with oids, an ObjectId at an idPaths path is listed too, so it is given back as an ObjectId', () => {
      const org = new ObjectId();
      const d = sourceDoc({ _id: 'x', orgId: org, other: new ObjectId() }, 'c', { oids: true, idPaths: ['orgId'] });
      expect(d.doc.orgId).to.equal(org.toHexString());
      expect(d.oidPaths).to.deep.equal([['orgId'], ['other']]);
      expect(withObjectIds(d.doc, d.oidPaths!).orgId).to.be.instanceOf(ObjectId);
    });
  });

  describe('data keys and workspaces (DocTable)', () => {
    for (const [collection, docs] of Object.entries({
      agentHarnessDataKeys: fx.dataKeys(),
      agentWorkspaceHeads: fx.workspaceHeads(),
      agentWorkspaceManifests: fx.workspaceManifests(),
      agentWorkspaceKeys: fx.workspaceKeys(),
    }))
      it(`${collection}: every document comes back whole from the row it becomes`, () => {
        const t = table(collection);
        for (const raw of docs) {
          const src = sourceDoc(raw, collection);
          const back = t.docOf(asStored(t.rowOf(src)));
          expect(canonicalText(back), `${collection} ${src.id}`).to.equal(canonicalText(t.expectedDoc(src, () => undefined)));
        }
      });

    it('a data key is a row of typed columns keyed by its id; a key made before seals were counted reads zero (listed)', () => {
      const t = table('agentHarnessDataKeys');
      const [, old] = fx.dataKeys();
      const notes: string[] = [];
      const src = sourceDoc(old!, 'agentHarnessDataKeys');
      expect(t.rowOf(src)).to.deep.equal({ org_id: fx.ORG, kid: 'Kid-B2', version: 2, kek_id: 'kek-1', wrapped: 'd3JhcHBlZC1rZXktMg==', created_at_ms: 1_700_000_100_000, seals: 0, region: 'default' });
      expect(t.expectedDoc(src, (n) => notes.push(n)).seals).to.equal(0);
      expect(notes).to.deep.equal(['agentHarnessDataKeys: absent seals read as 0', 'agentHarnessDataKeys: absent region read as "default"']);
    });

    it('the region the app stamps on a document comes back from the region column, in a table with no doc column', () => {
      const anchor = { ...fx.auditChain().anchors[0]!, region: 'eu' };
      const t = new DocTable(AUDIT_TABLES.find((s) => s.collection === 'agentAuditAnchors')!);
      const src = sourceDoc(anchor, 'agentAuditAnchors');
      expect(t.rowOf(src).region).to.equal('eu');
      expect(canonicalText(t.docOf(asStored(t.rowOf(src))))).to.equal(canonicalText(src.doc));
    });

    it('a pending sandbox reap, whose table has no region column, gets back the region this tool runs in; another one is listed', () => {
      const t = new DocTable(DURABLE_RUN_TABLES.find((s) => s.collection === 'agentSandboxReaps')!);
      const reap = { _id: 'r1', orgId: fx.ORG, labels: { orgId: fx.ORG }, failures: 1, nextAttemptAt: 5, createdAt: 4, lastErrorType: 'busy' };
      for (const [region, notes] of [
        ['default', []],
        ['eu', ['agentSandboxReaps: region is not carried, read as "default"']],
      ] as const) {
        const got: string[] = [];
        const src = sourceDoc({ ...reap, region }, 'agentSandboxReaps');
        const row = t.rowOf(src);
        expect(row).to.not.have.property('region');
        expect(canonicalText(t.docOf(asStored(row)))).to.equal(canonicalText(t.expectedDoc(src, (n) => got.push(n))));
        expect(got).to.deep.equal(notes);
      }
    });

    it('a stream counter keeps its redaction count and leaves the index mark behind, listed, so the stream is indexed again', () => {
      const t = new DocTable(DURABLE_RUN_TABLES.find((s) => s.collection === 'sessionStreamCounters')!);
      const counter = { _id: new ObjectId(), orgId: fx.ORG, streamId: 's1', lastSeq: 2, ts: new Date(0), region: 'default', refsIndexed: true };
      for (const extra of [{}, { rev: 4 }]) {
        const src = sourceDoc({ ...counter, ...extra }, 'sessionStreamCounters');
        const notes: string[] = [];
        const back = t.docOf(asStored(t.rowOf(src)));
        expect(canonicalText(back)).to.equal(canonicalText(t.expectedDoc(src, (n) => notes.push(n))));
        expect(back).to.not.have.property('refsIndexed');
        expect(back.rev).to.equal((extra as { rev?: number }).rev);
        expect(notes).to.deep.equal(['sessionStreamCounters: refsIndexed is not carried']);
      }
    });

    it('a control-plane document, which MongoDB never stamps, comes back without a region', () => {
      const t = new DocTable(CONTROL_PLANE_TABLES.find((s) => s.collection === 'cpGrants')!);
      const src = sourceDoc({ _id: `${fx.ORG}:agent:a1`, orgId: fx.ORG, subject: 'agent:a1', entries: [], revision: 1 }, 'cpGrants');
      const notes: string[] = [];
      expect(canonicalText(t.expectedDoc(src, (n) => notes.push(n)))).to.equal(canonicalText(src.doc));
      expect(canonicalText(t.docOf(asStored(t.rowOf(src))))).to.equal(canonicalText(src.doc));
      expect(notes).to.deep.equal([]);
    });

    it('a table says its documents may carry a region when their model stamps one and no doc or column of its own holds it', () => {
      const stamped = new Map(Object.values(mongoose.models).map((m) => [m.collection.name, m.schema.pathType('region') === 'real']));
      const specs = [AUDIT_TABLES, CONTROL_PLANE_TABLES, DATA_KEY_AND_WORKSPACE_TABLES, DURABLE_RUN_TABLES, ERASURE_TABLES, LEDGER_TABLES, PEOPLE_TABLES].flat();
      const bare = specs.filter((s) => !s.doc && !(s.columns ?? []).some((c) => c.path === 'region'));
      expect(bare.filter((s) => s.regionStamped)).to.have.length(14);
      expect(bare.filter((s) => !stamped.has(s.collection))).to.deep.equal([]);
      // A marked table takes a document with or without a region, an unmarked one only without. The audit linker, the only writer of the
      // heads, goes past the model that would stamp them. So do the stream counters, Inbox settings and admission quotas; they stay marked.
      stamped.set('agentAuditHeads', false);
      for (const s of bare) expect(s.regionStamped ?? false, s.collection).to.equal(stamped.get(s.collection));
      expect(specs.filter((s) => !bare.includes(s) && s.regionStamped)).to.deep.equal([]);
    });

    it('the workspace key row keeps the document without its keys, as PgWorkspaceKeyStore writes it', () => {
      const t = table('agentWorkspaceKeys');
      const row = asStored(t.rowOf(sourceDoc(fx.workspaceKeys()[0]!, 'agentWorkspaceKeys')));
      expect(row.session_id).to.equal(fx.SESSION.toHexString());
      expect(Object.keys(row.doc as Doc).sort()).to.deep.equal(['createdAt', 'destroyedAt', 'keyId', 'wrapped']);
    });

    it('refuses a document that lacks a key value or an organisation, or whose ObjectId id a text key column would turn into a string', () => {
      const t = table('agentHarnessDataKeys');
      expect(() => t.rowOf(sourceDoc({ _id: 'k', orgId: fx.ORG, version: 1, wrapped: 'w', createdAt: 1 }, 'agentHarnessDataKeys'))).to.throw(/kekId is missing/);
      expect(() => t.rowOf(sourceDoc({ _id: 'k', version: 1, kekId: 'x', wrapped: 'w', createdAt: 1 }, 'agentHarnessDataKeys'))).to.throw(/orgId is missing/);
      expect(() => t.rowOf(sourceDoc({ ...fx.dataKeys()[0]!, _id: new ObjectId() }, 'agentHarnessDataKeys'))).to.throw(/keeps the id as text/);
    });

    it('two manifests of one workspace are two rows; their keys say which', () => {
      const t = table('agentWorkspaceManifests');
      const [a, b] = fx.workspaceManifests().map((d) => t.keyOf(sourceDoc(d, 'agentWorkspaceManifests')));
      expect(a!.rowKey).to.not.equal(b!.rowKey);
      expect(JSON.parse(b!.rowKey)).to.deep.equal([`session:${fx.SESSION.toHexString()}`, 2]);
    });
  });

  describe('coding-engine choices and the accounts an org deletion disabled', () => {
    const c = CODING_ENGINE_CHOICES;
    const read = (collection: string, raw: Doc): SourceDoc => sourceDoc(raw, collection, c.reads?.[collection] ?? {});

    it("an org's, a person's and a chat's fields become their subject's row, with the fields as the document held them", () => {
      expect(c.expected('org', read('org', fx.orgs()[0]!))).to.deep.equal([[`${fx.ORG}|org`, { defaultCodingEngine: 'claude-code', codingEngineAutoRoute: false }]]);
      expect(c.expected('org', read('org', fx.orgs()[1]!))).to.deep.equal([]);
      expect(c.expected('users', read('users', fx.users()[0]!))).to.deep.equal([
        [`${fx.ORG}|user:${fx.USER.toHexString()}`, { codingEngine: 'codex' }],
      ]);
      expect(c.expected('chatSessions', read('chatSessions', fx.chatSessions()[0]!))).to.deep.equal([
        [
          `${fx.ORG}|session:${fx.SESSION.toHexString()}`,
          { codingEngine: 'opencode', codingEnginePin: 'opencode@1.2', repository: { url: 'https://git.example/r.git', toolsetInstanceId: 'ti-1', baseRef: 'main' } },
        ],
      ]);
    });

    it('a person with a choice and no organisation is refused, not dropped', () => {
      expect(() => c.expected('users', read('users', { _id: fx.USER, codingEngine: 'codex' }))).to.throw(/no orgId/);
    });

    it('carries exactly the fields the mappings hold, read with only those fields and the organisation', () => {
      expect(c.fields).to.deep.equal({
        org: ['defaultCodingEngine', 'codingEngineAutoRoute'],
        users: ['codingEngine', 'harnessMemoryOff', 'harnessMemoryAgents'],
        chatSessions: ['codingEngine', 'codingEnginePin', 'repository'],
      });
      expect(read('users', { ...fx.users()[0]!, secret: new ObjectId() }).refused).to.equal(undefined);
    });
  });

  describe('the steps, on a fake carrier', () => {
    type Call = { op: string; collection: string; ids: string[] };
    const fake = (actual: Map<string, unknown>, calls: Call[] = []): Carrier => ({
      name: 'fake',
      reason: 'a carrier that records what it is asked to do',
      collections: ['agentWorkspaceHeads'],
      fields: { users: ['codingEngine'] },
      tables: ['harness.workspace_heads'],
      async write(_k, collection, docs) {
        calls.push({ op: 'write', collection, ids: docs.map((d) => d.id) });
      },
      async remove(_k, collection, ids) {
        calls.push({ op: 'remove', collection, ids });
      },
      expected: (_c, d) => (d.doc.skip ? [] : [[d.id, d.doc]]),
      actual: async () => actual,
      async restore(_k, collection) {
        calls.push({ op: 'restore', collection, ids: [] });
        return { written: 1, removed: 0 };
      },
      async clear() {
        calls.push({ op: 'clear', collection: '', ids: [] });
      },
    });

    it('a withDocument carrier: its fields are written with the documents, skipped ones left out; its own step and the follower leave them, a delete still reaches it', async () => {
      const calls: Call[] = [];
      const c: Carrier = { ...fake(new Map(), calls), withDocument: true };
      const U1 = 'a'.repeat(24);
      const U2 = 'b'.repeat(24);
      await writeWithDocuments({} as never, new FakeCarryMongo(), 'users', [{ _id: new ObjectId(U1), codingEngine: 'x' }, { _id: new ObjectId(U2) }], new Set([U2]), [c]);
      // the skipped one's fields go (its rows are gone), the other's are written
      expect(calls).to.deep.equal([
        { op: 'remove', collection: 'users', ids: [U2] },
        { op: 'write', collection: 'users', ids: [U1] },
      ]);
      // nothing of the batch is written when one document cannot be read: the unit fails, the documents' rows with it
      let err: Error | undefined;
      await writeWithDocuments({} as never, new FakeCarryMongo(), 'users', [{ _id: U1, bad: { ref: new ObjectId() } }], new Set(), [{ ...c, reads: { users: { pick: ['bad'] } } }]).catch((e: Error) => (err = e));
      expect(err?.message).to.contain('nothing of this batch was written');
      // a collection the carrier takes whole is not a field: writeWithDocuments never writes it
      calls.length = 0;
      await writeWithDocuments({} as never, new FakeCarryMongo(), 'agentWorkspaceHeads', [{ _id: 'h' }], new Set(), [c]);
      expect(calls).to.deep.equal([]);
      const mongo = new FakeCarryMongo({ agentWorkspaceHeads: [{ _id: 'h', revision: 1 }], users: [{ _id: new ObjectId(U1), codingEngine: 'x' }, { _id: new ObjectId(U2), codingEngine: 'z' }] });
      await copyCarried(noPg, mongo, [c]);
      expect(calls.map((x) => x.collection), 'the carrier step copies only what is not written with the documents').to.deep.equal(['agentWorkspaceHeads']);
      calls.length = 0;
      await applyCarried(noPg, new FakeCarryMongo(), 'users', [{ _id: new ObjectId(U1), codingEngine: 'y' }], [U2], [c]);
      expect(calls).to.deep.equal([{ op: 'remove', collection: 'users', ids: [U2] }]);
      calls.length = 0;
      // the copy refused U2 whole (and a member of U1, which is not U1): the resync writes U1's fields only
      const refusedPg: CarryPg = (fn) =>
        fn({ query: async (sql: string) => ({ rows: sql.includes('carry_refusals') ? [{ s: U2 }, { s: `${U1}.members[0]` }] : [] }) } as never);
      await resyncCarried(refusedPg, mongo, [c]);
      expect(calls, 'a resync clears the carrier and writes all of it again, but no refused document').to.deep.equal([
        { op: 'clear', collection: '', ids: [] },
        { op: 'write', collection: 'agentWorkspaceHeads', ids: ['h'] },
        { op: 'write', collection: 'users', ids: [U1] },
      ]);
    });

    it('a withDocument carrier: the fields of a document the importer skips are removed; a skip of part of a document removes nothing', async () => {
      const calls: Call[] = [];
      const c: Carrier = { ...fake(new Map(), calls), withDocument: true };
      const [U1, U2] = ['a'.repeat(24), 'b'.repeat(24)];
      await writeWithDocuments({} as never, new FakeCarryMongo(), 'users', [{ _id: new ObjectId(U1), codingEngine: 'x' }, { _id: new ObjectId(U2) }], new Set([U2, `${U1}.members[0]`]), [c]);
      expect(calls).to.deep.equal([
        { op: 'remove', collection: 'users', ids: [U2] },
        { op: 'write', collection: 'users', ids: [U1] },
      ]);
    });

    it('a withDocument carrier: a document the copy refused whole is left out before its fields are read, by the resync and the verify', async () => {
      const calls: Call[] = [];
      const [U1, U2] = ['a'.repeat(24), 'b'.repeat(24)];
      const c: Carrier = { ...fake(new Map([[U1, { codingEngine: 'x' }]]), calls), collections: [], withDocument: true, reads: { users: { pick: ['codingEngine', 'bad'] } } };
      // U2 was refused whole by the copy, and its carried fields cannot be read either: writeWithDocuments leaves it out without reading them
      const mongo = new FakeCarryMongo({ users: [{ _id: new ObjectId(U1), codingEngine: 'x' }, { _id: new ObjectId(U2), bad: { ref: new ObjectId() } }] });
      const refusedPg: CarryPg = (fn) => fn({ query: async (sql: string) => ({ rows: sql.includes('carry_refusals') ? [{ s: U2 }] : [] }) } as never);
      await resyncCarried(refusedPg, mongo, [c]);
      expect(calls).to.deep.equal([
        { op: 'clear', collection: '', ids: [] },
        { op: 'write', collection: 'users', ids: [U1] },
      ]);
      const [users] = await verifyCarried(refusedPg, mongo, [{ ...c, expected: (_c, d) => [[d.id, { codingEngine: d.doc.codingEngine }]] }]);
      expect(users).to.deep.include({ collection: 'users', ok: true, refused: [] });
      // one the copy did not refuse still stops the resync and fails the verify
      const unread = new FakeCarryMongo({ users: [{ _id: new ObjectId(U1), bad: { ref: new ObjectId() } }] });
      let err: Error | undefined;
      await resyncCarried(refusedPg, unread, [c]).catch((e: Error) => (err = e));
      expect(err?.message).to.contain('nothing more was copied');
      const [failed] = await verifyCarried(refusedPg, unread, [c]);
      expect(failed!.ok).to.equal(false);
    });

    it('releaseCarried lets every carrier go that can, and says which could not, without stopping at the first', async () => {
      const calls: string[] = [];
      const ok: Carrier = { ...fake(new Map()), name: 'ok', released: async () => void calls.push('ok') };
      const bad: Carrier = { ...fake(new Map()), name: 'bad', released: async () => Promise.reject(new Error('no unlinker')) };
      const after: Carrier = { ...fake(new Map()), name: 'after', released: async () => void calls.push('after') };
      const failed = await releaseCarried(noPg, [ok, bad, fake(new Map()), after]);
      expect(calls).to.deep.equal(['ok', 'after']);
      expect(failed).to.deep.equal([{ name: 'bad', why: 'no unlinker' }]);
      expect(await releaseCarried(noPg, [ok])).to.deep.equal([]);
      // the test hook: every carrier with the step fails before it runs
      calls.length = 0;
      expect((await releaseCarried(noPg, [ok, fake(new Map())], true)).map((f) => f.name)).to.deep.equal(['ok']);
      expect(calls).to.deep.equal([]);
    });

    it('verify reports missing, extra, differing (by field name only) and duplicate entries, and never a carried value', async () => {
      const mongo = new FakeCarryMongo({
        agentWorkspaceHeads: [
          { _id: 'a', wrapped: 'SECRET-WRAPPED-KEY', revision: 1 },
          { _id: 'b', revision: 2 },
          { _id: 'c', skip: true },
        ],
        users: [],
      });
      const have = new Map<string, unknown>([
        ['a', { wrapped: 'OTHER-SECRET', revision: 1 }],
        ['z', { revision: 9 }],
      ]);
      const [heads, users] = await verifyCarried(noPg, mongo, [fake(have)]);
      expect(heads).to.deep.include({ carrier: 'fake', collection: 'agentWorkspaceHeads', expected: 2, actual: 2, missing: ['b'], extra: ['z'], ok: false });
      expect(heads!.differing).to.deep.equal([{ key: 'a', fields: ['wrapped'] }]);
      expect(JSON.stringify(heads)).not.to.contain('SECRET');
      expect(users).to.deep.include({ collection: 'users', ok: false, extra: ['a', 'z'] });
    });

    it('verify lists a document its carrier cannot read, and fails', async () => {
      const mongo = new FakeCarryMongo({ agentWorkspaceHeads: [{ _id: 'a', ref: new ObjectId() }], users: [] });
      const [heads] = await verifyCarried(noPg, mongo, [fake(new Map())]);
      expect(heads!.ok).to.equal(false);
      expect(heads!.refused[0]).to.contain('ref');
    });

    it('the copy writes every collection a carrier reads, in batches, and stops at a document it cannot read', async () => {
      const calls: Call[] = [];
      const docs = Array.from({ length: 1201 }, (_, i) => ({ _id: `h${String(i)}`, revision: i }));
      const n = await copyCarried(noPg, new FakeCarryMongo({ agentWorkspaceHeads: docs, users: [{ _id: fx.USER, codingEngine: 'x' }] }), [fake(new Map(), calls)]);
      expect(n).to.deep.equal({ 'fake:agentWorkspaceHeads': 1201, 'fake:users': 1 });
      expect(calls.filter((c) => c.collection === 'agentWorkspaceHeads').map((c) => c.ids.length)).to.deep.equal([500, 500, 201]);
      let err: Error | undefined;
      await copyCarried(noPg, new FakeCarryMongo({ agentWorkspaceHeads: [{ _id: 'a', ref: new ObjectId() }] }), [fake(new Map())]).catch((e: Error) => {
        err = e;
      });
      expect(err?.message).to.contain('nothing more was copied');
    });

    it("the follower's events: deletes before writes, only to the carriers that read the collection, nothing for an empty batch", async () => {
      const calls: Call[] = [];
      const pgCalls: boolean[] = [];
      const pg: CarryPg = (fn, write) => {
        pgCalls.push(write);
        return fn({} as never);
      };
      await applyCarried(pg, new FakeCarryMongo(), 'agentWorkspaceHeads', [{ _id: 'a', revision: 2 }], ['b'], [fake(new Map(), calls)]);
      expect(calls).to.deep.equal([
        { op: 'remove', collection: 'agentWorkspaceHeads', ids: ['b'] },
        { op: 'write', collection: 'agentWorkspaceHeads', ids: ['a'] },
      ]);
      expect(pgCalls).to.deep.equal([true]);
      await applyCarried(pg, new FakeCarryMongo(), 'agentRuns', [{ _id: 'r' }], [], [fake(new Map(), calls)]);
      await applyCarried(pg, new FakeCarryMongo(), 'agentWorkspaceHeads', [], [], [fake(new Map(), calls)]);
      expect(calls).to.have.length(2);
      let err: Error | undefined;
      await applyCarried(pg, new FakeCarryMongo(), 'agentWorkspaceHeads', [{ _id: 'a', ref: new ObjectId() }], [], [fake(new Map(), calls)]).catch((e: Error) => {
        err = e;
      });
      expect(err?.message).to.contain('the follower stopped');
    });

    it('a carrier gets the MongoDB side with every write and remove, from the copy and the follower', async () => {
      const seen: CarryMongo[] = [];
      const c: Carrier = {
        ...fake(new Map()),
        async write(_k, _c, _d, m) {
          seen.push(m);
        },
        async remove(_k, _c, _i, m) {
          seen.push(m);
        },
      };
      const mongo = new FakeCarryMongo({ agentWorkspaceHeads: [{ _id: 'a', revision: 1 }] });
      await copyCarried(noPg, mongo, [c]);
      await applyCarried(noPg, mongo, 'agentWorkspaceHeads', [{ _id: 'a', revision: 2 }], ['b'], [c]);
      await writeWithDocuments({} as never, mongo, 'users', [{ _id: new ObjectId(fx.USER), codingEngine: 'x' }], new Set(), [{ ...c, withDocument: true, collections: [] }]);
      expect(seen).to.have.length(4);
      expect(seen.every((m) => m === mongo)).to.equal(true);
    });

    it('a carrier hears of the accounts a batch changed in its own write unit; no ids, no call; a carrier without the hook is left alone', async () => {
      const heard: Array<{ ids: string[]; mongo: CarryMongo }> = [];
      const pgCalls: boolean[] = [];
      const pg: CarryPg = (fn, write) => {
        pgCalls.push(write);
        return fn({} as never);
      };
      const listening: Carrier = {
        ...fake(new Map()),
        async accountsChanged(_k, mongo, ids) {
          heard.push({ ids, mongo });
        },
      };
      const mongo = new FakeCarryMongo();
      await accountsChangedCarried(pg, mongo, [], [listening, fake(new Map())]);
      expect(heard).to.deep.equal([]);
      await accountsChangedCarried(pg, mongo, ['u1', 'u2'], [listening, fake(new Map()), listening]);
      expect(heard.map((h) => h.ids)).to.deep.equal([['u1', 'u2'], ['u1', 'u2']]);
      expect(heard.every((h) => h.mongo === mongo)).to.equal(true);
      expect(pgCalls).to.deep.equal([true, true]);
    });

    it('the rollback restores every collection a carrier reads', async () => {
      const calls: Call[] = [];
      const out = await restoreCarried(noPg, new FakeCarryMongo(), [fake(new Map(), calls)]);
      expect(Object.keys(out)).to.deep.equal(['fake:agentWorkspaceHeads', 'fake:users']);
      expect(calls.map((c) => c.collection)).to.deep.equal(['agentWorkspaceHeads', 'users']);
    });
  });

  describe('the filtered read (CarryMongo.find)', () => {
    const docs = (): Doc[] => [
      { _id: 'a', email: 'a@x.test', kind: 'p', n: 1 },
      { _id: 'b', email: 'b@x.test', kind: 'p', n: 2 },
      { _id: 'c', email: 'a@x.test', kind: 'q', n: 3 },
    ];
    const ids = async (it: AsyncIterable<SourceDoc>): Promise<string[]> => {
      const out: string[] = [];
      for await (const d of it) out.push(d.id);
      return out.sort();
    };

    it('matches every field given, each to one of its values; a field with no values matches nothing', async () => {
      const m = new FakeCarryMongo({ people: docs() });
      expect(await ids(m.find('people', { email: { $in: ['a@x.test'] } }))).to.deep.equal(['a', 'c']);
      expect(await ids(m.find('people', { email: { $in: ['a@x.test', 'b@x.test'] }, kind: { $in: ['p'] } }))).to.deep.equal(['a', 'b']);
      expect(await ids(m.find('people', { n: { $in: [3] }, kind: { $in: ['p'] } }))).to.deep.equal([]);
      expect(await ids(m.find('people', { email: { $in: [] } }))).to.deep.equal([]);
      const [one] = await (async () => {
        const out: SourceDoc[] = [];
        for await (const d of m.find('people', { _id: { $in: ['b'] } }, { pick: ['kind'] })) out.push(d);
        return out;
      })();
      expect(one?.doc).to.deep.equal({ kind: 'p' });
    });

    it('matches an ObjectId _id, and an ObjectId field the read marks, by the hex the carriers read ids as', async () => {
      const u1 = new ObjectId();
      const u2 = new ObjectId();
      const org = new ObjectId();
      const m = new FakeCarryMongo({ users: [{ _id: u1, orgId: org }, { _id: u2, orgId: new ObjectId() }, { _id: u1.toHexString(), orgId: 'x' }] });
      expect(await ids(m.find('users', { _id: { $in: [u1.toHexString()] } }))).to.deep.equal([u1.toHexString(), u1.toHexString()]);
      expect(await ids(m.find('users', { _id: { $in: [u2.toHexString().toUpperCase()] } }))).to.deep.equal([u2.toHexString()]);
      expect(await ids(m.find('users', { orgId: { $in: [org.toHexString()] } }, { idPaths: ['orgId'] }))).to.deep.equal([u1.toHexString()]);
      expect(await ids(m.find('users', { orgId: { $in: [org.toHexString()] } })), 'a field not marked compares as text').to.deep.equal([]);
      const q = filterQuery({ _id: { $in: [u1.toHexString(), 'plain'] }, n: { $in: [1] } });
      expect(q?._id?.$in).to.have.length(3);
      expect(q?._id?.$in[0]).to.equal(u1.toHexString());
      expect(String(q?._id?.$in[1])).to.equal(u1.toHexString());
      expect(q?._id?.$in[1]).to.be.instanceOf(ObjectId);
      expect(q?._id?.$in[2]).to.equal('plain');
      expect(q?.n).to.deep.equal({ $in: [1] });
    });

    it('keeps a field named __proto__ a field of the query, so it still filters', async () => {
      const filter = JSON.parse('{"__proto__": {"$in": ["x"]}}') as CarryFilter;
      const q = filterQuery(filter);
      expect(Object.keys(q ?? {})).to.deep.equal(['__proto__']);
      expect(Object.getPrototypeOf(q)).to.equal(Object.prototype);
      const m = new FakeCarryMongo({ people: docs() });
      expect(await ids(m.find('people', filter))).to.deep.equal([]);
    });

    it('refuses anything but equality on top-level fields', () => {
      for (const bad of [
        { $where: { $in: ['1'] } },
        { 'a.b': { $in: ['x'] } },
        { '': { $in: ['x'] } },
        { email: { $ne: 'x' } },
        { email: { $in: ['x'], $nin: ['y'] } },
        { email: { $in: [{ $gt: '' }] } },
        { email: { $in: [null] } },
        { email: 'x' },
      ])
        expect(() => filterQuery(bad as unknown as CarryFilter), JSON.stringify(bad)).to.throw('a carrier filter takes');
      expect(filterQuery({ email: { $in: ['x'] }, n: { $in: [1, true] } })).to.deep.equal({ email: { $in: ['x'] }, n: { $in: [1, true] } });
      expect(filterQuery({ email: { $in: ['x'] }, n: { $in: [] } })).to.equal(null);
    });

    it('on MongoDB: one query of the fields, with the projection and order a scan uses; none for a field with no values', async () => {
      const calls: Array<{ query: unknown; opts: unknown; sort?: unknown }> = [];
      const db = {
        collection: () => ({
          find(query: unknown, opts: unknown) {
            const call: { query: unknown; opts: unknown; sort?: unknown } = { query, opts };
            calls.push(call);
            return {
              sort(s: unknown) {
                call.sort = s;
              },
              async *[Symbol.asyncIterator]() {
                yield { _id: 'a', kind: 'p' };
              },
            };
          },
        }),
      };
      const m = mongoCarry(db as never);
      expect(await ids(m.find('people', { email: { $in: ['a@x.test'] }, kind: { $in: ['p'] } }, { pick: ['kind'], order: 'id' }))).to.deep.equal(['a']);
      const hex = 'aaaaaaaaaaaaaaaaaaaaaaaa';
      await ids(m.find('people', { _id: { $in: [hex] } }));
      expect(calls.pop()?.query).to.deep.equal({ _id: { $in: [hex, new ObjectId(hex)] } });
      expect(await ids(m.find('people', { email: { $in: [] } }))).to.deep.equal([]);
      expect(await ids(m.scan('people', { pick: ['kind'], order: 'id' }))).to.deep.equal(['a']);
      expect(calls).to.deep.equal([
        { query: { email: { $in: ['a@x.test'] }, kind: { $in: ['p'] } }, opts: { projection: { kind: 1 } }, sort: { _id: 1 } },
        { query: {}, opts: { projection: { kind: 1 } }, sort: { _id: 1 } },
      ]);
    });
  });

  describe('Slack thread links (R45MIGR-FU-3)', () => {
    const m = MAPPINGS.find((x) => x.collection === 'slack_conversations')!;
    const conv = new ObjectId();
    const fakeDb = {
      collection: () => ({
        find: () => ({
          async *[Symbol.asyncIterator]() {
            yield { _id: conv, orgId: new ObjectId(fx.ORG) };
          },
        }),
      }),
    };
    const link = (extra: Record<string, unknown>): Record<string, unknown> => ({
      _id: new ObjectId(),
      threadId: 'T1',
      botId: 'B1',
      email: 'a@x.test',
      conversationId: conv.toHexString(),
      createdAt: new Date('2026-01-01T00:00:00Z'),
      updatedAt: new Date('2026-01-01T00:00:00Z'),
      __v: 0,
      ...extra,
    });

    it("the verifier reads a link without orgId as holding its conversation's organisation (listed, counted), and one with it as it is", async () => {
      const raws = [link({}), link({ orgId: fx.ORG.toUpperCase() })];
      await fillSlackThreadOrgs(fakeDb as never, raws);
      const rep = new SourceReport();
      const [a, b] = raws.map((r) => prepareSource(m, r, rep));
      expect(a).to.deep.include({ orgId: fx.ORG, _id: 'T1' });
      expect(a).to.not.have.property('__orgFromConversation');
      expect(b).to.deep.include({ orgId: fx.ORG });
      expect(rep.applied.get("absent orgId read as its conversation's organisation")).to.equal(1);
    });

    it('a row gives orgId back from org_id, so a rollback writes it', () => {
      const d = decodeDoc(m, { org_id: fx.ORG, thread_id: 'T1', bot_id: 'B1', email: 'a@x.test', conversation_id: conv.toHexString(), version: 0, created_at: '2026-01-01T00:00:00Z', updated_at: '2026-01-01T00:00:00Z' }, {});
      expect(d.orgId).to.equal(fx.ORG);
    });

    it('the table is keyed through the key map by thread, bot and email', () => {
      expect(m.keyed?.columns).to.deep.equal(['thread_id', 'bot_id', 'email']);
      expect(m.dropped ?? []).to.deep.equal([]);
    });
  });

  it("the built-in carriers, then the edition's, are all there are", () => {
    expect(CARRIERS.map((c) => c.name)).to.deep.equal([...BUILT_IN_CARRIERS, ...EDITION_CARRIERS].map((c) => c.name));
    expect(EDITION_CARRIERS).to.have.length(EDITION_DOCSTORE_COVERAGE.carriers.length);
    expect(BUILT_IN_CARRIERS.map((c) => c.name)).to.deep.equal([
      'coding-engine-choices',
      'data-keys-and-workspaces',
      'audit-chain',
      'durable-runs',
      'ledgers',
      'peoples-data',
      'erasure',
      'control-plane',
    ]);
  });
});
