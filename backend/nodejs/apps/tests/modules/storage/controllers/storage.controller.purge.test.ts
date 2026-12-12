/// <reference types="mocha" />
import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import mongoose from 'mongoose'
import { StorageController } from '../../../../src/modules/storage/controllers/storage.controller'
import { DocumentModel } from '../../../../src/modules/storage/schema/document.schema'
import { StorageVendor } from '../../../../src/modules/storage/types/storage.service.types'
import { storedCopies } from '../../../../src/modules/storage/utils/utils'
import { AuthenticatedServiceRequest } from '../../../../src/libs/middlewares/types'
import { ServiceUnavailableError } from '../../../../src/libs/errors/http.errors'
import { withTokenOrg } from '../../../helpers/request-org-context'

type Row = Record<string, any>
type Filter = Record<string, unknown>

// Enough of Mongo's filter language for these queries: equality, $or and $in.
const matches = (row: Row, filter: Filter): boolean =>
  Object.entries(filter).every(([key, want]) => {
    if (key === '$or') return (want as Filter[]).some((branch) => matches(row, branch))
    if (want !== null && typeof want === 'object' && '$in' in want) {
      return (want as { $in: unknown[] }).$in.map(String).includes(String(row[key]))
    }
    return String(row[key]) === String(want)
  })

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

describe('StorageController purge', () => {
  let controller: StorageController
  let adapter: { deleteObject: sinon.SinonStub; deleteTree: sinon.SinonStub }
  let rows: Row[]
  const orgId = new mongoose.Types.ObjectId()
  const otherOrg = new mongoose.Types.ObjectId()

  const request = (params: Record<string, string>, org = orgId): AuthenticatedServiceRequest =>
    ({ tokenPayload: { orgId: String(org) }, params, query: {}, body: {}, headers: {} }) as any

  const row = (fields: Row = {}): Row => {
    const doc = {
      _id: new mongoose.Types.ObjectId(),
      orgId,
      documentName: 'envelope',
      isVersionedFile: true,
      storageVendor: StorageVendor.S3,
      documentPath: `${orgId}/PipesHub/records/vr-1`,
      s3: { url: 'https://bucket/current' },
      versionHistory: [
        { version: 0, s3: { url: 'https://bucket/v0' } },
        { version: 1, s3: { url: 'https://bucket/current' } },
      ],
      ...fields,
    }
    rows.push(doc)
    return doc
  }

  beforeEach(() => {
    rows = []
    const logger = { info: sinon.stub(), error: sinon.stub(), warn: sinon.stub(), debug: sinon.stub() }
    controller = withTokenOrg(new StorageController({ endpoint: 'http://localhost:3000' } as any, logger as any, {} as any))
    adapter = { deleteObject: sinon.stub().resolves(), deleteTree: sinon.stub().resolves({ statusCode: 200 }) }
    sinon.stub(controller, 'initializeStorageAdapter').resolves(adapter as any)
    sinon.stub(controller as any, 'getConfiguredStorageType').resolves('s3')
    sinon.stub(DocumentModel, 'findOne').callsFake(((filter: Filter) =>
      Promise.resolve(rows.find((r) => matches(r, filter)) ?? null)) as never)
    sinon.stub(DocumentModel, 'find').callsFake(((filter: Filter) =>
      Promise.resolve(rows.filter((r) => matches(r, filter)))) as never)
    sinon.stub(DocumentModel, 'deleteOne').callsFake(((filter: Filter) => {
      rows = rows.filter((r) => !matches(r, filter))
      return Promise.resolve({})
    }) as never)
  })

  afterEach(() => sinon.restore())

  describe('purgeDocumentById', () => {
    it('reads the document only once it holds the local-storage lock', async () => {
      // A move finishing while this request waits would otherwise leave it the old path.
      const doc = row()
      const order: string[] = []
      ;(controller as any).withLocalStorageLock = async (_req: unknown, _org: string, fn: () => Promise<unknown>) => {
        order.push('locked')
        return fn()
      }
      ;(DocumentModel.findOne as sinon.SinonStub).callsFake(((filter: Filter) => {
        order.push('read')
        return Promise.resolve(rows.find((r) => matches(r, filter)) ?? null)
      }) as never)
      const res = makeRes()
      await controller.purgeDocumentById(request({ documentId: String(doc._id) }), res, sinon.stub())
      expect(order).to.deep.equal(['locked', 'read'])
      expect(res.body).to.deep.equal({ purged: 1 })
    })

    it('removes every stored copy once, then the document', async () => {
      const doc = row()
      const res = makeRes()
      const next = sinon.stub()

      await controller.purgeDocumentById(request({ documentId: String(doc._id) }), res, next)

      expect(next.called).to.be.false
      expect(res.body).to.deep.equal({ purged: 1 })
      const removed = adapter.deleteObject.getCalls().map((c) => c.args[0].s3.url)
      expect(removed).to.deep.equal(['https://bucket/current', 'https://bucket/v0'])
      // Its own folder too, which holds any file a write cut short never recorded.
      expect(adapter.deleteTree.getCalls().map((c) => c.args[0])).to.deep.equal([`${doc.documentPath}/${doc._id}`])
      expect(adapter.deleteTree.calledAfter(adapter.deleteObject)).to.be.true
      expect(rows).to.have.length(0)
    })

    it('keeps a document whose folder cannot be removed, even with no stored copy recorded', async () => {
      const doc = row({ s3: undefined, versionHistory: [] })
      adapter.deleteTree.rejects(new Error('storage down'))
      const next = sinon.stub()

      await controller.purgeDocumentById(request({ documentId: String(doc._id) }), makeRes(), next)

      expect(next.firstCall.args[0]).to.be.instanceOf(ServiceUnavailableError)
      expect(rows).to.deep.equal([doc])
    })

    it('treats a document that is already gone as purged', async () => {
      const res = makeRes()

      await controller.purgeDocumentById(
        request({ documentId: String(new mongoose.Types.ObjectId()) }),
        res,
        sinon.stub<unknown[]>(),
      )

      expect(res.body).to.deep.equal({ purged: 0 })
      expect(adapter.deleteObject.called).to.be.false
    })

    it('keeps the document when a file cannot be removed, so a retry can find it', async () => {
      const doc = row()
      adapter.deleteObject.onSecondCall().rejects(new Error('storage down'))
      const next = sinon.stub()

      await controller.purgeDocumentById(request({ documentId: String(doc._id) }), makeRes(), next)

      expect(next.firstCall.args[0]).to.be.instanceOf(ServiceUnavailableError)
      expect(rows).to.deep.equal([doc])
    })

    it("never touches another organisation's document", async () => {
      const doc = row({ orgId: otherOrg })
      const res = makeRes()

      await controller.purgeDocumentById(request({ documentId: String(doc._id) }), res, sinon.stub<unknown[]>())

      expect(res.body).to.deep.equal({ purged: 0 })
      expect(rows).to.deep.equal([doc])
    })
  })

  describe('purgeVirtualRecordDocuments', () => {
    it("removes every document at the record's flat path and nothing else", async () => {
      row()
      row({ s3: { url: 'https://bucket/second' }, versionHistory: [] })
      const neighbour = row({ documentPath: `${orgId}/PipesHub/records/vr-10`, s3: { url: 'https://bucket/n' } })
      const elsewhere = row({ orgId: otherOrg, documentPath: `${otherOrg}/PipesHub/records/vr-1` })
      const res = makeRes()

      await controller.purgeVirtualRecordDocuments(request({ virtualRecordId: 'vr-1' }), res, sinon.stub<unknown[]>())

      expect(res.body).to.deep.equal({ purged: 2 })
      expect(rows).to.deep.equal([neighbour, elsewhere])
    })

    it("removes the record's documents filed under its folder path, not its neighbours'", async () => {
      const folder = `${orgId}/PipesHub/records/kb-1/Team/Reports`
      row({ documentName: 'record_vr-1', documentPath: folder })
      row({ documentName: 'metadata_vr-1', documentPath: folder, s3: { url: 'https://bucket/meta' }, versionHistory: [] })
      const sibling = row({ documentName: 'record_vr-2', documentPath: folder, s3: { url: 'https://bucket/s' } })
      const otherOrgsTwin = row({
        orgId: otherOrg,
        documentName: 'record_vr-1',
        documentPath: `${otherOrg}/PipesHub/records/kb-9`,
      })
      const res = makeRes()

      await controller.purgeVirtualRecordDocuments(request({ virtualRecordId: 'vr-1' }), res, sinon.stub<unknown[]>())

      expect(res.body).to.deep.equal({ purged: 2 })
      expect(rows).to.deep.equal([sibling, otherOrgsTwin])
    })

    it('looks documents up only in ways an index answers', async () => {
      await controller.purgeVirtualRecordDocuments(request({ virtualRecordId: 'vr-1' }), makeRes(), sinon.stub<unknown[]>())

      const filter = (DocumentModel.find as unknown as sinon.SinonStub).firstCall.args[0]
      const indexed = DocumentModel.schema.indexes().map(([keys]) => Object.keys(keys))
      // An index serves a branch when all its keys are in the branch, or when
      // its leading keys are exactly the branch's (a compound index's prefix).
      for (const branch of filter.$or as Filter[]) {
        const branchKeys = Object.keys(branch)
        const covered = indexed.some(
          (keys) =>
            keys.every((key) => key in branch) ||
            (keys.length > branchKeys.length &&
              keys.slice(0, branchKeys.length).every((key) => key in branch)),
        )
        expect(covered, `no index serves ${Object.keys(branch).join(', ')}`).to.be.true
      }
    })

    it('answers purged 0 when nothing is filed there', async () => {
      const res = makeRes()

      await controller.purgeVirtualRecordDocuments(request({ virtualRecordId: 'vr-9' }), res, sinon.stub<unknown[]>())

      expect(res.body).to.deep.equal({ purged: 0 })
      expect(adapter.deleteObject.called).to.be.false
    })
  })

  describe('purgeConversationDocuments', () => {
    const conversationId = '507f1f77bcf86cd799439099'

    it("removes every file the assistant stored for the chat, in both of its folders, and nothing else", async () => {
      row({ documentPath: `${orgId}/PipesHub/artifacts/${conversationId}` })
      row({ documentPath: `${orgId}/PipesHub/conversations/${conversationId}`, s3: { url: 'https://bucket/legacy' }, versionHistory: [] })
      const otherChat = row({ documentPath: `${orgId}/PipesHub/artifacts/507f1f77bcf86cd799439098`, s3: { url: 'https://bucket/o' } })
      const otherOrgSameChat = row({ orgId: otherOrg, documentPath: `${otherOrg}/PipesHub/artifacts/${conversationId}` })
      const nested = row({ documentPath: `${orgId}/PipesHub/artifacts/${conversationId}/x`, s3: { url: 'https://bucket/n' } })
      const res = makeRes()
      const next = sinon.stub()

      await controller.purgeConversationDocuments(request({ conversationId }), res, next)

      expect(next.called).to.be.false
      expect(res.body).to.deep.equal({ purged: 2 })
      expect(adapter.deleteObject.getCalls().map((c) => c.args[0].s3.url)).to.deep.equal([
        'https://bucket/current', 'https://bucket/v0', 'https://bucket/legacy',
      ])
      expect(rows).to.deep.equal([otherChat, otherOrgSameChat, nested])
    })

    it('keeps documents when a file cannot be removed, so a retry finishes', async () => {
      const doc = row({ documentPath: `${orgId}/PipesHub/artifacts/${conversationId}` })
      adapter.deleteObject.rejects(new Error('disk gone'))
      const next = sinon.stub()

      await controller.purgeConversationDocuments(request({ conversationId }), makeRes(), next)

      expect(next.firstCall.args[0]).to.be.instanceOf(ServiceUnavailableError)
      expect(rows).to.deep.equal([doc])
    })

    it('answers purged 0 for a chat with no files', async () => {
      const res = makeRes()

      await controller.purgeConversationDocuments(request({ conversationId }), res, sinon.stub<unknown[]>())

      expect(res.body).to.deep.equal({ purged: 0 })
    })

    it('looks documents up through the documentPath index', async () => {
      await controller.purgeConversationDocuments(request({ conversationId }), makeRes(), sinon.stub<unknown[]>())

      const filter = (DocumentModel.find as unknown as sinon.SinonStub).firstCall.args[0]
      expect(filter).to.have.property('documentPath')
      expect(DocumentModel.schema.path('documentPath').options.index).to.equal(true)
    })
  })
})

describe('storedCopies', () => {
  it('lists a document with no stored file as nothing to delete', () => {
    expect(storedCopies({ documentName: 'x', isVersionedFile: false } as any)).to.deep.equal([])
  })

  it('reads a Mongoose document through toObject and lists local copies by path', () => {
    const plain = {
      documentName: 'x',
      isVersionedFile: true,
      local: { url: 'file:///m/a/current/x.txt', localPath: 'file:///m/a/current/x.txt' },
      versionHistory: [{ local: { url: 'file:///m/a/versions/v0.txt' } }],
    }
    const copies = storedCopies({ toObject: () => plain } as any)

    expect(copies.map((c) => c.local?.url)).to.deep.equal([
      'file:///m/a/current/x.txt',
      'file:///m/a/versions/v0.txt',
    ])
  })
})
