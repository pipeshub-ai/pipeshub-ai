import 'reflect-metadata'
import { expect } from 'chai'
import { ObjectId } from 'mongodb'
import { importActivityDocs } from '../../../src/libs/repositories/activity/pg-import'
import { importAuthConfigDocs } from '../../../src/libs/repositories/org-auth-config/pg-import'
import { importOrgDocs, orgLogoRow, orgRow } from '../../../src/libs/repositories/org/pg-import'
import { PgProjectRepository } from '../../../src/libs/repositories/project/pg'
import { importPictureDocs } from '../../../src/libs/repositories/picture/pg-import'
import { importResetLinkDocs } from '../../../src/libs/repositories/reset-link/pg-import'
import { importSearchDocs } from '../../../src/libs/repositories/semantic-search/pg-import'
import { importCounterDocs } from '../../../src/libs/repositories/slug/pg-import'
import { importUserDocs, userRow } from '../../../src/libs/repositories/user/pg-import'
import { MAPPINGS } from '../../../src/scripts/docstore-migrate/mapping'
import { SourceReport, prepareSource, toNeutral } from '../../../src/scripts/docstore-migrate/source'
import { stripNulCounted } from '../../../src/scripts/docstore-migrate/canonical'
import { idFilter, idString } from '../../../src/scripts/docstore-migrate/mongo-read'
import { loadConfig } from '../../../src/scripts/docstore-migrate/config'
import { canon } from '../../../src/scripts/docstore-migrate/state'
import { decodeDoc, sha256 } from '../../../src/scripts/docstore-migrate/decode'
import { identityDocs } from './fixtures/identity'
import { conversationDocs } from './fixtures/conversation'

const O = 'a'.repeat(24)
const U = 'b'.repeat(24)
const I = 'c'.repeat(24)
const T = '2026-01-02T03:04:05.000Z'
type R = Record<string, any>

/** A transaction that records the rows each INSERT would write; `answer` serves any other statement. */
const capture = (answer: (sql: string, p: unknown[]) => { rows?: unknown[]; rowCount?: number } = () => ({})) => {
  const writes: Record<string, R[]> = {}
  const tx = {
    async query(sql: string, params: unknown[] = []) {
      const t = /INSERT INTO (\S+)/.exec(sql)
      if (t && typeof params[0] === 'string' && params[0].startsWith('[')) {
        const rows = JSON.parse(params[0]) as R[]
        ;(writes[t[1]!] ??= []).push(...rows)
        return { rows: [], rowCount: rows.length }
      }
      const a = answer(sql, params)
      return { rows: a.rows ?? [], rowCount: a.rowCount ?? 0 }
    },
  } as never
  return { tx, writes }
}
const refused = async (p: Promise<unknown>): Promise<string> => {
  try {
    await p
  } catch (e) {
    return (e as Error).message
  }
  return ''
}

describe('identity importers: documents become rows', () => {
  it('organisation: the slug only when given, the logo needs an organisation, counters go to the slug importer', async () => {
    const d = { _id: O, domain: 'x.example', contactEmail: 'o@x', accountType: 'business', createdAt: T }
    expect(orgRow(d)).to.not.have.property('slug')
    expect(orgRow({ ...d, slug: 's' })).to.include({ slug: 's', org_id: O, is_deleted: false, updated_at: T })
    expect(() => orgRow({ ...d, _id: 'bad' })).to.throw('not an ObjectId')
    expect(orgLogoRow({ _id: I, orgId: O, logo: 'x' })).to.include({ org_id: O, id: I, logo: 'x', logo_url: null })
    expect(orgLogoRow({ _id: I })).to.equal(null)
    const { tx, writes } = capture()
    const st = await importOrgDocs(tx, 'org-logos', [{ _id: I, orgId: O }, { _id: U }])
    expect(writes['identity.org_logos']).to.have.length(1)
    expect(st.skipped).to.have.length(1)
    await importOrgDocs(tx, 'org', [d])
    expect(writes['identity.orgs']).to.have.length(1)
    const counters = await importOrgDocs(capture().tx, 'counters', [{ _id: I, name: 'Org', seq: 7 }])
    expect(counters.followUps).to.deep.equal([{ kind: 'seed_org_slug_seq', seq: 7 }])
    expect(await refused(importOrgDocs(tx, 'other', []))).to.contain("does not import 'other'")
  })

  it('org: each chosen slug is claimed in the unit that writes the rows; counter slugs and none are not', async () => {
    const claims: unknown[][] = []
    const { tx, writes } = capture((sql, p) => {
      if (sql.includes('identity.copied_org_slug_claim')) claims.push(p)
      return { rows: [{ copied_org_slug_claim: true }] }
    })
    const base = { domain: 'x.test', contactEmail: 'a@x.test', accountType: 'business', createdAt: T }
    await importOrgDocs(tx, 'org', [{ ...base, _id: O, slug: 'org-abcdefghijklmnop' }, { ...base, _id: U, slug: 'org-1001' }, { ...base, _id: I }])
    expect(claims).to.deep.equal([[O, 'org-abcdefghijklmnop']])
    claims.length = 0
    // an empty slug is imported unclaimed (the claim refuses '' with 22023, which would fail the whole unit)
    await importOrgDocs(tx, 'org', [{ ...base, _id: O, slug: '' }])
    expect(claims).to.deep.equal([])
    expect(writes['identity.orgs']!.map((r) => r.org_id)).to.include(O.toLowerCase())
  })

  it('counters: Org seeds the sequence, a known name seeds per-organisation counters, another is reported', async () => {
    const { tx } = capture((sql) => (sql.includes('slug_counters') ? { rowCount: 3 } : {}))
    const st = await importCounterDocs(tx, [{ _id: I, name: 'User', seq: 40 }, { _id: U, name: 'Mystery', seq: 1 }, { _id: O }])
    expect(st.inserted['identity.slug_counters']).to.equal(3)
    expect(st.skipped.map((s) => s.reason)).to.deep.equal(["counter 'Mystery' has no counterpart in PostgreSQL", "counter '" + O + "' has no counterpart in PostgreSQL"])
  })

  it('user: lower-cased address, defaults, and the documents that cannot be stored', async () => {
    const d = { _id: U, orgId: O, slug: 'user-1', email: 'Ada@X.Example', createdAt: T }
    // A user stored without `hasLoggedIn` is one every MongoDB list reads as signed in (`$ne: false`): the share picker lists
    // them. The copy keeps that, so the picker lists them on PostgreSQL too; an explicit false stays false.
    expect(userRow(d)).to.include({ email: 'ada@x.example', kind: 'human', role: 'member', has_logged_in: true, version: 0, updated_at: T })
    expect(userRow({ ...d, hasLoggedIn: false })).to.include({ has_logged_in: false })
    const mapped = MAPPINGS.find((m) => m.collection === 'users')!.fields.find((f) => f.col === 'has_logged_in')!
    expect(mapped.readAbsentAs, 'verify reads an absent field as the copy wrote it').to.equal(true)
    // a hold counts for the address it was decided for; an older release makes accounts and moves them without one
    const held = (more: R): unknown => userRow({ ...d, ...more }).push_hold
    expect(held({})).to.equal('unchecked')
    expect(held({ pushAddress: 'ada@x.example' })).to.equal(null)
    expect(held({ pushAddress: 'before@x.example' })).to.equal('unchecked')
    expect(held({ pushAddress: 'before@x.example', pushHold: 'full' })).to.equal('full')
    expect(held({ pushAddress: 'before@x.example', pushHold: 'directory:scim:1' })).to.equal('directory-moved:scim:1')
    expect(held({ kind: 'service' })).to.equal(null)
    expect(() => userRow({ ...d, orgId: undefined })).to.throw('no usable orgId')
    expect(() => userRow({ ...d, slug: 1 })).to.throw('no slug')
    const { tx, writes } = capture()
    await importUserDocs(tx, 'users', [d])
    expect(writes['identity.users']).to.have.length(1)
    expect(await refused(importUserDocs(tx, 'org', []))).to.contain("does not import 'org'")
  })

  it('activity, picture, reset link and sign-in configuration: rows, or a reason', async () => {
    const { tx, writes } = capture()
    const a = await importActivityDocs(tx, 'userActivities', [{ _id: I, orgId: O, userId: U, email: 'A@B', activityType: 'login', ipAddress: '1.1.1.1', createdAt: T }, { _id: U, activityType: 'login' }])
    expect(writes['identity.user_activities']![0]).to.include({ email: 'a@b', user_id: U })
    expect(a.skipped.map((s) => s.reason)).to.deep.equal(['activity without an organisation'])
    const p = await importPictureDocs(tx, 'user-dps', [{ _id: I, orgId: O, userId: U, pic: 'x' }, { _id: U, orgId: O }])
    expect(writes['identity.user_pictures']![0]).to.include({ pic: 'x', pic_url: null })
    expect(p.skipped).to.have.length(1)
    const r = await importResetLinkDocs(tx, 'usedPasswordResetLinks', [{ _id: I, orgId: O, linkHash: 'h', userId: U, expiresAt: T, createdAt: T }, { _id: U, linkHash: 'h' }])
    expect(writes['identity.used_reset_links']![0]).to.include({ link_hash: 'h', created_at: T })
    expect(r.skipped).to.have.length(1)
    await importAuthConfigDocs(tx, 'orgAuthConfig', [{ _id: I, orgId: O, removedSignInMethods: ['x', 2] }])
    expect(writes['identity.org_auth_config']![0]!.removed_sign_in_methods).to.deep.equal(['x', '2'])
    expect(await refused(importAuthConfigDocs(tx, 'orgAuthConfig', [{ _id: I }]))).to.contain('no usable orgId')
    for (const f of [importActivityDocs, importPictureDocs, importResetLinkDocs, importAuthConfigDocs])
      expect(await refused(f(tx, 'nope', []))).to.contain("does not import 'nope'")
  })

  it('saved searches: members, nulls and a document that cannot be stored', async () => {
    const { tx, writes } = capture()
    const d = { _id: I, orgId: O, userId: U, query: 'q', limit: 5, citationIds: [I, 'x'], archivedBy: null, sharedWith: [{ userId: O, accessLevel: 'write' }], createdAt: T }
    const st = await importSearchDocs(tx, 'searches', [d, { ...d, _id: U, limit: 'many' }])
    expect(writes['conversation.semantic_searches']![0]).to.include({ result_limit: 5, is_shared: false })
    expect(writes['conversation.semantic_searches']![0]!.citation_ids).to.deep.equal([I])
    expect(writes['conversation.semantic_searches']![0]!.nulls).to.deep.equal(['archived_by'])
    expect(writes['conversation.semantic_search_members']![0]).to.include({ search_id: I, user_id: O, access_level: 'write' })
    expect(st.skipped).to.have.length(1)
    expect(await refused(importSearchDocs(tx, 'x', []))).to.contain("does not import 'x'")
  })
})

describe('docstore-migrate source preparation', () => {
  it('every identity and chat mapping prepares its sample documents', () => {
    const docs = { ...identityDocs(), ...conversationDocs() }
    const rep = new SourceReport()
    for (const m of MAPPINGS) {
      const list = docs[m.collection] ?? []
      // credentials and counters are not copied document by document (newest-of-each-account rule, per-organisation counters)
      if (!list.length || ['userCredentials', 'counters'].includes(m.collection)) continue
      const prepared = list.map((x) => prepareSource(m, x, rep)).filter((x) => x !== null)
      expect(prepared.length, m.collection).to.be.greaterThan(0)
      for (const x of prepared) expect(String(x!._id).length, m.collection).to.be.greaterThan(0)
    }
    // the transforms the mappings list were applied and reported
    expect(rep.applied.size).to.be.greaterThan(0)
  })

  it('a Compare models branch is not copied, so it never lists as an ordinary chat; the chat it branched from is', () => {
    const m = MAPPINGS.find((x) => x.collection === 'chatSessions')!
    const rep = new SourceReport()
    const chat = { _id: new ObjectId(I), orgId: new ObjectId(O), userId: new ObjectId(U), sessionType: 'chat', title: 't' }
    expect(prepareSource(m, chat, rep)).to.not.equal(null)
    expect(prepareSource(m, { ...chat, _id: new ObjectId(U), compareOf: new ObjectId(I), compareFromMessageId: new ObjectId(O) }, rep)).to.equal(null)
    expect([...rep.skipped.keys()]).to.deep.equal([
      'a Compare models branch: Compare models is off on the PostgreSQL document store, so branches are not copied',
    ])
  })

  it("a project's access version is not copied, and the move says so: the store it goes to refuses a change that needs one", async () => {
    const m = MAPPINGS.find((x) => x.collection === 'projects')!
    const rep = new SourceReport()
    const doc = prepareSource(m, { _id: I, orgId: O, userId: U, name: 'Launch', aclVersion: 3 }, rep) as R
    expect(doc).to.include({ name: 'Launch' }).and.not.have.property('aclVersion')
    expect(rep.applied.get('dropped aclVersion')).to.equal(1)
    const store = new PgProjectRepository()
    expect(store.refusesAclVersions).to.equal(true)
    expect(await refused(store.bumpAclVersion())).to.contain('Access versions are not kept')
  })

  it('a report adds up and prints as JSON', () => {
    const a = new SourceReport()
    a.bump('x')
    a.nul.set('p', 1)
    a.skipped.set('why', 2)
    const b = new SourceReport()
    b.bump('x', 2)
    b.nul.set('p', 3)
    b.merge(a)
    expect(b.toJSON()).to.deep.equal({ nulStripped: { p: 4 }, transforms: { x: 3 }, skipped: { why: 2 } })
  })

  it('neutral form strips U+0000 and counts it by path', () => {
    const rep = new SourceReport()
    const doc = toNeutral({ _id: I, name: 'a\u0000b', list: [{ t: 'x\u0000\u0000' }] }, rep, 'users')
    expect(doc.name).to.equal('ab')
    expect(rep.nul.get('users.name')).to.equal(1)
    expect(rep.nul.get('users.list[].t')).to.equal(2)
    const counts = new Map<string, number>()
    expect(stripNulCounted({ k: 'v\u0000' }, counts)).to.deep.equal({ k: 'v' })
    expect(counts.get('k')).to.equal(1)
  })

  it('checkpoint ids: an ObjectId when 24 hex digits, otherwise the text; text is lower-case', () => {
    expect(idFilter(I).constructor.name).to.equal('ObjectId')
    expect(idFilter('abc')).to.equal('abc')
    expect(idString(I.toUpperCase())).to.equal(I)
  })

  it('a composed string id (redactedRecords) keeps its case: in a checkpoint and in the document a rollback writes back', () => {
    const id = `${I}/Rec-AbC`
    expect(idString(id)).to.equal(id)
    const m = MAPPINGS.find((x) => x.collection === 'redactedRecords')!
    expect(m.stringId).to.equal(true)
    expect(decodeDoc(m, { org_id: I, id, record_id: 'Rec-AbC', at: new Date(0) }, {})._id).to.equal(id)
    // an ObjectId's text is still lower-case
    expect(decodeDoc(m, { org_id: I, id: I.toUpperCase(), record_id: 'r', at: new Date(0) }, {})._id).to.equal(I)
  })

  it('the configuration names the variable that is missing; json is stored with keys in one order; hashes are SHA-256', () => {
    expect(() => loadConfig({})).to.throw('MONGO_URI is not set')
    expect(loadConfig({ MONGO_URI: 'mongodb://x' }).mongoUri).to.equal('mongodb://x')
    // the tool signs in with its own login when given one; the application's URI still bounds the fence wait
    expect(loadConfig({ MONGO_URI: 'mongodb://app', MIGRATE_MONGO_URI: 'mongodb://tool' })).to.include({ mongoUri: 'mongodb://tool', appMongoUri: 'mongodb://app' })
    expect(loadConfig({ MONGO_URI: 'mongodb://app', MIGRATE_MONGO_URI: '' }).mongoUri).to.equal('mongodb://app')
    expect(canon({ b: 1, a: { d: 1, c: 2 } })).to.equal(canon({ a: { c: 2, d: 1 }, b: 1 }))
    expect(sha256('abc')).to.equal('ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad')
  })
})
