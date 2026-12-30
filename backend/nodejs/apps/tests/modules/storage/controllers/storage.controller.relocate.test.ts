/// <reference types="mocha" />
import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import mongoose from 'mongoose'
import { StorageController } from '../../../../src/modules/storage/controllers/storage.controller'
import { DocumentModel } from '../../../../src/modules/storage/schema/document.schema'
import { StorageVendor } from '../../../../src/modules/storage/types/storage.service.types'
import { AuthenticatedServiceRequest } from '../../../../src/libs/middlewares/types'
import { StorageUploadError } from '../../../../src/libs/errors/storage.errors'
import { vendorFailure } from '../../../../src/modules/storage/providers/vendor-failure'
import { withTokenOrg } from '../../../helpers/request-org-context'

type Row = Record<string, any>
type Filter = Record<string, any>

// Enough of Mongo's filter language for the storage controller's queries.
const matchValue = (value: any, want: any): boolean => {
  if (want !== null && typeof want === 'object' && !(want instanceof mongoose.Types.ObjectId)) {
    if ('$in' in want) return want.$in.map(String).includes(String(value))
    if ('$ne' in want) return String(value) !== String(want.$ne)
    if ('$elemMatch' in want) {
      return (value ?? []).some((el: Row) => matches(el, want.$elemMatch))
    }
    if ('$gte' in want || '$lt' in want || '$gt' in want) {
      const v = String(value ?? '')
      if ('$gte' in want && !(v >= String(want.$gte))) return false
      if ('$lt' in want && !(v < String(want.$lt))) return false
      if ('$gt' in want && !(v > String(want.$gt))) return false
      return value !== undefined
    }
  }
  return String(value) === String(want)
}

const valueAt = (row: Row, key: string): unknown =>
  key.split('.').reduce<any>((v, k) => (v == null ? undefined : v[k]), row)

const matches = (row: Row, filter: Filter): boolean =>
  Object.entries(filter).every(([key, want]) => {
    if (key === '$or') return (want as Filter[]).some((branch) => matches(row, branch))
    if (key === '$nor') return !(want as Filter[]).some((branch) => matches(row, branch))
    if (want !== null && typeof want === 'object' && '$exists' in want) {
      return (valueAt(row, key) !== undefined) === want.$exists
    }
    return matchValue(row[key], want)
  })

const query = (result: () => Row[]) => {
  let rows = result()
  const chain: any = {
    sort: () => {
      rows = [...rows].sort((a, b) => String(a._id).localeCompare(String(b._id)))
      return chain
    },
    limit: (n: number) => {
      rows = rows.slice(0, n)
      return chain
    },
    select: () => chain,
    lean: () => chain,
    cursor: () => ({
      async *[Symbol.asyncIterator]() {
        yield* rows
      },
    }),
    then: (resolve: any, reject: any) => Promise.resolve(rows).then(resolve, reject),
  }
  return chain
}

function makeRes(): any {
  const res: any = {
    statusCode: 0,
    body: null,
    status(code: number) {
      res.statusCode = code
      return res
    },
    json(data: any) {
      res.body = data
      return res
    },
  }
  return res
}

describe('StorageController shared-content handover', () => {
  let controller: StorageController
  let adapter: Record<string, sinon.SinonStub>
  let rows: Row[]
  let storageType: StorageVendor
  let logger: Record<'info' | 'error' | 'warn' | 'debug', sinon.SinonStub>
  const orgId = new mongoose.Types.ObjectId()
  const otherOrg = new mongoose.Types.ObjectId()
  const base = (org = orgId) => `${org}/PipesHub`

  const request = (fields: Partial<AuthenticatedServiceRequest>, org = orgId): AuthenticatedServiceRequest =>
    ({ tokenPayload: { orgId: String(org) }, params: {}, query: {}, body: {}, headers: {}, ...fields }) as any

  const doc = (fields: Row): Row => {
    const row = {
      _id: new mongoose.Types.ObjectId(),
      orgId,
      extension: '.json',
      isVersionedFile: false,
      storageVendor: StorageVendor.S3,
      s3: { url: 'https://bucket/x' },
      ...fields,
    }
    rows.push(row)
    return row
  }
  const tagged = (connectorId: string) => [
    { key: 'compression', value: { algorithm: 'zstd' } },
    { key: 'connectorId', value: connectorId },
    { key: 'recordGroupId', value: `rg-${connectorId}` },
  ]
  const tagOf = (row: Row) => row.customMetadata?.find((m: Row) => m.key === 'connectorId')?.value
  const find = (id: unknown) => rows.find((r) => String(r._id) === String(id))!

  const relocate = async (moves: Row[], fromConnectorId = 'conn-a', org = orgId) => {
    const res = makeRes()
    const next = sinon.stub()
    await controller.relocateVirtualRecords(request({ body: { fromConnectorId, moves } }, org), res, next)
    expect(next.called, String(next.firstCall?.args[0])).to.be.false
    return res.body
  }

  beforeEach(() => {
    rows = []
    logger = { info: sinon.stub(), error: sinon.stub(), warn: sinon.stub(), debug: sinon.stub() }
    controller = withTokenOrg(new StorageController({ endpoint: 'http://localhost:3000' } as any, logger as any, {} as any, 's'))
    adapter = {
      renameObject: sinon.stub().resolves(),
      copyTree: sinon.stub().resolves(),
      deleteTree: sinon.stub().resolves(),
      deleteObject: sinon.stub().resolves(),
      getObjectUrl: sinon.stub().callsFake((key: string) => `https://bucket/${key}`),
    }
    sinon.stub(controller, 'initializeStorageAdapter').resolves(adapter as any)
    storageType = StorageVendor.S3
    sinon.stub(controller as any, 'getConfiguredStorageType').callsFake(async () => storageType)
    sinon.stub(DocumentModel, 'find').callsFake(((filter: Filter) =>
      query(() => rows.filter((r) => matches(r, filter)))) as never)
    sinon.stub(DocumentModel, 'updateOne').callsFake(((filter: Filter, update: Row) => {
      const row = rows.find((r) => matches(r, filter))
      if (row) {
        for (const [path, value] of Object.entries(update.$set)) {
          const keys = path.split('.')
          let target = row
          for (const key of keys.slice(0, -1)) target = target[key] ??= {}
          target[keys[keys.length - 1]!] = value
        }
      }
      return Promise.resolve({})
    }) as never)
    sinon.stub(DocumentModel, 'deleteOne').callsFake(((filter: Filter) => {
      rows = rows.filter((r) => !matches(r, filter))
      return Promise.resolve({})
    }) as never)
    sinon.stub(DocumentModel, 'deleteMany').callsFake(((filter: Filter) => {
      const before = rows.length
      rows = rows.filter((r) => !matches(r, filter))
      return Promise.resolve({ deletedCount: before - rows.length })
    }) as never)
  })

  // A connector's rows are walked and removed through the driver.
  beforeEach(() => {
    const key = (row: Row, by: string[]) => by.map((k) => String(row[k] ?? '')).join('\u0000')
    sinon.stub(DocumentModel.collection, 'find').callsFake(((filter: Filter, options: Row) => {
      const by = Object.keys(options.sort)
      const found = rows
        .filter((r) => matches(r, filter))
        .sort((a, b) => (key(a, by) < key(b, by) ? -1 : 1))
      return { toArray: async () => found.slice(0, options.limit) }
    }) as never)
    sinon.stub(DocumentModel.collection, 'deleteMany').callsFake(((filter: Filter) => {
      const before = rows.length
      rows = rows.filter((r) => !matches(r, filter))
      return Promise.resolve({ deletedCount: before - rows.length })
    }) as never)
  })

  afterEach(() => sinon.restore())

  describe('relocateVirtualRecords', () => {
    it("moves a deleted connector's copy to the holder's path, re-tagged, keeping its id", async () => {
      const from = `${base()}/records/conn-a/Team/Report`
      const record = doc({ documentName: 'record_v1', documentPath: from, customMetadata: tagged('conn-a') })
      const meta = doc({ documentName: 'metadata_v1', documentPath: from, customMetadata: tagged('conn-a') })
      const mine = doc({ documentName: 'record_v2', documentPath: from, customMetadata: tagged('conn-a') })

      const body = await relocate([
        { virtualRecordId: 'v1', newPath: 'records/conn-b/Drive/Report', connectorId: 'conn-b', recordGroupId: 'rg-b' },
      ])

      expect(body).to.deep.equal({ moved: ['v1'], failed: [], missing: [] })
      const to = `${base()}/records/conn-b/Drive/Report`
      for (const moved of [record, meta]) {
        const row = find(moved._id)
        expect(row.documentPath).to.equal(to)
        expect(tagOf(row)).to.equal('conn-b')
        expect(row.customMetadata).to.deep.include({ key: 'recordGroupId', value: 'rg-b' })
        expect(row.customMetadata).to.deep.include({ key: 'compression', value: { algorithm: 'zstd' } })
        expect(row.s3.url).to.equal(`https://bucket/${to}/${moved._id}/${moved.documentName}.json`)
      }
      expect(adapter.renameObject!.firstCall.args).to.deep.equal([
        `${from}/${record._id}/record_v1.json`,
        `${to}/${record._id}/record_v1.json`,
      ])
      expect(adapter.deleteTree!.calledWith(`${from}/${record._id}`)).to.be.true
      expect(find(mine._id).documentPath).to.equal(from)
    })

    it("leaves the record's artifact sets alone: they are keyed by virtual record, not connector", async () => {
      const from = `${base()}/records/conn-a/x`
      const record = doc({ documentName: 'record_v1', documentPath: from, customMetadata: tagged('conn-a') })
      const set = doc({
        documentName: 'revision_abcdef12',
        documentPath: `${base()}/record-revisions/v1`,
        artifactSet: { virtualRecordId: 'v1', rev: 'abcdef12', root: `${base()}/record-revisions/v1/abcdef12` },
      })

      await relocate([{ virtualRecordId: 'v1', newPath: 'records/conn-b/y', connectorId: 'conn-b' }])

      expect(find(record._id).documentPath).to.equal(`${base()}/records/conn-b/y`)
      expect(find(set._id).documentPath).to.equal(`${base()}/record-revisions/v1`)
      expect(find(set._id).customMetadata).to.equal(undefined)
    })

    it('answers a repeated handover as moved without touching storage again', async () => {
      doc({ documentName: 'record_v1', documentPath: `${base()}/records/conn-a/x`, customMetadata: tagged('conn-a') })
      const move = { virtualRecordId: 'v1', newPath: 'records/conn-b/y', connectorId: 'conn-b' }
      await relocate([move])
      adapter.renameObject!.resetHistory()

      const again = await relocate([move])

      expect(again).to.deep.equal({ moved: ['v1'], failed: [], missing: [] })
      expect(adapter.renameObject!.called).to.be.false
    })

    it('logs a copy already at the new path whose record cannot be re-tagged as one WARN with its id', async () => {
      const row = doc({ documentName: 'record_v1', documentPath: `${base()}/records/v1`, customMetadata: tagged('conn-a') })
      ;(DocumentModel.updateOne as sinon.SinonStub).rejects(new Error('document store down'))

      const body = await relocate([{ virtualRecordId: 'v1', newPath: 'records/v1', connectorId: 'conn-b' }])

      expect(body.failed).to.deep.equal(['v1'])
      expect(logger.warn.args).to.deep.equal([
        ['relocate: could not update a document', { document_id: String(row._id), error: 'document store down' }],
      ])
    })

    it('re-tags a copy that is already at the new path', async () => {
      const row = doc({ documentName: 'record_v1', documentPath: `${base()}/records/v1`, customMetadata: tagged('conn-a') })

      const body = await relocate([{ virtualRecordId: 'v1', newPath: 'records/v1', connectorId: 'conn-b' }])

      expect(body.moved).to.deep.equal(['v1'])
      expect(tagOf(find(row._id))).to.equal('conn-b')
      expect(adapter.renameObject!.called).to.be.false
    })

    it("never moves another organisation's documents, nor another connector's", async () => {
      const foreign = doc({
        orgId: otherOrg,
        documentName: 'record_v1',
        documentPath: `${base(otherOrg)}/records/conn-a/x`,
        customMetadata: tagged('conn-a'),
      })
      const thirdConnector = doc({
        documentName: 'record_v1',
        documentPath: `${base()}/records/conn-c/x`,
        customMetadata: tagged('conn-c'),
      })

      const body = await relocate([{ virtualRecordId: 'v1', newPath: 'records/conn-b/y', connectorId: 'conn-b' }])

      expect(body).to.deep.equal({ moved: [], failed: [], missing: ['v1'] })
      expect(find(foreign._id).documentPath).to.equal(`${base(otherOrg)}/records/conn-a/x`)
      expect(tagOf(find(thirdConnector._id))).to.equal('conn-c')
      expect(adapter.renameObject!.called).to.be.false
    })

    it("cannot move one organisation's copy with another organisation's token", async () => {
      const row = doc({ documentName: 'record_v1', documentPath: `${base()}/records/conn-a/x`, customMetadata: tagged('conn-a') })

      const body = await relocate(
        [{ virtualRecordId: 'v1', newPath: 'records/conn-b/y', connectorId: 'conn-b' }],
        'conn-a',
        otherOrg,
      )

      expect(body.missing).to.deep.equal(['v1'])
      expect(find(row._id).documentPath).to.equal(`${base()}/records/conn-a/x`)
    })

    it('reports a copy whose blob could not move as failed and leaves it where it was', async () => {
      const row = doc({ documentName: 'record_v1', documentPath: `${base()}/records/conn-a/x`, customMetadata: tagged('conn-a') })
      doc({ documentName: 'record_v2', documentPath: `${base()}/records/conn-a/z`, customMetadata: tagged('conn-a') })
      adapter.renameObject!.onFirstCall().rejects(new Error('AccessDenied'))

      const body = await relocate([
        { virtualRecordId: 'v1', newPath: 'records/conn-b/y', connectorId: 'conn-b' },
        { virtualRecordId: 'v2', newPath: 'records/conn-b/w', connectorId: 'conn-b' },
      ])

      expect(body).to.deep.equal({ moved: ['v2'], failed: ['v1'], missing: [] })
      expect(find(row._id).documentPath).to.equal(`${base()}/records/conn-a/x`)
      expect(tagOf(find(row._id))).to.equal('conn-a')
    })

    it('logs a blob that could not move as one WARN with the vendor status and code, never its text or the paths', async () => {
      const row = doc({ documentName: 'record_v1', documentPath: `${base()}/records/conn-a/x`, customMetadata: tagged('conn-a') })
      const sdk = Object.assign(new Error('n5d-vendor-text records/conn-a/x/record_v1.json'), {
        name: 'NoSuchKey',
        $metadata: { httpStatusCode: 404 },
      })
      adapter.renameObject!.rejects(new StorageUploadError('Failed to rename object in S3', vendorFailure(sdk)))

      await relocate([{ virtualRecordId: 'v1', newPath: 'records/conn-b/y', connectorId: 'conn-b' }])

      expect(logger.warn.args).to.deep.equal([
        ['moveTree: failed to relocate a blob; leaving it at its old path', { document_id: String(row._id), status: 404, code: 'NoSuchKey' }],
      ])
      expect(logger.error.called).to.equal(false)
    })

    it('logs a blob that moved while its record did not as one ERROR: the document needs a human', async () => {
      const row = doc({ documentName: 'record_v1', documentPath: `${base()}/records/conn-a/x`, customMetadata: tagged('conn-a') })
      const stored = new Error('document store down')
      ;(DocumentModel.updateOne as sinon.SinonStub).rejects(stored)

      const body = await relocate([{ virtualRecordId: 'v1', newPath: 'records/conn-b/y', connectorId: 'conn-b' }])

      expect(body.failed).to.deep.equal(['v1'])
      expect(logger.error.args).to.deep.equal([
        [
          'moveTree: blob relocated but the record update failed; the document needs manual repair',
          { document_id: String(row._id), error: stored },
        ],
      ])
      expect(JSON.stringify(logger.error.args[0]![0])).to.not.contain(String(row._id))
    })

    it('a handed-over copy survives the connector delete and is still purged by its virtual record id', async () => {
      const shared = doc({ documentName: 'record_v1', documentPath: `${base()}/records/conn-a/x`, customMetadata: tagged('conn-a') })
      const own = doc({ documentName: 'record_v2', documentPath: `${base()}/records/conn-a/z`, customMetadata: tagged('conn-a') })
      await relocate([{ virtualRecordId: 'v1', newPath: 'records/conn-b/y', connectorId: 'conn-b' }])

      await controller.deleteByConnector(request({ params: { connectorId: 'conn-a' } }), makeRes(), sinon.stub<unknown[]>())

      expect(rows.map((r) => String(r._id))).to.deep.equal([String(shared._id)])
      expect(rows.some((r) => String(r._id) === String(own._id))).to.be.false

      const res = makeRes()
      await controller.purgeVirtualRecordDocuments(request({ params: { virtualRecordId: 'v1' } }), res, sinon.stub<unknown[]>())
      expect(res.body).to.deep.equal({ purged: 1 })
      expect(rows).to.have.length(0)
    })
  })

  describe('moveTree, document by document', () => {
    const from = () => `${base()}/records/conn-a/Old`
    const to = () => `${base()}/records/conn-a/New`
    const tree = (count: number) =>
      Array.from({ length: count }, (_, i) =>
        doc({ documentName: `record_v${i}`, documentPath: `${from()}/file-${i}`, customMetadata: tagged('conn-a') }))

    const move = async (body: Row = {}) => {
      const res = makeRes()
      const next = sinon.stub()
      await controller.moveTree(
        request({ body: { oldPath: 'records/conn-a/Old', newPath: 'records/conn-a/New', ...body } }),
        res,
        next,
      )
      expect(next.called, String(next.firstCall?.args[0])).to.be.false
      return res.body
    }

    /** Makes each rename take a moment and reports the most that were in flight at once. */
    const watchRenames = (fails: (key: string) => boolean = () => false) => {
      const seen = { now: 0, peak: 0 }
      adapter.renameObject!.callsFake(async (key: string) => {
        seen.now += 1
        seen.peak = Math.max(seen.peak, seen.now)
        await new Promise((resolve) => setTimeout(resolve, 5))
        seen.now -= 1
        if (fails(key)) throw new Error('AccessDenied')
      })
      return seen
    }

    it('moves several documents at once on an object store, within a limit', async () => {
      const docs = tree(20)
      const seen = watchRenames()

      expect(await move()).to.deep.equal({ moved: 20 })

      expect(seen.peak).to.equal(8)
      docs.forEach((d, i) => {
        const row = find(d._id)
        expect(row.documentPath).to.equal(`${to()}/file-${i}`)
        expect(row.s3.url).to.equal(`https://bucket/${to()}/file-${i}/${d._id}/record_v${i}.json`)
      })
    })

    it('reports the documents that could not move and still moves the others', async () => {
      const docs = tree(12)
      const stuck = [docs[2]!, docs[9]!].map((d) => String(d._id))
      watchRenames((key) => stuck.some((id) => key.includes(id)))

      expect(await move()).to.deep.equal({ moved: 10, failed: stuck })

      docs.forEach((d, i) => {
        const root = stuck.includes(String(d._id)) ? from() : to()
        expect(find(d._id).documentPath).to.equal(`${root}/file-${i}`)
      })
    })

    it("deletes a document's old folder only after its own record points at the new path", async () => {
      tree(10)
      watchRenames()
      const early: string[] = []
      adapter.deleteTree!.callsFake(async (root: string) => {
        const row = find(root.slice(root.lastIndexOf('/') + 1))
        if (!row.documentPath.startsWith(`${to()}/`)) early.push(root)
      })

      await move()

      expect(adapter.deleteTree!.callCount).to.equal(10)
      expect(early).to.deep.equal([])
    })

    it("moves one at a time when a document lies in another's folder", async () => {
      const docs = tree(3)
      doc({ documentName: 'inner', documentPath: `${from()}/file-0/${docs[0]!._id}/child`, customMetadata: tagged('conn-a') })
      const seen = watchRenames()

      expect(await move()).to.deep.equal({ moved: 4 })

      expect(seen.peak).to.equal(1)
    })

    it('moves one document at a time on local storage', async () => {
      storageType = StorageVendor.Local
      tree(5)
      // Another record under the same folder, so the folder itself cannot be renamed.
      doc({ documentName: 'record_other', documentPath: `${from()}/other`, customMetadata: tagged('conn-a') })
      const seen = watchRenames()

      expect(await move({ virtualRecordIds: ['v0', 'v1', 'v2', 'v3', 'v4'] })).to.deep.equal({ moved: 5, collision: true })

      expect(seen.peak).to.equal(1)
    })
  })

  describe('listConnectorVirtualRecords', () => {
    const list = async (connectorId: string, q: Row = {}, org = orgId) => {
      const res = makeRes()
      const next = sinon.stub()
      await controller.listConnectorVirtualRecords(request({ params: { connectorId }, query: q }, org), res, next)
      expect(next.called).to.be.false
      return res.body
    }

    it('lists the virtual records the connector delete would remove', async () => {
      doc({ documentName: 'record_v1', documentPath: `${base()}/records/conn-a/x` })
      doc({ documentName: 'metadata_v1', documentPath: `${base()}/records/conn-a/x` })
      doc({ documentName: 'record_v2', documentPath: `${base()}/records/v2`, customMetadata: tagged('conn-a') })
      doc({ documentName: 'legacy', documentPath: `${base()}/records/v3`, customMetadata: tagged('conn-a') })
      doc({ documentName: 'page', documentPath: `${base()}/WebConnector/conn-a/site` })
      doc({ documentName: 'record_v4', documentPath: `${base()}/records/conn-ab/x` })
      doc({ documentName: 'record_v5', documentPath: `${base()}/records/conn-b/x`, customMetadata: tagged('conn-b') })
      doc({ orgId: otherOrg, documentName: 'record_v6', documentPath: `${base(otherOrg)}/records/conn-a/x` })

      const body = await list('conn-a')

      expect(body.virtualRecordIds.sort()).to.deep.equal(['v1', 'v2', 'v3'])
      expect(body.next).to.equal(null)
    })

    it('pages through them: every one once, and no next on the last', async () => {
      for (const v of ['v1', 'v2', 'v3']) {
        doc({ documentName: `record_${v}`, documentPath: `${base()}/records/conn-a/${v}` })
      }

      const first = await list('conn-a', { limit: 2 })
      const second = await list('conn-a', { limit: 2, after: first.next })

      expect(first.virtualRecordIds).to.have.length(2)
      expect(first.next).to.be.a('string')
      expect([...first.virtualRecordIds, ...second.virtualRecordIds].sort()).to.deep.equal(['v1', 'v2', 'v3'])
      expect(second.next).to.equal(null)
    })

    it("refuses an older release's cursor, a document id: the listing starts again instead of missing documents", async () => {
      const next = sinon.stub()
      const query = { after: String(new mongoose.Types.ObjectId()) }
      await controller.listConnectorVirtualRecords(request({ params: { connectorId: 'conn-a' }, query }), makeRes(), next)
      expect(next.firstCall.args[0].statusCode).to.equal(400)
    })
  })

  describe('listConnectorDocuments', () => {
    const list = async (connectorId: string, q: Row = {}, org = orgId) => {
      const res = makeRes()
      const next = sinon.stub()
      await controller.listConnectorDocuments(request({ params: { connectorId }, query: q }, org), res, next)
      expect(next.called, String(next.firstCall?.args[0])).to.be.false
      return res.body
    }
    const pushFolder = (kb: string, org = orgId) => `${base(org)}/PipesHub/KnowledgeBase/push/${kb}`
    const pushTags = (kb: string, key: string) => [
      { key: 'connectorId', value: kb },
      { key: 'pushRecordKey', value: key },
      { key: 'compression', value: { algorithm: 'zstd' } },
    ]

    it("lists the live documents in the connector's folder with their string tags and creation time", async () => {
      const mine = doc({ documentName: 'k1', documentPath: pushFolder('kb-1'), customMetadata: pushTags('kb-1', 'k1'), createdAt: 1000 })
      doc({ documentName: 'k2', documentPath: pushFolder('kb-1'), customMetadata: pushTags('kb-1', 'k2'), isDeleted: true })
      doc({ documentName: 'k3', documentPath: pushFolder('kb-2'), customMetadata: pushTags('kb-2', 'k3') })
      doc({ documentName: 'k4', documentPath: pushFolder('kb-1'), customMetadata: pushTags('kb-other', 'k4') })
      doc({ documentName: 'k5', documentPath: `${base()}/elsewhere`, customMetadata: pushTags('kb-1', 'k5') })
      doc({ orgId: otherOrg, documentName: 'k6', documentPath: pushFolder('kb-1', otherOrg), customMetadata: pushTags('kb-1', 'k6') })

      const body = await list('kb-1', { path: 'PipesHub/KnowledgeBase/push/kb-1' })

      expect(body).to.deep.equal({
        documents: [
          {
            documentId: String(mine._id),
            documentName: 'k1',
            documentPath: pushFolder('kb-1'),
            createdAt: 1000,
            tags: { connectorId: 'kb-1', pushRecordKey: 'k1' },
          },
        ],
        next: null,
      })
    })

    it('pages a folder by document id', async () => {
      const ids = ['k1', 'k2', 'k3'].map((key) =>
        String(doc({ documentName: key, documentPath: pushFolder('kb-1'), customMetadata: pushTags('kb-1', key) })._id))
      const path = 'PipesHub/KnowledgeBase/push/kb-1'

      const first = await list('kb-1', { path, limit: 2 })
      const second = await list('kb-1', { path, limit: 2, after: first.next })

      expect(first.next).to.equal(ids[1])
      expect([...first.documents, ...second.documents].map((d: Row) => d.documentId)).to.deep.equal(ids)
      expect(second.next).to.equal(null)
    })

    it('without a folder lists everything the connector owns, page by page', async () => {
      for (const key of ['k1', 'k2', 'k3']) {
        doc({ documentName: key, documentPath: pushFolder('kb-1'), customMetadata: pushTags('kb-1', key) })
      }
      doc({ documentName: 'k4', documentPath: `${base()}/elsewhere`, customMetadata: pushTags('kb-1', 'k4') })

      const first = await list('kb-1', { limit: 3 })
      const second = await list('kb-1', { limit: 3, after: first.next })

      expect(first.documents).to.have.length(3)
      const names = [...first.documents, ...second.documents].map((d: Row) => d.documentName).sort()
      expect(names).to.deep.equal(['k1', 'k2', 'k3', 'k4'])
      expect(second.next).to.equal(null)
    })
  })
})
