/// <reference types="mocha" />
import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import mongoose from 'mongoose'
import { StorageController } from '../../../../src/modules/storage/controllers/storage.controller'
import { DocumentModel } from '../../../../src/modules/storage/schema/document.schema'
import { StorageVendor } from '../../../../src/modules/storage/types/storage.service.types'
import { HTTP_STATUS } from '../../../../src/libs/enums/http-status.enum'
import * as storageUtils from '../../../../src/modules/storage/utils/utils'
import { AuthenticatedServiceRequest } from '../../../../src/libs/middlewares/types'
import * as mimetypeModule from '../../../../src/modules/storage/mimetypes/mimetypes'
import { STORAGE_WRITE_FAILED_MESSAGE } from '../../../../src/modules/storage/constants/constants'
import { NotFoundError, ServiceUnavailableError } from '../../../../src/libs/errors/http.errors'
import { StorageConfigurationError } from '../../../../src/libs/errors/storage.errors'
import { inertWriteState, useInertWriteState } from '../../../support/inert-write-state'
import { setDocumentRepository } from '../../../../src/libs/repositories/document'

function makeOrgId() {
  return new mongoose.Types.ObjectId().toString()
}

function makeReq(overrides: any = {}): any {
  const orgId = overrides.orgId ?? makeOrgId()
  return {
    user: { orgId, userId: overrides.userId ?? makeOrgId() },
    headers: { authorization: 'Bearer test-token' },
    params: overrides.params ?? {},
    query: overrides.query ?? {},
    body: overrides.body ?? {},
    ...overrides,
  }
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
    type(contentType: string) {
      res.contentType = contentType
      return res
    },
    send(data: any) {
      res.body = data
      return res
    },
    setHeader: sinon.stub(),
  }
  return res
}

function makeAdapter(): any {
  return {
    uploadDocumentToStorageService: sinon.stub().resolves({ statusCode: 200, data: 'uploaded-url' }),
    getBufferFromStorageService: sinon.stub().resolves({ statusCode: 200, data: Buffer.from('file-data') }),
    getSignedUrl: sinon.stub().resolves({ statusCode: 200, data: 'https://signed.url' }),
    updateBuffer: sinon.stub().resolves({ statusCode: 200, data: 'updated-url' }),
    generatePresignedUrlForDirectUpload: sinon.stub().resolves({ statusCode: 200, data: { url: 'https://presigned.url?sig=abc' } }),
  }
}

function makeDocument(overrides: any = {}): any {
  const docId = new mongoose.Types.ObjectId()
  return {
    _id: docId,
    documentName: 'report',
    extension: '.pdf',
    documentPath: `org1/PipesHub/docs/${docId}`,
    isVersionedFile: true,
    storageVendor: StorageVendor.S3,
    versionHistory: [],
    mutationCount: 1,
    sizeInBytes: 1024,
    orgId: new mongoose.Types.ObjectId(),
    isDeleted: false,
    save: sinon.stub().resolves(),
    s3: { url: 'https://s3.url' },
    ...overrides,
  }
}

// Rows cross the repository seam as plain objects with string ids.
const withStringId = <T extends { _id: unknown }>(row: T) => ({ ...row, _id: String(row._id) })

describe('StorageController', () => {
  useInertWriteState()
  let controller: StorageController
  let mockKvs: any
  let mockConfig: any
  let mockLogger: any
  let adapter: ReturnType<typeof makeAdapter>
  let initAdapterStub: sinon.SinonStub

  beforeEach(() => {
    mockKvs = {
      get: sinon.stub().resolves(null),
      set: sinon.stub().resolves(),
      watchKey: sinon.stub().resolves(),
    }
    mockConfig = { endpoint: 'http://localhost:3000' }
    mockLogger = {
      info: sinon.stub(),
      error: sinon.stub(),
      warn: sinon.stub(),
      debug: sinon.stub(),
    }
    controller = new StorageController(mockConfig, mockLogger, mockKvs, 'test-scoped-secret')
    adapter = makeAdapter()
    initAdapterStub = sinon.stub(controller, 'initializeStorageAdapter').resolves(adapter as any)
  })

  afterEach(() => {
    sinon.restore()
  })

  // ── getStorageConfig ────────────────────────────────────────────────
  describe('getStorageConfig', () => {
    beforeEach(async () => {
      // The config is cached at module level; start every test without it.
      await controller.watchStorageType(mockKvs)
      mockKvs.watchKey.lastCall.args[1]()
    })

    it('should fetch config from CM service on first call', async () => {
      const fakeConfig = { mountName: 'test', baseUrl: 'http://storage' }
      const cmStub = sinon.stub().resolves({ statusCode: 200, data: fakeConfig })
      const CMCommand = require('../../../../src/libs/commands/configuration_manager/cm.service.command').ConfigurationManagerServiceCommand
      sinon.stub(CMCommand.prototype, 'execute').callsFake(cmStub)

      mockKvs.get.resolves(JSON.stringify({ cm: { endpoint: 'http://cm:3000' } }))
      const req = makeReq()

      const result = await controller.getStorageConfig(req, mockKvs, mockConfig)
      expect(result).to.deep.equal(fakeConfig)
    })

    it('should use internal route for service requests', async () => {
      const fakeConfig = { mountName: 'test-internal' }
      const CMCommand = require('../../../../src/libs/commands/configuration_manager/cm.service.command').ConfigurationManagerServiceCommand
      const executeStub = sinon.stub(CMCommand.prototype, 'execute').resolves({ statusCode: 200, data: fakeConfig })

      mockKvs.get.resolves(JSON.stringify({ cm: { endpoint: 'http://cm:3000' } }))
      const req = { tokenPayload: { orgId: makeOrgId() }, headers: { authorization: 'Bearer svc-token' }, params: {}, query: {}, body: {} }

      const result = await controller.getStorageConfig(req as any, mockKvs, mockConfig)
      expect(result).to.deep.equal(fakeConfig)
      expect(executeStub.calledOnce).to.equal(true)
    })
  })

  // ── cloneDocument ───────────────────────────────────────────────────
  describe('cloneDocument', () => {
    it('should upload a cloned document', async () => {
      const doc = makeDocument()
      const buffer = Buffer.from('clone-data')
      const next = sinon.stub()

      const result = await controller.cloneDocument(doc, buffer, 'new/path/file.pdf', next, adapter as any)
      expect(result).to.deep.equal({ statusCode: 200, data: 'uploaded-url' })
      expect(adapter.uploadDocumentToStorageService.calledOnce).to.be.true
    })

    it('should throw a plain storage message on failure and leave next to the caller', async () => {
      const doc = makeDocument()
      const next = sinon.stub()
      adapter.uploadDocumentToStorageService.rejects(new Error("EACCES: permission denied, open '/data/x'"))

      try {
        await controller.cloneDocument(doc, Buffer.from('x'), 'path', next, adapter as any)
        expect.fail('should have thrown')
      } catch (error: any) {
        expect(error.statusCode).to.equal(503)
        expect(error.message).to.equal(STORAGE_WRITE_FAILED_MESSAGE)
        expect(error.message).to.not.include('EACCES')
      }
      expect(next.called).to.be.false
    })
  })

  // ── compareDocuments ────────────────────────────────────────────────
  describe('compareDocuments', () => {
    it('should return true when buffers are equal', async () => {
      const buf = Buffer.from('same-content')
      adapter.getBufferFromStorageService
        .onFirstCall().resolves({ statusCode: 200, data: buf })
        .onSecondCall().resolves({ statusCode: 200, data: Buffer.from('same-content') })

      const result = await controller.compareDocuments(makeDocument(), 0, 1, adapter as any)
      expect(result).to.be.true
    })

    it('should return false when buffers differ', async () => {
      adapter.getBufferFromStorageService
        .onFirstCall().resolves({ statusCode: 200, data: Buffer.from('v1') })
        .onSecondCall().resolves({ statusCode: 200, data: Buffer.from('v2') })

      const result = await controller.compareDocuments(makeDocument(), 0, 1, adapter as any)
      expect(result).to.be.false
    })

    it('should return false when document is null', async () => {
      const result = await controller.compareDocuments(null as any, 0, 1, adapter as any)
      expect(result).to.be.false
    })
  })

  // ── getOrSetDefault ─────────────────────────────────────────────────
  describe('getOrSetDefault', () => {
    it('should return existing value', async () => {
      mockKvs.get.resolves('existing-value')
      const result = await controller.getOrSetDefault(mockKvs, 'key', 'default')
      expect(result).to.equal('existing-value')
      expect(mockKvs.set.called).to.be.false
    })

    it('should set and return default when key missing', async () => {
      mockKvs.get.resolves(null)
      const result = await controller.getOrSetDefault(mockKvs, 'key', 'default-val')
      expect(result).to.equal('default-val')
      expect(mockKvs.set.calledWith('key', 'default-val')).to.be.true
    })
  })

  // ── watchStorageType ────────────────────────────────────────────────
  describe('watchStorageType', () => {
    it('should register a watchKey callback', async () => {
      await controller.watchStorageType(mockKvs)
      expect(mockKvs.watchKey.calledOnce).to.be.true
    })
  })

  // ── initializeStorageAdapter ────────────────────────────────────────
  describe('initializeStorageAdapter', () => {
    beforeEach(() => {
      initAdapterStub.restore()
    })

    it('should throw InternalServerError when config is null', async () => {
      sinon.stub(controller, 'getStorageConfig').resolves(null)
      const req = makeReq()
      try {
        await controller.initializeStorageAdapter(req)
        expect.fail('should have thrown')
      } catch (err: any) {
        expect(err.message).to.equal('Storage configuration not found')
      }
    })
  })

  // ── getDocumentById ─────────────────────────────────────────────────
  describe('getDocumentById', () => {
    it('should return the document on success', async () => {
      const doc = makeDocument()
      sinon.stub(DocumentModel, 'findOne').returns({ exec: sinon.stub().resolves(doc) } as any)
      // findOne is called directly (not .exec()), so we stub to return a thenable
      ;(DocumentModel.findOne as sinon.SinonStub).resolves(doc)

      const req = makeReq({ params: { documentId: doc._id.toString() } })
      const res = makeRes()
      const next = sinon.stub()

      await controller.getDocumentById(req, res, next)
      expect(res.statusCode).to.equal(HTTP_STATUS.OK)
      // The repository hands back plain rows: ids are strings, which serialise the same. The fingerprint is the one added field.
      const { storageFingerprint, ...row } = JSON.parse(JSON.stringify(res.body))
      expect(row).to.deep.equal(JSON.parse(JSON.stringify(doc)))
      expect(storageFingerprint).to.include({ version: 1, verified: false, trusted: false, objectMissing: false })
      expect(storageFingerprint.object).to.equal(null)
    })

    it('should call next with BadRequestError when documentId is missing', async () => {
      const req = makeReq({ params: {} })
      const res = makeRes()
      const next = sinon.stub()

      await controller.getDocumentById(req, res, next)
      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0].message).to.include('document id')
    })

    it('should call next with NotFoundError when document not found', async () => {
      sinon.stub(DocumentModel, 'findOne').resolves(null)
      const req = makeReq({ params: { documentId: new mongoose.Types.ObjectId().toString() } })
      const res = makeRes()
      const next = sinon.stub()

      await controller.getDocumentById(req, res, next)
      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0].message).to.include('not found')
    })
  })

  // ── deleteDocumentById ──────────────────────────────────────────────
  // ── abortDirectUpload ───────────────────────────────────────────────
  describe('abortDirectUpload', () => {
    // A small in-memory collection, so "gone" means gone rather than "delete was called".
    // The documents a query can see, and a filter as Mongoose would receive it.
    type Row = Record<string, unknown>
    type Filter = Record<string, unknown>
    let rows: Row[]
    const matches = (row: Row, filter: Filter) =>
      Object.entries(filter).every(
        ([key, want]) => String(row[key]) === String(want),
      )

    const serviceReq = (
      orgId: string,
      documentId: string,
    ): AuthenticatedServiceRequest =>
      ({
        tokenPayload: { orgId },
        params: { documentId },
        query: {},
        body: {},
        headers: {},
      }) as unknown as AuthenticatedServiceRequest

    beforeEach(() => {
      rows = []
      sinon.stub(DocumentModel, 'findOne').callsFake(((filter: Filter) =>
        Promise.resolve(rows.find((row) => matches(row, filter)) ?? null)) as never)
      sinon.stub(DocumentModel, 'deleteOne').callsFake(((filter: Filter) => {
        const before = rows.length
        rows = rows.filter((row) => !matches(row, filter))
        return Promise.resolve({ deletedCount: before - rows.length })
      }) as never)
      sinon.stub(DocumentModel, 'findOneAndDelete').callsFake(((filter: Filter) => {
        const hit = rows.find((row) => matches(row, filter))
        if (hit) rows = rows.filter((row) => row !== hit)
        return Promise.resolve(hit ?? null)
      }) as never)
      sinon.stub(DocumentModel, 'updateOne').callsFake(((
        filter: Filter,
        update: { $unset?: Record<string, unknown> },
      ) => {
        for (const row of rows.filter((r) => matches(r, filter))) {
          for (const key of Object.keys(update.$unset ?? {})) delete row[key]
        }
        return Promise.resolve({})
      }) as never)
      adapter.objectExists = sinon.stub()
      adapter.deleteObject = sinon.stub().resolves()
    })

    const placeholder = (fields: any = {}) => {
      const row = makeDocument({ awaitingDirectUpload: true, ...fields })
      rows.push(row)
      return row
    }

    it('removes a placeholder whose file never arrived', async () => {
      const row = placeholder()
      adapter.objectExists.resolves(false)
      const res = makeRes()
      const next = sinon.stub()

      await controller.abortDirectUpload(serviceReq(String(row.orgId), String(row._id)), res, next)

      expect(next.called).to.be.false
      expect(res.body).to.deep.equal({ deleted: true })
      expect(rows).to.have.length(0)
      // Nothing describes the path now, so anything that lands there is cleared.
      expect(adapter.deleteObject.calledOnce).to.be.true
    })

    it('clears the path even if a file lands while the document is being removed', async () => {
      const row = placeholder()
      adapter.objectExists.resolves(false)
      const res = makeRes()

      const next = sinon.stub()
      await controller.abortDirectUpload(serviceReq(String(row.orgId), String(row._id)), res, next)

      expect(next.called).to.be.false
      expect(rows).to.have.length(0)
      expect(adapter.deleteObject.firstCall.args[0]._id).to.equal(String(row._id))
    })

    it('keeps a document that stopped being an unfinished upload mid-abort', async () => {
      const row = placeholder()
      adapter.objectExists.callsFake(async () => {
        // Something finished the upload between the check and the delete.
        delete row.awaitingDirectUpload
        return false
      })
      const next = sinon.stub()

      await controller.abortDirectUpload(serviceReq(String(row.orgId), String(row._id)), makeRes(), next)

      expect(next.firstCall.args[0].statusCode).to.equal(409)
      expect(rows).to.deep.equal([row])
      expect(adapter.deleteObject.called).to.be.false
    })

    describe('an upload that completed while it was being aborted', () => {
      const spied = () => {
        const spies = {
          adoptDirectUpload: sinon.stub().resolves(true),
          clearAwaitingDirectUpload: sinon.stub().resolves(),
          bumpSeq: sinon.stub().resolves({ writeSeq: 2 }),
        }
        const base = inertWriteState()
        setDocumentRepository(new Proxy(base, { get: (t, prop, r) => (prop in spies ? (spies as any)[prop] : Reflect.get(t, prop, r)) }))
        return spies
      }

      it('adopts the object the way a verified read does (its real size), then refuses with 409', async () => {
        const row = placeholder()
        adapter.objectExists.resolves(true)
        adapter.statObject = sinon.stub().resolves({ size: 5, etag: 'e', lastModified: null })
        const spies = spied()
        const next = sinon.stub()

        await controller.abortDirectUpload(serviceReq(String(row.orgId), String(row._id)), makeRes(), next)

        expect(spies.adoptDirectUpload.calledOnceWith(String(row.orgId), String(row._id), 5)).to.be.true
        expect(spies.clearAwaitingDirectUpload.called).to.be.false
        expect(next.firstCall.args[0].statusCode).to.equal(409)
      })

      it('falls back to clearing the flag and moving the sequence when the object cannot be stat-ed', async () => {
        const row = placeholder()
        adapter.objectExists.resolves(true)
        adapter.statObject = sinon.stub().rejects(new Error('Method not implemented'))
        const spies = spied()
        const next = sinon.stub()

        await controller.abortDirectUpload(serviceReq(String(row.orgId), String(row._id)), makeRes(), next)

        expect(spies.adoptDirectUpload.called).to.be.false
        expect(spies.clearAwaitingDirectUpload.calledOnce).to.be.true
        expect(spies.bumpSeq.calledOnce).to.be.true
        expect(next.firstCall.args[0].statusCode).to.equal(409)
      })
    })

    it('still reports success when the path could not be cleared', async () => {
      const row = placeholder()
      adapter.objectExists.resolves(false)
      adapter.deleteObject.rejects(new Error('AccessDenied'))
      const res = makeRes()
      const next = sinon.stub()

      await controller.abortDirectUpload(serviceReq(String(row.orgId), String(row._id)), res, next)

      expect(next.called).to.be.false
      expect(res.body).to.deep.equal({ deleted: true })
      expect(rows).to.have.length(0)
    })

    it('a storage check that fails keeps the document: a 503 whose cause is the vendor code, with no line of its own', async () => {
      const row = placeholder()
      adapter.objectExists.rejects(Object.assign(new Error('n5d-vendor-text'), { name: 'AccessDenied', $metadata: { httpStatusCode: 403 } }))
      const next = sinon.stub()

      await controller.abortDirectUpload(serviceReq(String(row.orgId), String(row._id)), makeRes(), next)

      expect(next.firstCall.args[0]).to.be.instanceOf(ServiceUnavailableError)
      expect(next.firstCall.args[0].cause).to.deep.equal({ status: 403, code: 'AccessDenied' })
      expect(rows).to.deep.equal([row])
      expect(mockLogger.error.called || mockLogger.warn.called).to.be.false
    })

    it('refuses when the file is in storage, and keeps the document', async () => {
      const row = placeholder()
      adapter.objectExists.resolves(true)
      const next = sinon.stub()

      await controller.abortDirectUpload(serviceReq(String(row.orgId), String(row._id)), makeRes(), next)

      expect(next.firstCall.args[0].statusCode).to.equal(409)
      expect(rows).to.deep.equal([row])
      // Stored, so it is no longer an unfinished upload.
      expect(row.awaitingDirectUpload).to.be.undefined
    })

    it("refuses another organization's document without touching storage", async () => {
      const row = placeholder()
      adapter.objectExists.resolves(false)
      const next = sinon.stub()

      await controller.abortDirectUpload(
        serviceReq(new mongoose.Types.ObjectId().toString(), String(row._id)), makeRes(), next)

      expect(next.firstCall.args[0].statusCode).to.equal(404)
      expect(adapter.objectExists.called).to.be.false
      expect(rows).to.have.length(1)
    })

    it('refuses a document that was never a direct upload', async () => {
      const row = makeDocument()
      rows.push(row)
      adapter.objectExists.resolves(false)
      const next = sinon.stub()

      await controller.abortDirectUpload(serviceReq(String(row.orgId), String(row._id)), makeRes(), next)

      expect(next.firstCall.args[0].statusCode).to.equal(409)
      expect(adapter.objectExists.called).to.be.false
      expect(rows).to.have.length(1)
    })

    it('keeps the document when storage cannot say whether the file arrived', async () => {
      const row = placeholder()
      adapter.objectExists.rejects(new Error('socket hang up'))
      const next = sinon.stub()

      await controller.abortDirectUpload(serviceReq(String(row.orgId), String(row._id)), makeRes(), next)

      expect(next.firstCall.args[0].statusCode).to.equal(503)
      expect(rows).to.have.length(1)
    })
  })

  describe('deleteByConnector', () => {
    const cursorOf = (docs: any[]) => ({
      select: () => ({
        lean: () => ({
          cursor: () => ({
            async *[Symbol.asyncIterator]() {
              yield* docs
            },
          }),
        }),
      }),
    })

    it('deletes the files of tagged documents outside the connector prefixes before their rows', async () => {
      const orgId = makeOrgId()
      const flatDoc = { _id: new mongoose.Types.ObjectId(), documentPath: `${orgId}/PipesHub/records/vr-1` }
      const findStub = sinon.stub(DocumentModel, 'find').returns(cursorOf([flatDoc]) as any)
      const deleteManyStub = sinon.stub(DocumentModel, 'deleteMany').resolves({ deletedCount: 4 } as any)
      adapter.deleteTree = sinon.stub().resolves({ statusCode: 200 })
      const res = makeRes()
      const next = sinon.stub()

      await controller.deleteByConnector(
        makeReq({ orgId, params: { connectorId: 'conn-1' } }), res, next,
      )

      expect(next.called).to.be.false
      const deleted = adapter.deleteTree.getCalls().map((c: any) => c.args[0])
      expect(deleted).to.include(`${flatDoc.documentPath}/${flatDoc._id}`)
      expect(deleted).to.have.length(4)
      // Only documents outside every prefix are looked up one by one.
      expect(findStub.firstCall.args[0]).to.have.property('$nor')
      expect(deleteManyStub.calledAfter(adapter.deleteTree)).to.be.true
      expect(res.body).to.deep.equal({ deleted: 4 })
      // A static message; the connector and the count are fields.
      expect(mockLogger.info.args).to.deep.equal([
        ['Deleted storage documents for a connector', { connector_id: 'conn-1', deleted: 4 }],
      ])
    })

    it('keeps every row and fails when a tagged document cannot be deleted from storage', async () => {
      const orgId = makeOrgId()
      const failing = { _id: new mongoose.Types.ObjectId(), documentPath: `${orgId}/PipesHub/records/vr-2` }
      const other = { _id: new mongoose.Types.ObjectId(), documentPath: `${orgId}/PipesHub/records/vr-3` }
      sinon.stub(DocumentModel, 'find').returns(cursorOf([failing, other]) as any)
      const deleteManyStub = sinon.stub(DocumentModel, 'deleteMany').resolves({ deletedCount: 2 } as any)
      adapter.deleteTree = sinon.stub().callsFake(async (path: string) => {
        if (path.endsWith(String(failing._id))) throw new Error('AccessDenied')
        return { statusCode: 200 }
      })
      const res = makeRes()
      const next = sinon.stub()

      await controller.deleteByConnector(
        makeReq({ orgId, params: { connectorId: 'conn-1' } }), res, next,
      )

      // The other document's files are still deleted; no row goes, so a retry finds the failed one.
      const deleted = adapter.deleteTree.getCalls().map((c: any) => c.args[0])
      expect(deleted).to.include(`${other.documentPath}/${other._id}`)
      expect(deleteManyStub.called).to.be.false
      expect(res.body).to.equal(null)
      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0].statusCode).to.equal(HTTP_STATUS.SERVICE_UNAVAILABLE)
      expect(mockLogger.warn.calledOnce).to.be.true
    })
  })

  describe('findMissingDocuments', () => {
    // A query stub that answers like Mongo: only rows matching _id $in, orgId and isDeleted.
    const stubFind = (rows: any[]) =>
      sinon.stub(DocumentModel, 'find').callsFake(((filter: any) => {
        const ids = (filter._id.$in as string[]).map(String)
        const hits = rows.filter(
          (r) =>
            ids.includes(String(r._id)) &&
            String(r.orgId) === String(filter.orgId) &&
            r.isDeleted === filter.isDeleted,
        )
        return { select: () => ({ lean: () => ({ exec: async () => hits }) }) }
      }) as any)

    const serviceReq = (orgId: string, documentIds: string[]): any => ({
      tokenPayload: { orgId },
      params: {},
      query: {},
      body: { documentIds },
      headers: {},
    })

    it('answers the ids that do not exist for the org, in one query', async () => {
      const orgId = makeOrgId()
      const live = new mongoose.Types.ObjectId()
      const gone = new mongoose.Types.ObjectId()
      const findStub = stubFind([{ _id: live, orgId, isDeleted: false }])
      const res = makeRes()
      const next = sinon.stub()

      await controller.findMissingDocuments(serviceReq(orgId, [String(live), String(gone)]), res, next)

      expect(next.called).to.be.false
      expect(findStub.calledOnce).to.be.true
      expect(res.statusCode).to.equal(HTTP_STATUS.OK)
      expect(res.body).to.deep.equal({ missing: [String(gone)] })
    })

    it('counts a deleted document as missing, as download does', async () => {
      const orgId = makeOrgId()
      const deleted = new mongoose.Types.ObjectId()
      stubFind([{ _id: deleted, orgId, isDeleted: true }])
      const res = makeRes()

      await controller.findMissingDocuments(serviceReq(orgId, [String(deleted)]), res, sinon.stub<unknown[]>())

      expect(res.body).to.deep.equal({ missing: [String(deleted)] })
    })

    it("counts another org's document as missing", async () => {
      const doc = new mongoose.Types.ObjectId()
      const findStub = stubFind([{ _id: doc, orgId: makeOrgId(), isDeleted: false }])
      const orgId = makeOrgId()
      const res = makeRes()

      await controller.findMissingDocuments(serviceReq(orgId, [String(doc)]), res, sinon.stub<unknown[]>())

      expect(String(findStub.firstCall.args[0]!.orgId)).to.equal(orgId)
      expect(res.body).to.deep.equal({ missing: [String(doc)] })
    })

    it('answers a malformed id as missing without querying it', async () => {
      const orgId = makeOrgId()
      const findStub = stubFind([])
      const res = makeRes()

      await controller.findMissingDocuments(serviceReq(orgId, ['not-an-id', 'not-an-id']), res, sinon.stub<unknown[]>())

      expect(findStub.called).to.be.false
      expect(res.body).to.deep.equal({ missing: ['not-an-id'] })
    })

    it('passes a failed query on rather than answering that nothing is missing', async () => {
      sinon.stub(DocumentModel, 'find').throws(new Error('mongo down'))
      const res = makeRes()
      const next = sinon.stub()

      await controller.findMissingDocuments(
        serviceReq(makeOrgId(), [String(new mongoose.Types.ObjectId())]), res, next,
      )

      expect(next.calledOnce).to.be.true
      expect(res.body).to.equal(null)
    })
  })

  describe('deleteDocumentById', () => {
    it('should soft-delete a document', async () => {
      const doc = makeDocument()
      sinon.stub(DocumentModel, 'findOne').resolves(doc)

      const req = makeReq({ params: { documentId: doc._id.toString() } })
      const res = makeRes()
      const next = sinon.stub()

      await controller.deleteDocumentById(req, res, next)
      expect(doc.isDeleted).to.be.true
      expect(doc.save.calledOnce).to.be.true
      expect(res.statusCode).to.equal(HTTP_STATUS.OK)
    })

    it('should call next with NotFoundError when document missing', async () => {
      sinon.stub(DocumentModel, 'findOne').resolves(null)
      const req = makeReq({ params: { documentId: new mongoose.Types.ObjectId().toString() } })
      const res = makeRes()
      const next = sinon.stub()

      await controller.deleteDocumentById(req, res, next)
      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0].message).to.include('does not exist')
    })

    it('answers not found when the row is removed between the read and the soft delete', async () => {
      const doc = makeDocument()
      sinon.stub(DocumentModel, 'findOne').onFirstCall().resolves(doc).onSecondCall().resolves(null)

      const req = makeReq({ params: { documentId: doc._id.toString() } })
      const res = makeRes()
      const next = sinon.stub()

      await controller.deleteDocumentById(req, res, next)
      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0]).to.be.instanceOf(NotFoundError)
      expect(doc.save.called).to.be.false
    })

    it('saveDocument answers not found, not a server error, when the row is gone', async () => {
      const doc = makeDocument()
      sinon.stub(DocumentModel, 'findOne').resolves(null)

      let thrown: unknown
      try {
        await (controller as any).saveDocument(doc, { documentName: 'renamed' })
      } catch (error) {
        thrown = error
      }
      expect(thrown).to.be.instanceOf(NotFoundError)
    })

    it('should set deletedByUserId when userId present', async () => {
      const userId = makeOrgId()
      const doc = makeDocument()
      sinon.stub(DocumentModel, 'findOne').resolves(doc)

      const req = makeReq({ userId, params: { documentId: doc._id.toString() } })
      const res = makeRes()
      const next = sinon.stub()

      await controller.deleteDocumentById(req, res, next)
      expect(doc.deletedByUserId).to.exist
    })
  })

  // ── createPlaceholderDocument ───────────────────────────────────────
  describe('createPlaceholderDocument', () => {
    it('should create a placeholder document', async () => {
      const orgId = makeOrgId()
      const savedDoc = makeDocument({ orgId: new mongoose.Types.ObjectId(orgId) })
      sinon.stub(DocumentModel, 'create').resolves(savedDoc)
      mockKvs.get.resolves(JSON.stringify({ storageType: 's3' }))

      const req = makeReq({
        orgId,
        body: {
          documentName: 'test-doc',
          extension: 'pdf',
          isVersionedFile: false,
          documentPath: 'docs',
        },
      })
      const res = makeRes()
      const next = sinon.stub()

      await controller.createPlaceholderDocument(req, res, next)
      expect(res.statusCode).to.equal(200)
    })

    it('records a placeholder on local storage when no storage type is saved', async () => {
      const orgId = makeOrgId()
      sinon.stub(DocumentModel, 'create').resolves(makeDocument({ orgId: new mongoose.Types.ObjectId(orgId) }))
      mockKvs.get.resolves('{}')
      const vendor = sinon.spy(storageUtils, 'getStorageVendor')

      const req = makeReq({
        orgId,
        body: { documentName: 'test-doc', extension: 'pdf', isVersionedFile: false, documentPath: 'docs' },
      })
      const res = makeRes()

      await controller.createPlaceholderDocument(req, res, sinon.stub())
      expect(res.statusCode).to.equal(200)
      expect(vendor.returnValues).to.deep.equal([StorageVendor.Local])
    })

    it('should throw BadRequestError when orgId missing', async () => {
      const req = makeReq({ body: { documentName: 'test' } })
      // Remove user to make orgId extraction fail
      delete req.user
      req.tokenPayload = undefined
      const res = makeRes()
      const next = sinon.stub()

      await controller.createPlaceholderDocument(req, res, next)
      expect(next.calledOnce).to.be.true
    })

    it('should throw BadRequestError when document name has extension', async () => {
      sinon.stub(storageUtils, 'hasExtension').returns(true)
      const req = makeReq({
        body: { documentName: 'report.pdf', extension: 'pdf' },
      })
      const res = makeRes()
      const next = sinon.stub()

      await controller.createPlaceholderDocument(req, res, next)
      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0].message).to.include('extensions')
    })

    it('should throw BadRequestError when document name has forward slash', async () => {
      sinon.stub(storageUtils, 'hasExtension').returns(false)
      const req = makeReq({
        body: { documentName: 'path/report', extension: 'pdf' },
      })
      const res = makeRes()
      const next = sinon.stub()

      await controller.createPlaceholderDocument(req, res, next)
      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0].message).to.include('forward slash')
    })
  })

  // ── uploadDocument ──────────────────────────────────────────────────
  describe('uploadDocument', () => {
    it('should call UploadDocumentService on valid storage type', async () => {
      mockKvs.get.resolves(JSON.stringify({ storageType: 's3' }))
      sinon.stub(storageUtils, 'isValidStorageVendor').returns(true)
      sinon.stub(storageUtils, 'getStorageVendor').returns(StorageVendor.S3)

      const UploadDocumentService = require('../../../../src/modules/storage/controllers/storage.upload.service').UploadDocumentService
      sinon.stub(UploadDocumentService.prototype, 'uploadDocument').resolves()

      const req = makeReq({ body: { fileBuffer: { buffer: Buffer.from('x'), originalname: 'f.pdf', size: 1, mimetype: 'application/pdf' } } })
      const res = makeRes()
      const next = sinon.stub()

      await controller.uploadDocument(req, res, next)
      expect(next.called).to.be.false
    })

    it('should call next with BadRequestError on invalid storage type', async () => {
      mockKvs.get.resolves(JSON.stringify({ storageType: 'invalid' }))
      sinon.stub(storageUtils, 'isValidStorageVendor').returns(false)

      const req = makeReq({ body: { fileBuffer: {} } })
      const res = makeRes()
      const next = sinon.stub()

      await controller.uploadDocument(req, res, next)
      expect(next.calledOnce).to.be.true
    })

    it('uploads on local storage when no storage type is saved', async () => {
      mockKvs.get.resolves('{}')
      const vendor = sinon.spy(storageUtils, 'getStorageVendor')
      const UploadDocumentService = require('../../../../src/modules/storage/controllers/storage.upload.service').UploadDocumentService
      sinon.stub(UploadDocumentService.prototype, 'uploadDocument').resolves()

      const req = makeReq({ body: { fileBuffer: { buffer: Buffer.from('x'), originalname: 'f.pdf', size: 1, mimetype: 'application/pdf' } } })
      const next = sinon.stub()

      await controller.uploadDocument(req, makeRes(), next)
      expect(next.called).to.be.false
      expect(vendor.returnValues).to.deep.equal([StorageVendor.Local])
    })

    it('reports storage that cannot be opened as a file that was not saved', async () => {
      initAdapterStub.rejects(new StorageConfigurationError('Failed to initialize mount point', { mountPath: '/root/.local/PipesHub' }))

      const next = sinon.stub()
      await controller.uploadDocument(makeReq({ body: { fileBuffer: {} } }), makeRes(), next)

      const error = next.firstCall.args[0]
      expect(error).to.be.instanceOf(ServiceUnavailableError)
      expect(error.message).to.equal(STORAGE_WRITE_FAILED_MESSAGE)
      // The error middleware's line says why; the controller writes none, and never the mount path.
      expect(error.cause).to.deep.equal({})
      expect(mockLogger.error.called).to.be.false
    })

    it('reports storage that cannot be opened with the vendor status and code as the cause', async () => {
      initAdapterStub.rejects(
        new StorageConfigurationError('Failed to initialize S3 adapter', { originalError: 'n5d-vendor-text', statusCode: 403, code: 'InvalidAccessKeyId' }),
      )

      const next = sinon.stub()
      await controller.uploadDocument(makeReq({ body: { fileBuffer: {} } }), makeRes(), next)

      expect(next.firstCall.args[0].cause).to.deep.equal({ status: 403, code: 'InvalidAccessKeyId' })
      expect(mockLogger.error.called).to.be.false
    })

    it('passes on a failure that is not about storage unchanged', async () => {
      const failure = new NotFoundError('Storage configuration not found')
      initAdapterStub.rejects(failure)

      const next = sinon.stub()
      await controller.uploadDocument(makeReq({ body: { fileBuffer: {} } }), makeRes(), next)

      expect(next.firstCall.args[0]).to.equal(failure)
    })
  })

  // ── downloadDocument ────────────────────────────────────────────────
  describe('downloadDocument', () => {
    it('should return signed URL for non-local storage', async () => {
      const doc = makeDocument({ storageVendor: StorageVendor.S3 })
      sinon.stub(storageUtils, 'getDocumentInfo').resolves({ document: doc })
      mockKvs.get.resolves(JSON.stringify({ storageType: 's3' }))

      const req = makeReq({ params: { documentId: doc._id.toString() }, query: {} })
      const res = makeRes()
      const next = sinon.stub()

      await controller.downloadDocument(req, res, next)
      expect(res.statusCode).to.equal(200)
      expect(res.body).to.have.property('signedUrl')
    })

    it('should serve file from local storage when vendor is Local', async () => {
      const doc = makeDocument({ storageVendor: StorageVendor.Local })
      sinon.stub(storageUtils, 'getDocumentInfo').resolves({ document: doc })
      mockKvs.get.resolves(JSON.stringify({ storageType: 'local' }))
      const serveStub = sinon.stub(storageUtils, 'serveFileFromLocalStorage')

      const req = makeReq({ params: { documentId: doc._id.toString() }, query: {} })
      const res = makeRes()
      const next = sinon.stub()

      await controller.downloadDocument(req, res, next)
      expect(serveStub.calledOnce).to.be.true
    })

    it('serves a local document on local storage when no storage type is saved', async () => {
      const doc = makeDocument({ storageVendor: StorageVendor.Local })
      sinon.stub(storageUtils, 'getDocumentInfo').resolves({ document: doc })
      mockKvs.get.resolves('{}')
      const serveStub = sinon.stub(storageUtils, 'serveFileFromLocalStorage')
      const next = sinon.stub()

      await controller.downloadDocument(makeReq({ params: { documentId: doc._id.toString() }, query: {} }), makeRes(), next)
      expect(next.called).to.be.false
      expect(serveStub.calledOnce).to.be.true
    })

    it('should throw NotFoundError when document not found', async () => {
      sinon.stub(storageUtils, 'getDocumentInfo').resolves(undefined)

      const req = makeReq({ params: { documentId: makeOrgId() }, query: {} })
      const res = makeRes()
      const next = sinon.stub()

      await controller.downloadDocument(req, res, next)
      expect(next.calledOnce).to.be.true
    })

    it('should throw BadRequestError when version exceeds history', async () => {
      const doc = makeDocument({ versionHistory: [{ version: 0 }] })
      sinon.stub(storageUtils, 'getDocumentInfo').resolves({ document: doc })
      mockKvs.get.resolves(JSON.stringify({ storageType: 's3' }))

      const req = makeReq({ params: { documentId: doc._id.toString() }, query: { version: '5' } })
      const res = makeRes()
      const next = sinon.stub()

      await controller.downloadDocument(req, res, next)
      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0].message).to.include("version doesn't exist")
    })

    it('should throw BadRequestError for non-versioned file with version param', async () => {
      const doc = makeDocument({ isVersionedFile: false, versionHistory: [{ version: 0 }] })
      sinon.stub(storageUtils, 'getDocumentInfo').resolves({ document: doc })
      mockKvs.get.resolves(JSON.stringify({ storageType: 's3' }))

      const req = makeReq({ params: { documentId: doc._id.toString() }, query: { version: '0' } })
      const res = makeRes()
      const next = sinon.stub()

      await controller.downloadDocument(req, res, next)
      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0].message).to.include('non-versioned')
    })

    it('answers 409 when the document is stored on another vendor', async () => {
      const doc = makeDocument({ storageVendor: StorageVendor.AzureBlob })
      sinon.stub(storageUtils, 'getDocumentInfo').resolves({ document: doc })
      mockKvs.get.resolves(JSON.stringify({ storageType: 's3' }))

      const req = makeReq({ params: { documentId: doc._id.toString() }, query: {} })
      const res = makeRes()
      const next = sinon.stub()

      await controller.downloadDocument(req, res, next)
      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0].message).to.include('mismatch')
      expect(next.firstCall.args[0].statusCode).to.equal(409)
    })
  })

  // ── getDocumentBuffer ───────────────────────────────────────────────
  describe('getDocumentBuffer', () => {
    it('should return buffer on success', async () => {
      const doc = makeDocument()
      sinon.stub(storageUtils, 'getDocumentInfo').resolves({ document: doc })

      const req = makeReq({ query: {} })
      const res = makeRes()
      const next = sinon.stub()

      await controller.getDocumentBuffer(req, res, next)
      expect(res.statusCode).to.equal(HTTP_STATUS.OK)
      expect(next.called).to.be.false
      // Raw bytes, not a JSON array of numbers: a large file's JSON would overflow V8.
      expect(res.contentType).to.equal('application/octet-stream')
      expect(Buffer.isBuffer(res.body)).to.be.true
      expect(res.body.toString()).to.equal('file-data')
    })

    it('should throw NotFoundError when document not found', async () => {
      sinon.stub(storageUtils, 'getDocumentInfo').resolves(undefined)

      const req = makeReq({ query: {} })
      const res = makeRes()
      const next = sinon.stub()

      await controller.getDocumentBuffer(req, res, next)
      expect(next.calledOnce).to.be.true
    })

    it('should throw BadRequestError when version exceeds history', async () => {
      const doc = makeDocument({ versionHistory: [{ version: 0 }] })
      sinon.stub(storageUtils, 'getDocumentInfo').resolves({ document: doc })

      const req = makeReq({ query: { version: '5' } })
      const res = makeRes()
      const next = sinon.stub()

      await controller.getDocumentBuffer(req, res, next)
      expect(next.calledOnce).to.be.true
    })

    it('should return 500 when buffer fetch fails', async () => {
      const doc = makeDocument()
      sinon.stub(storageUtils, 'getDocumentInfo').resolves({ document: doc })
      adapter.getBufferFromStorageService.resolves({ statusCode: 500, msg: 'failed' })

      const req = makeReq({ query: {} })
      const res = makeRes()
      const next = sinon.stub()

      await controller.getDocumentBuffer(req, res, next)
      expect(res.statusCode).to.equal(HTTP_STATUS.INTERNAL_SERVER)
    })
  })

  // ── createDocumentBuffer ────────────────────────────────────────────
  describe('createDocumentBuffer', () => {
    it('should upload buffer and update document on success', async () => {
      const doc = makeDocument({ mutationCount: 1, sizeInBytes: 100 })
      sinon.stub(storageUtils, 'getDocumentInfo').resolves({ document: doc })
      sinon.stub(DocumentModel, 'findOne').resolves(doc)
      adapter.updateBuffer.resolves({ statusCode: 200, data: 'ok' })

      const req = makeReq({ body: { fileBuffer: { buffer: Buffer.from('new'), size: 200 } } })
      const res = makeRes()
      const next = sinon.stub()

      await controller.createDocumentBuffer(req, res, next)
      expect(res.statusCode).to.equal(200)
      expect(doc.mutationCount).to.equal(2)
      expect(doc.sizeInBytes).to.equal(200)
      expect(doc.save.calledOnce).to.be.true
    })

    it('should throw when document not found', async () => {
      sinon.stub(storageUtils, 'getDocumentInfo').resolves(undefined)

      const req = makeReq({ body: { fileBuffer: { buffer: Buffer.from('x'), size: 10 } } })
      const res = makeRes()
      const next = sinon.stub()

      await controller.createDocumentBuffer(req, res, next)
      expect(next.calledOnce).to.be.true
    })

    it('should throw InternalServerError on upload failure', async () => {
      const doc = makeDocument()
      sinon.stub(storageUtils, 'getDocumentInfo').resolves({ document: doc })
      sinon.stub(DocumentModel, 'findOne').resolves(doc)
      adapter.updateBuffer.resolves({ statusCode: 500, msg: 'disk full' })

      const req = makeReq({ body: { fileBuffer: { buffer: Buffer.from('x'), size: 10 } } })
      const res = makeRes()
      const next = sinon.stub()

      await controller.createDocumentBuffer(req, res, next)
      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0].statusCode).to.equal(503)
      expect(next.firstCall.args[0].message).to.equal(STORAGE_WRITE_FAILED_MESSAGE)
      expect(next.firstCall.args[0].message).to.not.include('disk full')
      expect(doc.save.called).to.be.false
    })
  })

  // ── uploadNextVersionDocument ───────────────────────────────────────
  describe('uploadNextVersionDocument', () => {
    it('should upload next version for document with no version history', async () => {
      const doc = makeDocument({ versionHistory: [], storageVendor: StorageVendor.S3 })
      sinon.stub(storageUtils, 'getDocumentInfo').resolves({ document: doc })
      sinon.stub(DocumentModel, 'findOne').resolves(doc)
      sinon.stub(storageUtils, 'getDocumentRootPath').returns('org/path/doc')
      sinon.stub(storageUtils, 'normalizeExtension').returns('.pdf')
      sinon.stub(storageUtils, 'getVersionFilePath').returns('org/path/doc/versions/v0.pdf')
      sinon.stub(storageUtils, 'getCurrentFilePath').returns('org/path/doc/current/report.pdf')
      mockKvs.get.resolves(JSON.stringify({ storageType: 's3' }))
      sinon.stub(controller, 'cloneDocument').resolves({ statusCode: 200, data: 'v0-url' })

      const req = makeReq({
        body: {
          fileBuffer: { buffer: Buffer.from('new-ver'), originalname: 'report.pdf', size: 500, mimetype: 'application/pdf' },
          currentVersionNote: 'initial',
          nextVersionNote: 'v1',
        },
      })
      const res = makeRes()
      const next = sinon.stub()

      await controller.uploadNextVersionDocument(req, res, next)
      expect(res.statusCode).to.equal(HTTP_STATUS.OK)
      expect(doc.save.calledOnce).to.be.true
    })

    const nextVersionSetup = () => {
      const doc = makeDocument({ versionHistory: [], storageVendor: StorageVendor.S3 })
      sinon.stub(storageUtils, 'getDocumentInfo').resolves({ document: doc })
      sinon.stub(DocumentModel, 'findOne').resolves(doc)
      sinon.stub(storageUtils, 'getDocumentRootPath').returns('org/path/doc')
      sinon.stub(storageUtils, 'normalizeExtension').returns('.pdf')
      sinon.stub(storageUtils, 'getVersionFilePath').returns('org/path/doc/versions/v1.pdf')
      sinon.stub(storageUtils, 'getCurrentFilePath').returns('org/path/doc/current/report.pdf')
      mockKvs.get.resolves(JSON.stringify({ storageType: 's3' }))
      sinon.stub(controller, 'cloneDocument').resolves({ statusCode: 200, data: 'v0-url' })
      const req = makeReq({
        body: {
          fileBuffer: { buffer: Buffer.from('new-ver'), originalname: 'report.pdf', size: 500, mimetype: 'application/pdf' },
        },
      })
      return { doc, req }
    }

    it('should refuse a malformed user id with 400 before writing anything', async () => {
      const { doc, req } = nextVersionSetup()
      req.user.userId = 'not-a-user-id'
      const next = sinon.stub()

      await controller.uploadNextVersionDocument(req, makeRes(), next)

      expect((controller.cloneDocument as sinon.SinonStub).called).to.be.false
      expect(adapter.uploadDocumentToStorageService.called).to.be.false
      expect(doc.save.called).to.be.false
      expect(next.firstCall.args[0].statusCode).to.equal(HTTP_STATUS.BAD_REQUEST)
      expect(next.firstCall.args[0].message).to.contain("The user id in the storage token isn't valid")
    })

    it('should leave the current file untouched when the new version cannot be written', async () => {
      const { doc, req } = nextVersionSetup()
      adapter.uploadDocumentToStorageService.reset()
      adapter.uploadDocumentToStorageService.rejects(new Error('ENOSPC: no space left on device'))
      const next = sinon.stub()

      await controller.uploadNextVersionDocument(req, makeRes(), next)

      // The current file is written only after the version file is safely stored.
      expect(adapter.uploadDocumentToStorageService.calledOnce).to.be.true
      expect(adapter.uploadDocumentToStorageService.firstCall.args[0].documentPath).to.equal('org/path/doc/versions/v1.pdf')
      expect(doc.save.called).to.be.false
      expect(next.firstCall.args[0].statusCode).to.equal(503)
      expect(next.firstCall.args[0].message).to.equal(STORAGE_WRITE_FAILED_MESSAGE)
    })

    it('should not record the new version when the current file cannot be written', async () => {
      const { doc, req } = nextVersionSetup()
      adapter.uploadDocumentToStorageService.reset()
      adapter.uploadDocumentToStorageService.onFirstCall().resolves({ statusCode: 200, data: 'v1-url' })
      adapter.uploadDocumentToStorageService.onSecondCall().resolves({ statusCode: 500, msg: 'AccessDenied' })
      const next = sinon.stub()

      await controller.uploadNextVersionDocument(req, makeRes(), next)

      expect(adapter.uploadDocumentToStorageService.calledTwice).to.be.true
      expect(doc.save.called).to.be.false
      expect(next.firstCall.args[0].message).to.equal(STORAGE_WRITE_FAILED_MESSAGE)
      expect(next.firstCall.args[0].message).to.not.include('AccessDenied')
    })

    it('should throw NotFoundError when document not found', async () => {
      sinon.stub(storageUtils, 'getDocumentInfo').resolves(undefined)

      const req = makeReq({
        body: { fileBuffer: { buffer: Buffer.from('x'), originalname: 'f.pdf', size: 1, mimetype: 'application/pdf' } },
      })
      const res = makeRes()
      const next = sinon.stub()

      await controller.uploadNextVersionDocument(req, res, next)
      expect(next.calledOnce).to.be.true
    })

    it('should throw BadRequestError for non-versioned documents', async () => {
      const doc = makeDocument({ isVersionedFile: false })
      sinon.stub(storageUtils, 'getDocumentInfo').resolves({ document: doc })
      sinon.stub(DocumentModel, 'findOne').resolves(doc)

      const req = makeReq({
        body: { fileBuffer: { buffer: Buffer.from('x'), originalname: 'f.pdf', size: 1, mimetype: 'application/pdf' } },
      })
      const res = makeRes()
      const next = sinon.stub()

      await controller.uploadNextVersionDocument(req, res, next)
      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0].message).to.include('cannot be versioned')
    })

    it('should throw BadRequestError on extension mismatch', async () => {
      const doc = makeDocument({ extension: '.pdf' })
      sinon.stub(storageUtils, 'getDocumentInfo').resolves({ document: doc })
      sinon.stub(DocumentModel, 'findOne').resolves(doc)
      sinon.stub(storageUtils, 'normalizeExtension')
        .onFirstCall().returns('.pdf')
        .onSecondCall().returns('.docx')

      const req = makeReq({
        body: { fileBuffer: { buffer: Buffer.from('x'), originalname: 'f.docx', size: 1, mimetype: 'application/msword' } },
      })
      const res = makeRes()
      const next = sinon.stub()

      await controller.uploadNextVersionDocument(req, res, next)
      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0].message).to.include('does not match')
    })

    it('should handle existing version history with changed document', async () => {
      const doc = makeDocument({
        versionHistory: [{ version: 0, s3: { url: 'v0-url' } }],
        storageVendor: StorageVendor.S3,
      })
      sinon.stub(storageUtils, 'getDocumentInfo').resolves({ document: doc })
      sinon.stub(DocumentModel, 'findOne').resolves(doc)
      sinon.stub(storageUtils, 'getDocumentRootPath').returns('org/path/doc')
      sinon.stub(storageUtils, 'normalizeExtension').returns('.pdf')
      sinon.stub(storageUtils, 'getVersionFilePath').returns('org/path/doc/versions/v1.pdf')
      sinon.stub(storageUtils, 'getCurrentFilePath').returns('org/path/doc/current/report.pdf')
      sinon.stub(controller, 'compareDocuments').resolves(false)
      sinon.stub(controller, 'cloneDocument').resolves({ statusCode: 200, data: 'v1-url' })

      const req = makeReq({
        body: {
          fileBuffer: { buffer: Buffer.from('new'), originalname: 'report.pdf', size: 600, mimetype: 'application/pdf' },
          currentVersionNote: 'save current',
          nextVersionNote: 'new version',
        },
      })
      const res = makeRes()
      const next = sinon.stub()

      await controller.uploadNextVersionDocument(req, res, next)
      expect(res.statusCode).to.equal(HTTP_STATUS.OK)
    })

    it('should handle existing version history with unchanged document', async () => {
      const doc = makeDocument({
        versionHistory: [{ version: 0, s3: { url: 'v0-url' } }],
        storageVendor: StorageVendor.S3,
      })
      sinon.stub(storageUtils, 'getDocumentInfo').resolves({ document: doc })
      sinon.stub(DocumentModel, 'findOne').resolves(doc)
      sinon.stub(storageUtils, 'getDocumentRootPath').returns('org/path/doc')
      sinon.stub(storageUtils, 'normalizeExtension').returns('.pdf')
      sinon.stub(storageUtils, 'getVersionFilePath').returns('org/path/doc/versions/v1.pdf')
      sinon.stub(storageUtils, 'getCurrentFilePath').returns('org/path/doc/current/report.pdf')
      sinon.stub(controller, 'compareDocuments').resolves(true)

      const req = makeReq({
        body: {
          fileBuffer: { buffer: Buffer.from('new'), originalname: 'report.pdf', size: 600, mimetype: 'application/pdf' },
        },
      })
      const res = makeRes()
      const next = sinon.stub()

      await controller.uploadNextVersionDocument(req, res, next)
      expect(res.statusCode).to.equal(HTTP_STATUS.OK)
    })

    it('should throw when version upload fails', async () => {
      const doc = makeDocument({ versionHistory: [], storageVendor: StorageVendor.S3 })
      sinon.stub(storageUtils, 'getDocumentInfo').resolves({ document: doc })
      sinon.stub(DocumentModel, 'findOne').resolves(doc)
      sinon.stub(storageUtils, 'getDocumentRootPath').returns('org/path/doc')
      sinon.stub(storageUtils, 'normalizeExtension').returns('.pdf')
      sinon.stub(storageUtils, 'getVersionFilePath').returns('path')
      sinon.stub(storageUtils, 'getCurrentFilePath').returns('path')
      mockKvs.get.resolves(JSON.stringify({ storageType: 's3' }))
      sinon.stub(controller, 'cloneDocument').resolves({ statusCode: 200, data: 'v0-url' })
      adapter.uploadDocumentToStorageService
        .onFirstCall().resolves({ statusCode: 500, msg: 'version upload fail' })
        .onSecondCall().resolves({ statusCode: 200, data: 'ok' })

      const req = makeReq({
        body: { fileBuffer: { buffer: Buffer.from('x'), originalname: 'f.pdf', size: 1, mimetype: 'application/pdf' } },
      })
      const res = makeRes()
      const next = sinon.stub()

      await controller.uploadNextVersionDocument(req, res, next)
      expect(next.calledOnce).to.be.true
    })

    it('should throw when current upload fails', async () => {
      const doc = makeDocument({ versionHistory: [], storageVendor: StorageVendor.S3 })
      sinon.stub(storageUtils, 'getDocumentInfo').resolves({ document: doc })
      sinon.stub(DocumentModel, 'findOne').resolves(doc)
      sinon.stub(storageUtils, 'getDocumentRootPath').returns('org/path/doc')
      sinon.stub(storageUtils, 'normalizeExtension').returns('.pdf')
      sinon.stub(storageUtils, 'getVersionFilePath').returns('path')
      sinon.stub(storageUtils, 'getCurrentFilePath').returns('path')
      mockKvs.get.resolves(JSON.stringify({ storageType: 's3' }))
      sinon.stub(controller, 'cloneDocument').resolves({ statusCode: 200, data: 'v0-url' })
      adapter.uploadDocumentToStorageService
        .onFirstCall().resolves({ statusCode: 200, data: 'version-ok' })
        .onSecondCall().resolves({ statusCode: 500, msg: 'current upload fail' })

      const req = makeReq({
        body: { fileBuffer: { buffer: Buffer.from('x'), originalname: 'f.pdf', size: 1, mimetype: 'application/pdf' } },
      })
      const res = makeRes()
      const next = sinon.stub()

      await controller.uploadNextVersionDocument(req, res, next)
      expect(next.calledOnce).to.be.true
    })

    it('should set document.azureBlob for AzureBlob vendor', async () => {
      const doc = makeDocument({ versionHistory: [], storageVendor: StorageVendor.AzureBlob })
      sinon.stub(storageUtils, 'getDocumentInfo').resolves({ document: doc })
      sinon.stub(DocumentModel, 'findOne').resolves(doc)
      sinon.stub(storageUtils, 'getDocumentRootPath').returns('org/path/doc')
      sinon.stub(storageUtils, 'normalizeExtension').returns('.pdf')
      sinon.stub(storageUtils, 'getVersionFilePath').returns('path')
      sinon.stub(storageUtils, 'getCurrentFilePath').returns('path')
      mockKvs.get.resolves(JSON.stringify({ storageType: 'azureBlob' }))
      sinon.stub(controller, 'cloneDocument').resolves({ statusCode: 200, data: 'v0-url' })

      const req = makeReq({
        body: { fileBuffer: { buffer: Buffer.from('x'), originalname: 'f.pdf', size: 1, mimetype: 'application/pdf' } },
      })
      const res = makeRes()
      const next = sinon.stub()

      await controller.uploadNextVersionDocument(req, res, next)
      expect(res.statusCode).to.equal(HTTP_STATUS.OK)
      expect(doc.azureBlob).to.exist
    })

    it('should throw when initial v0 clone fails', async () => {
      const doc = makeDocument({ versionHistory: [], storageVendor: StorageVendor.S3 })
      sinon.stub(storageUtils, 'getDocumentInfo').resolves({ document: doc })
      sinon.stub(DocumentModel, 'findOne').resolves(doc)
      sinon.stub(storageUtils, 'getDocumentRootPath').returns('org/path/doc')
      sinon.stub(storageUtils, 'normalizeExtension').returns('.pdf')
      sinon.stub(storageUtils, 'getVersionFilePath').returns('path')
      mockKvs.get.resolves(JSON.stringify({ storageType: 's3' }))
      sinon.stub(controller, 'cloneDocument').resolves({ statusCode: 500, data: 'fail' })

      const req = makeReq({
        body: { fileBuffer: { buffer: Buffer.from('x'), originalname: 'f.pdf', size: 1, mimetype: 'application/pdf' } },
      })
      const res = makeRes()
      const next = sinon.stub()

      await controller.uploadNextVersionDocument(req, res, next)
      expect(next.calledOnce).to.be.true
    })

    it('should throw when buffer fetch for v0 fails', async () => {
      const doc = makeDocument({ versionHistory: [], storageVendor: StorageVendor.S3 })
      sinon.stub(storageUtils, 'getDocumentInfo').resolves({ document: doc })
      sinon.stub(DocumentModel, 'findOne').resolves(doc)
      sinon.stub(storageUtils, 'getDocumentRootPath').returns('org/path/doc')
      sinon.stub(storageUtils, 'normalizeExtension').returns('.pdf')
      sinon.stub(storageUtils, 'getVersionFilePath').returns('path')
      mockKvs.get.resolves(JSON.stringify({ storageType: 's3' }))
      adapter.getBufferFromStorageService.resolves({ statusCode: 500, msg: 'buffer fail' })

      const req = makeReq({
        body: { fileBuffer: { buffer: Buffer.from('x'), originalname: 'f.pdf', size: 1, mimetype: 'application/pdf' } },
      })
      const res = makeRes()
      const next = sinon.stub()

      await controller.uploadNextVersionDocument(req, res, next)
      expect(next.calledOnce).to.be.true
    })
  })

  // ── rollBackToPreviousVersion ───────────────────────────────────────
  describe('rollBackToPreviousVersion', () => {
    it('should rollback to a specified version', async () => {
      const doc = makeDocument({
        isVersionedFile: true,
        versionHistory: [
          { version: 0, s3: { url: 'v0' }, size: 100 },
          { version: 1, s3: { url: 'v1' }, size: 200 },
          { version: 2, s3: { url: 'v2' }, size: 300 },
        ],
        storageVendor: StorageVendor.S3,
      })
      sinon.stub(storageUtils, 'getDocumentInfo').resolves({ document: doc })
      sinon.stub(DocumentModel, 'findOne').resolves(doc)
      sinon.stub(storageUtils, 'getDocumentRootPath').returns('org/path/doc')
      sinon.stub(storageUtils, 'normalizeExtension').returns('.pdf')
      sinon.stub(storageUtils, 'getCurrentFilePath').returns('current/path')
      sinon.stub(storageUtils, 'getVersionFilePath').returns('version/path')
      sinon.stub(storageUtils, 'isValidStorageVendor').returns(true)
      sinon.stub(controller, 'cloneDocument').resolves({ statusCode: 200, data: 'rolled-url' })

      const req = makeReq({
        body: { version: 0, note: 'rollback to v0' },
        query: {},
      })
      const res = makeRes()
      const next = sinon.stub()

      await controller.rollBackToPreviousVersion(req, res, next)
      expect(res.statusCode).to.equal(HTTP_STATUS.OK)
      expect(doc.save.calledOnce).to.be.true
    })

    it('should refuse a malformed user id with 400 before cloning anything', async () => {
      const doc = makeDocument({
        isVersionedFile: true,
        versionHistory: [
          { version: 0, s3: { url: 'v0' }, size: 100 },
          { version: 1, s3: { url: 'v1' }, size: 200 },
        ],
        storageVendor: StorageVendor.S3,
      })
      sinon.stub(storageUtils, 'getDocumentInfo').resolves({ document: doc })
      sinon.stub(DocumentModel, 'findOne').resolves(doc)
      sinon.stub(storageUtils, 'getDocumentRootPath').returns('org/path/doc')
      sinon.stub(storageUtils, 'normalizeExtension').returns('.pdf')
      sinon.stub(storageUtils, 'getCurrentFilePath').returns('current/path')
      sinon.stub(storageUtils, 'getVersionFilePath').returns('version/path')
      sinon.stub(storageUtils, 'isValidStorageVendor').returns(true)
      const clone = sinon.stub(controller, 'cloneDocument').resolves({ statusCode: 200, data: 'rolled-url' })
      const req = makeReq({ userId: 'not-a-user-id', body: { version: 0, note: 'rollback to v0' }, query: {} })
      const next = sinon.stub()

      await controller.rollBackToPreviousVersion(req, makeRes(), next)

      expect(clone.called).to.be.false
      expect(doc.save.called).to.be.false
      expect(next.firstCall.args[0].statusCode).to.equal(HTTP_STATUS.BAD_REQUEST)
      expect(next.firstCall.args[0].message).to.contain("The user id in the storage token isn't valid")
    })

    it('refuses an invalid storage vendor BEFORE any byte is written (changed bytes must not sit behind an unchanged row)', async () => {
      const doc = makeDocument({
        isVersionedFile: true,
        versionHistory: [
          { version: 0, s3: { url: 'v0' }, size: 100 },
          { version: 1, s3: { url: 'v1' }, size: 200 },
        ],
        storageVendor: 'not-a-vendor',
      })
      sinon.stub(storageUtils, 'getDocumentInfo').resolves({ document: doc })
      sinon.stub(DocumentModel, 'findOne').resolves(doc)
      sinon.stub(storageUtils, 'getDocumentRootPath').returns('org/path/doc')
      sinon.stub(storageUtils, 'normalizeExtension').returns('.pdf')
      sinon.stub(storageUtils, 'getCurrentFilePath').returns('current/path')
      sinon.stub(storageUtils, 'getVersionFilePath').returns('version/path')
      const clone = sinon.stub(controller, 'cloneDocument').resolves({ statusCode: 200, data: 'rolled-url' })
      const next = sinon.stub()

      await controller.rollBackToPreviousVersion(makeReq({ body: { version: 0, note: 'n' }, query: {} }), makeRes(), next)

      expect(clone.called, 'no clone ran').to.be.false
      expect(next.firstCall.args[0].statusCode).to.equal(HTTP_STATUS.BAD_REQUEST)
    })

    it('should throw NotFoundError when document not found', async () => {
      sinon.stub(storageUtils, 'getDocumentInfo').resolves(undefined)

      const req = makeReq({ body: { version: 0, note: 'test' }, query: {} })
      const res = makeRes()
      const next = sinon.stub()

      await controller.rollBackToPreviousVersion(req, res, next)
      expect(next.calledOnce).to.be.true
    })

    it('should throw BadRequestError for non-versioned document', async () => {
      const doc = makeDocument({ isVersionedFile: false })
      sinon.stub(storageUtils, 'getDocumentInfo').resolves({ document: doc })
      sinon.stub(DocumentModel, 'findOne').resolves(doc)

      const req = makeReq({ body: { version: 0, note: 'test' }, query: {} })
      const res = makeRes()
      const next = sinon.stub()

      await controller.rollBackToPreviousVersion(req, res, next)
      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0].message).to.include('non-versioned')
    })

    it('should throw BadRequestError when version is null/undefined', async () => {
      const doc = makeDocument({ isVersionedFile: true, versionHistory: [{ version: 0 }] })
      sinon.stub(storageUtils, 'getDocumentInfo').resolves({ document: doc })
      sinon.stub(DocumentModel, 'findOne').resolves(doc)

      const req = makeReq({ body: { note: 'test' }, query: {} })
      const res = makeRes()
      const next = sinon.stub()

      await controller.rollBackToPreviousVersion(req, res, next)
      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0].message).to.include('version is required')
    })

    it('should throw BadRequestError when rolling back to latest version', async () => {
      const doc = makeDocument({
        isVersionedFile: true,
        versionHistory: [{ version: 0 }, { version: 1 }],
      })
      sinon.stub(storageUtils, 'getDocumentInfo').resolves({ document: doc })
      sinon.stub(DocumentModel, 'findOne').resolves(doc)

      const req = makeReq({ body: { version: 1, note: 'test' }, query: {} })
      const res = makeRes()
      const next = sinon.stub()

      await controller.rollBackToPreviousVersion(req, res, next)
      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0].message).to.include('Cannot rollback')
    })

    it('should throw when buffer fetch fails during rollback', async () => {
      const doc = makeDocument({
        isVersionedFile: true,
        versionHistory: [{ version: 0 }, { version: 1 }],
      })
      sinon.stub(storageUtils, 'getDocumentInfo').resolves({ document: doc })
      sinon.stub(DocumentModel, 'findOne').resolves(doc)
      sinon.stub(storageUtils, 'getDocumentRootPath').returns('path')
      sinon.stub(storageUtils, 'normalizeExtension').returns('.pdf')
      adapter.getBufferFromStorageService.resolves({ statusCode: 500, msg: 'fail' })

      const req = makeReq({ body: { version: 0, note: 'test' }, query: {} })
      const res = makeRes()
      const next = sinon.stub()

      await controller.rollBackToPreviousVersion(req, res, next)
      expect(next.calledOnce).to.be.true
    })

    it('should throw when clone for current file returns undefined', async () => {
      const doc = makeDocument({
        isVersionedFile: true,
        versionHistory: [{ version: 0 }, { version: 1 }],
        storageVendor: StorageVendor.S3,
      })
      sinon.stub(storageUtils, 'getDocumentInfo').resolves({ document: doc })
      sinon.stub(DocumentModel, 'findOne').resolves(doc)
      sinon.stub(storageUtils, 'getDocumentRootPath').returns('path')
      sinon.stub(storageUtils, 'normalizeExtension').returns('.pdf')
      sinon.stub(storageUtils, 'getCurrentFilePath').returns('current')
      sinon.stub(controller, 'cloneDocument').resolves(undefined)

      const req = makeReq({ body: { version: 0, note: 'test' }, query: {} })
      const res = makeRes()
      const next = sinon.stub()

      await controller.rollBackToPreviousVersion(req, res, next)
      expect(next.calledOnce).to.be.true
    })

    it('should throw when clone for version file returns undefined', async () => {
      const doc = makeDocument({
        isVersionedFile: true,
        versionHistory: [{ version: 0 }, { version: 1 }],
        storageVendor: StorageVendor.S3,
      })
      sinon.stub(storageUtils, 'getDocumentInfo').resolves({ document: doc })
      sinon.stub(DocumentModel, 'findOne').resolves(doc)
      sinon.stub(storageUtils, 'getDocumentRootPath').returns('path')
      sinon.stub(storageUtils, 'normalizeExtension').returns('.pdf')
      sinon.stub(storageUtils, 'getCurrentFilePath').returns('current')
      sinon.stub(storageUtils, 'getVersionFilePath').returns('version')
      const cloneStub = sinon.stub(controller, 'cloneDocument')
      cloneStub.onFirstCall().resolves({ statusCode: 200, data: 'ok' })
      cloneStub.onSecondCall().resolves(undefined)

      const req = makeReq({ body: { version: 0, note: 'test' }, query: {} })
      const res = makeRes()
      const next = sinon.stub()

      await controller.rollBackToPreviousVersion(req, res, next)
      expect(next.calledOnce).to.be.true
    })

    it('should throw BadRequestError for invalid storage vendor', async () => {
      const doc = makeDocument({
        isVersionedFile: true,
        versionHistory: [{ version: 0 }, { version: 1 }],
        storageVendor: 'invalid' as any,
      })
      sinon.stub(storageUtils, 'getDocumentInfo').resolves({ document: doc })
      sinon.stub(DocumentModel, 'findOne').resolves(doc)
      sinon.stub(storageUtils, 'getDocumentRootPath').returns('path')
      sinon.stub(storageUtils, 'normalizeExtension').returns('.pdf')
      sinon.stub(storageUtils, 'getCurrentFilePath').returns('current')
      sinon.stub(storageUtils, 'getVersionFilePath').returns('version')
      sinon.stub(storageUtils, 'isValidStorageVendor').returns(false)
      sinon.stub(controller, 'cloneDocument').resolves({ statusCode: 200, data: 'ok' })

      const req = makeReq({ body: { version: 0, note: 'test' }, query: {} })
      const res = makeRes()
      const next = sinon.stub()

      await controller.rollBackToPreviousVersion(req, res, next)
      expect(next.calledOnce).to.be.true
    })

    it('should use version from query when body does not have it', async () => {
      const doc = makeDocument({
        isVersionedFile: true,
        versionHistory: [
          { version: 0, s3: { url: 'v0' }, size: 100 },
          { version: 1, s3: { url: 'v1' }, size: 200 },
          { version: 2, s3: { url: 'v2' }, size: 300 },
        ],
        storageVendor: StorageVendor.S3,
      })
      sinon.stub(storageUtils, 'getDocumentInfo').resolves({ document: doc })
      sinon.stub(DocumentModel, 'findOne').resolves(doc)
      sinon.stub(storageUtils, 'getDocumentRootPath').returns('org/path/doc')
      sinon.stub(storageUtils, 'normalizeExtension').returns('.pdf')
      sinon.stub(storageUtils, 'getCurrentFilePath').returns('current/path')
      sinon.stub(storageUtils, 'getVersionFilePath').returns('version/path')
      sinon.stub(storageUtils, 'isValidStorageVendor').returns(true)
      sinon.stub(controller, 'cloneDocument').resolves({ statusCode: 200, data: 'rolled-url' })

      const req = makeReq({
        body: { note: 'rollback' },
        query: { version: 0 },
      })
      const res = makeRes()
      const next = sinon.stub()

      await controller.rollBackToPreviousVersion(req, res, next)
      expect(res.statusCode).to.equal(HTTP_STATUS.OK)
    })
  })

  // ── uploadDirectDocument ────────────────────────────────────────────
  describe('uploadDirectDocument', () => {
    it('should generate presigned URL and update S3 document', async () => {
      const doc = makeDocument({ storageVendor: StorageVendor.S3, documentPath: 'org/PipesHub/docs' })
      sinon.stub(DocumentModel, 'findOne').resolves(doc)
      sinon.stub(storageUtils, 'normalizeExtension').returns('.pdf')
      sinon.stub(storageUtils, 'getCurrentFilePath').returns('upload/path')
      sinon.stub(storageUtils, 'isValidStorageVendor').returns(true)
      sinon.stub(storageUtils, 'getBaseUrl').returns('https://base.url')

      const req = makeReq({ params: { documentId: doc._id.toString() } })
      const res = makeRes()
      const next = sinon.stub()

      await controller.uploadDirectDocument(req as any, res, next)
      expect(res.statusCode).to.equal(HTTP_STATUS.OK)
      expect(res.body).to.have.property('signedUrl')
      expect(res.body).to.have.property('documentId')
      expect(doc.s3?.url).to.equal('https://base.url')
    })

    it('should handle AzureBlob storage vendor', async () => {
      const doc = makeDocument({ storageVendor: StorageVendor.AzureBlob, documentPath: 'org/PipesHub/docs' })
      sinon.stub(DocumentModel, 'findOne').resolves(doc)
      sinon.stub(storageUtils, 'normalizeExtension').returns('.pdf')
      sinon.stub(storageUtils, 'getCurrentFilePath').returns('upload/path')
      sinon.stub(storageUtils, 'isValidStorageVendor').returns(true)
      sinon.stub(storageUtils, 'getBaseUrl').returns('https://azure.url')

      const req = makeReq({ params: { documentId: doc._id.toString() } })
      const res = makeRes()
      const next = sinon.stub()

      await controller.uploadDirectDocument(req as any, res, next)
      expect(doc.azureBlob?.url).to.equal('https://azure.url')
    })

    it('should throw NotFoundError when document not found', async () => {
      sinon.stub(DocumentModel, 'findOne').resolves(null)

      const req = makeReq({ params: { documentId: makeOrgId() } })
      const res = makeRes()
      const next = sinon.stub()

      await controller.uploadDirectDocument(req as any, res, next)
      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0].message).to.include('does not exist')
    })

    it('should throw when presigned URL generation fails', async () => {
      const doc = makeDocument({ storageVendor: StorageVendor.S3, documentPath: 'org/PipesHub/docs' })
      sinon.stub(DocumentModel, 'findOne').resolves(doc)
      sinon.stub(storageUtils, 'normalizeExtension').returns('.pdf')
      sinon.stub(storageUtils, 'getCurrentFilePath').returns('upload/path')
      adapter.generatePresignedUrlForDirectUpload.resolves({ statusCode: 500, data: { url: '' }, msg: 'fail' })

      const req = makeReq({ params: { documentId: doc._id.toString() } })
      const res = makeRes()
      const next = sinon.stub()

      await controller.uploadDirectDocument(req as any, res, next)
      expect(next.calledOnce).to.be.true
      // The thrown error carries the status; the controller writes no line of its own.
      expect(next.firstCall.args[0].metadata).to.include({ statusCode: 500 })
      expect(mockLogger.error.called).to.be.false
    })

    it('a document store that cannot record the link is a 503 whose cause is the store\'s error, with no line of its own', async () => {
      const doc = makeDocument({ storageVendor: StorageVendor.S3, documentPath: 'org/PipesHub/docs' })
      sinon.stub(DocumentModel, 'findOne').resolves(doc)
      sinon.stub(storageUtils, 'normalizeExtension').returns('.pdf')
      sinon.stub(storageUtils, 'getCurrentFilePath').returns('upload/path')
      sinon.stub(storageUtils, 'isValidStorageVendor').returns(true)
      sinon.stub(storageUtils, 'getBaseUrl').returns('https://base.url')
      const down = new Error('document store down')
      const base = inertWriteState()
      setDocumentRepository(
        new Proxy(base, { get: (t, prop, r) => (prop === 'bumpSeq' ? () => Promise.reject(down) : Reflect.get(t, prop, r)) }),
      )
      const next = sinon.stub()

      await controller.uploadDirectDocument(makeReq({ params: { documentId: doc._id.toString() } }) as any, makeRes(), next)

      expect(next.firstCall.args[0]).to.be.instanceOf(ServiceUnavailableError)
      expect(next.firstCall.args[0].cause).to.equal(down)
      expect(mockLogger.error.called).to.be.false
    })

    it('should throw when presigned URL is empty', async () => {
      const doc = makeDocument({ storageVendor: StorageVendor.S3, documentPath: 'org/PipesHub/docs' })
      sinon.stub(DocumentModel, 'findOne').resolves(doc)
      sinon.stub(storageUtils, 'normalizeExtension').returns('.pdf')
      sinon.stub(storageUtils, 'getCurrentFilePath').returns('upload/path')
      adapter.generatePresignedUrlForDirectUpload.resolves({ statusCode: 200, data: { url: '' } })

      const req = makeReq({ params: { documentId: doc._id.toString() } })
      const res = makeRes()
      const next = sinon.stub()

      await controller.uploadDirectDocument(req as any, res, next)
      expect(next.calledOnce).to.be.true
    })

    it('should throw BadRequestError for invalid storage vendor', async () => {
      const doc = makeDocument({ storageVendor: 'invalid' as any, documentPath: 'org/PipesHub/docs' })
      sinon.stub(DocumentModel, 'findOne').resolves(doc)
      sinon.stub(storageUtils, 'normalizeExtension').returns('.pdf')
      sinon.stub(storageUtils, 'getCurrentFilePath').returns('upload/path')
      sinon.stub(storageUtils, 'isValidStorageVendor').returns(false)

      const req = makeReq({ params: { documentId: doc._id.toString() } })
      const res = makeRes()
      const next = sinon.stub()

      await controller.uploadDirectDocument(req as any, res, next)
      expect(next.calledOnce).to.be.true
    })

    it('should append documentId to path when path does not end with it', async () => {
      const docId = new mongoose.Types.ObjectId()
      const doc = makeDocument({
        _id: docId,
        storageVendor: StorageVendor.S3,
        documentPath: 'org/PipesHub/docs',
      })
      sinon.stub(DocumentModel, 'findOne').resolves(doc)
      sinon.stub(storageUtils, 'normalizeExtension').returns('.pdf')
      const getCurrentStub = sinon.stub(storageUtils, 'getCurrentFilePath').returns('upload/path')
      sinon.stub(storageUtils, 'isValidStorageVendor').returns(true)
      sinon.stub(storageUtils, 'getBaseUrl').returns('https://base.url')

      const req = makeReq({ params: { documentId: docId.toString() } })
      const res = makeRes()
      const next = sinon.stub()

      await controller.uploadDirectDocument(req as any, res, next)
      const basePath = getCurrentStub.firstCall.args[0]
      expect(basePath).to.include(docId.toString())
    })
  })

  // ── documentDiffChecker ─────────────────────────────────────────────
  describe('documentDiffChecker', () => {
    it('should return mutationCount > 1 for non-versioned files', async () => {
      const doc = makeDocument({ isVersionedFile: false, mutationCount: 3, versionHistory: [] })
      sinon.stub(storageUtils, 'getDocumentInfo').resolves({ document: doc })
      sinon.stub(storageUtils, 'extractOrgId').returns(makeOrgId())

      const req = makeReq()
      const res = makeRes()
      const next = sinon.stub()

      await controller.documentDiffChecker(req, res, next)
      expect(res.statusCode).to.equal(HTTP_STATUS.OK)
      expect(res.body).to.be.true
    })

    it('should return false for non-versioned file with mutationCount=1', async () => {
      const doc = makeDocument({ isVersionedFile: false, mutationCount: 1, versionHistory: [] })
      sinon.stub(storageUtils, 'getDocumentInfo').resolves({ document: doc })
      sinon.stub(storageUtils, 'extractOrgId').returns(makeOrgId())

      const req = makeReq()
      const res = makeRes()
      const next = sinon.stub()

      await controller.documentDiffChecker(req, res, next)
      expect(res.statusCode).to.equal(HTTP_STATUS.OK)
      expect(res.body).to.be.false
    })

    it('should compare documents for versioned files', async () => {
      const doc = makeDocument({
        isVersionedFile: true,
        versionHistory: [{ version: 0 }],
      })
      sinon.stub(storageUtils, 'getDocumentInfo').resolves({ document: doc })
      sinon.stub(storageUtils, 'extractOrgId').returns(makeOrgId())
      sinon.stub(controller, 'compareDocuments').resolves(false)

      const req = makeReq()
      const res = makeRes()
      const next = sinon.stub()

      await controller.documentDiffChecker(req, res, next)
      expect(res.statusCode).to.equal(HTTP_STATUS.OK)
      expect(res.body).to.be.true
    })

    it('should return false when documents are identical', async () => {
      const doc = makeDocument({
        isVersionedFile: true,
        versionHistory: [{ version: 0 }],
      })
      sinon.stub(storageUtils, 'getDocumentInfo').resolves({ document: doc })
      sinon.stub(storageUtils, 'extractOrgId').returns(makeOrgId())
      sinon.stub(controller, 'compareDocuments').resolves(true)

      const req = makeReq()
      const res = makeRes()
      const next = sinon.stub()

      await controller.documentDiffChecker(req, res, next)
      expect(res.statusCode).to.equal(HTTP_STATUS.OK)
      expect(res.body).to.be.false
    })

    it('should throw NotFoundError when orgId missing', async () => {
      const req = makeReq()
      delete req.user
      req.tokenPayload = undefined
      const res = makeRes()
      const next = sinon.stub()

      await controller.documentDiffChecker(req, res, next)
      expect(next.calledOnce).to.be.true
    })

    it('should throw NotFoundError when document not found', async () => {
      sinon.stub(storageUtils, 'getDocumentInfo').resolves(undefined)
      sinon.stub(storageUtils, 'extractOrgId').returns(makeOrgId())

      const req = makeReq()
      const res = makeRes()
      const next = sinon.stub()

      await controller.documentDiffChecker(req, res, next)
      expect(next.calledOnce).to.be.true
    })
  })
})

describe('StorageController.moveTree collision handling', () => {
  afterEach(() => sinon.restore())

  it('answers a move onto the same path with nothing moved, without touching storage', async () => {
    // The body arrives trimmed: a computed path ending in a space reaches here equal to its stored twin.
    const logger = { info: sinon.stub(), error: sinon.stub(), warn: sinon.stub(), debug: sinon.stub() }
    const controller = new StorageController({ endpoint: 'http://localhost:3000' } as any, logger as any, {} as any, 'test-secret')
    const find = sinon.stub(DocumentModel, 'find')
    const init = sinon.stub(controller, 'initializeStorageAdapter')
    const res = makeRes()
    const next = sinon.stub()

    await controller.moveTree(
      makeReq({ orgId: makeOrgId(), body: { oldPath: 'records/c1/Team/report', newPath: 'records/c1/Team/report', virtualRecordIds: ['v1'] } }),
      res,
      next,
    )

    expect(next.called).to.be.false
    expect(res.body).to.deep.equal({ moved: 0 })
    expect(find.called).to.be.false
    expect(init.called).to.be.false
  })

  it('moves only the named record\'s documents and never deletes the others at that path', async () => {
    const logger = { info: sinon.stub(), error: sinon.stub(), warn: sinon.stub(), debug: sinon.stub() }
    const controller = new StorageController({ endpoint: 'http://localhost:3000' } as any, logger as any, {} as any)
    const orgId = makeOrgId()
    const oldFullPath = `${orgId}/PipesHub/records/c1/Folder`
    const mine = { _id: new mongoose.Types.ObjectId(), documentPath: oldFullPath, documentName: 'record_v1' }
    const sibling = { _id: new mongoose.Types.ObjectId(), documentPath: oldFullPath, documentName: 'record_v2' }
    const unnamed = { _id: new mongoose.Types.ObjectId(), documentPath: oldFullPath, documentName: 'report' }
    sinon.stub(DocumentModel, 'find').returns({
      select: () => ({ lean: () => Promise.resolve([mine, sibling, unnamed]) }),
    } as any)
    const deleteOne = sinon.stub(DocumentModel, 'deleteOne')
    sinon.stub(controller, 'initializeStorageAdapter').resolves({ deleteTree: sinon.stub() } as any)
    sinon.stub(controller as any, 'getConfiguredStorageType').resolves('local')
    const moveRemote = sinon.stub(controller as any, 'moveTreeRemote').resolves({ failedIds: [] })
    const req = makeReq({
      orgId,
      body: { oldPath: 'records/c1/Folder', newPath: 'records/c1/Renamed', virtualRecordId: 'v1' },
    })
    const res = makeRes()
    const next = sinon.stub()

    await controller.moveTree(req, res, next)

    expect(next.called).to.be.false
    expect(deleteOne.called).to.be.false
    expect(moveRemote.firstCall.args[4]).to.deep.equal([mine].map(withStringId))
    expect(res.body).to.deep.equal({ moved: 1, collision: true })
  })

  it('treats a soft-deleted twin at the exact path as a collision', async () => {
    const logger = { info: sinon.stub(), error: sinon.stub(), warn: sinon.stub(), debug: sinon.stub() }
    const controller = new StorageController({ endpoint: 'http://localhost:3000' } as any, logger as any, {} as any)
    const orgId = makeOrgId()
    const oldFullPath = `${orgId}/PipesHub/records/c1/Invoice`
    const mine = { _id: new mongoose.Types.ObjectId(), documentPath: oldFullPath, documentName: 'record_v1' }
    const attachment = { _id: new mongoose.Types.ObjectId(), documentPath: `${oldFullPath}/a.pdf`, documentName: 'record_a1' }
    const deletedTwin = {
      _id: new mongoose.Types.ObjectId(), documentPath: oldFullPath, documentName: 'record_v2', isDeleted: true,
    }
    sinon.stub(DocumentModel, 'find').returns({
      select: () => ({ lean: () => Promise.resolve([mine, attachment, deletedTwin]) }),
    } as any)
    sinon.stub(controller, 'initializeStorageAdapter').resolves({} as any)
    sinon.stub(controller as any, 'getConfiguredStorageType').resolves('local')
    const moveLocal = sinon.stub(controller as any, 'moveTreeLocal').resolves({ failedIds: [] })
    const moveRemote = sinon.stub(controller as any, 'moveTreeRemote').resolves({ failedIds: [] })
    const res = makeRes()

    await controller.moveTree(
      makeReq({ orgId, body: { oldPath: 'records/c1/Invoice', newPath: 'records/c1/Paid', virtualRecordId: 'v1' } }),
      res,
      sinon.stub(),
    )

    expect(moveLocal.called).to.be.false
    expect(moveRemote.firstCall.args[4]).to.deep.equal([mine, attachment].map(withStringId))
    expect(res.body).to.deep.equal({ moved: 2, collision: true })
  })

  it('rewrites soft-deleted rows too when a local tree rename moves their files', async () => {
    const logger = { info: sinon.stub(), error: sinon.stub(), warn: sinon.stub(), debug: sinon.stub() }
    const controller = new StorageController({ endpoint: 'http://localhost:3000' } as any, logger as any, {} as any)
    const orgId = makeOrgId()
    const oldFullPath = `${orgId}/PipesHub/records/c1/Folder`
    const live = { _id: new mongoose.Types.ObjectId(), documentPath: `${oldFullPath}/a`, documentName: 'record_v1' }
    const softDeleted = {
      _id: new mongoose.Types.ObjectId(), documentPath: `${oldFullPath}/b`, documentName: 'record_v2', isDeleted: true,
    }
    sinon.stub(DocumentModel, 'find').returns({
      select: () => ({ lean: () => Promise.resolve([live, softDeleted]) }),
    } as any)
    sinon.stub(controller, 'initializeStorageAdapter').resolves({} as any)
    sinon.stub(controller as any, 'getConfiguredStorageType').resolves('local')
    const moveLocal = sinon.stub(controller as any, 'moveTreeLocal').resolves({ failedIds: [] })
    const req = makeReq({ orgId, body: { oldPath: 'records/c1/Folder', newPath: 'records/c1/Renamed' } })
    const res = makeRes()
    const next = sinon.stub()

    await controller.moveTree(req, res, next)

    expect(next.called).to.be.false
    expect(moveLocal.firstCall.args[3]).to.deep.equal([live, softDeleted].map(withStringId))
    expect(res.body).to.deep.equal({ moved: 1 })
  })

  describe('folder moves (virtualRecordIds)', () => {
    // Folders "a/b" and "a_b" sanitize to the same "a_b" prefix; moving one
    // must leave the other's content where its graph path says it is.
    const setup = (docs: Array<Record<string, unknown>>) => {
      const logger = { info: sinon.stub(), error: sinon.stub(), warn: sinon.stub(), debug: sinon.stub() }
      const controller = new StorageController({ endpoint: 'http://localhost:3000' } as any, logger as any, {} as any)
      sinon.stub(DocumentModel, 'find').returns({
        select: () => ({ lean: () => Promise.resolve(docs) }),
      } as any)
      sinon.stub(controller, 'initializeStorageAdapter').resolves({} as any)
      sinon.stub(controller as any, 'getConfiguredStorageType').resolves('local')
      return {
        controller,
        moveRemote: sinon.stub(controller as any, 'moveTreeRemote').resolves({ failedIds: [] }),
        moveLocal: sinon.stub(controller as any, 'moveTreeLocal').resolves({ failedIds: [] }),
      }
    }

    it('moves only the listed vrids when another folder\'s content shares the prefix', async () => {
      const orgId = makeOrgId()
      const base = `${orgId}/PipesHub/records/kb/a_b`
      const ownRecord = { _id: new mongoose.Types.ObjectId(), documentPath: `${base}/slash-file`, documentName: 'record_v1' }
      const ownMeta = { _id: new mongoose.Types.ObjectId(), documentPath: `${base}/slash-file`, documentName: 'metadata_v1' }
      const sibling = { _id: new mongoose.Types.ObjectId(), documentPath: `${base}/under-file`, documentName: 'record_v2' }
      const { controller, moveRemote, moveLocal } = setup([ownRecord, ownMeta, sibling])
      const res = makeRes()
      const next = sinon.stub()

      await controller.moveTree(
        makeReq({ orgId, body: { oldPath: 'records/kb/a_b', newPath: 'records/kb/HR/a_b', virtualRecordIds: ['v1'] } }),
        res,
        next,
      )

      expect(next.called).to.be.false
      expect(moveLocal.called).to.be.false
      expect(moveRemote.firstCall.args[4]).to.deep.equal([ownRecord, ownMeta].map(withStringId))
      expect(res.body).to.deep.equal({ moved: 2, collision: true })
    })

    it('keeps the whole-tree move when every document belongs to the folder', async () => {
      const orgId = makeOrgId()
      const base = `${orgId}/PipesHub/records/kb/Folder`
      const doc = { _id: new mongoose.Types.ObjectId(), documentPath: `${base}/file`, documentName: 'record_v1' }
      const { controller, moveRemote, moveLocal } = setup([doc])
      const res = makeRes()

      await controller.moveTree(
        makeReq({ orgId, body: { oldPath: 'records/kb/Folder', newPath: 'records/kb/Moved', virtualRecordIds: ['v1'] } }),
        res,
        sinon.stub<unknown[]>(),
      )

      expect(moveRemote.called).to.be.false
      expect(moveLocal.calledOnce).to.be.true
      expect(res.body).to.deep.equal({ moved: 1, collision: false })
    })

    it('leaves a same-named folder\'s children in place when a childless record is moved', async () => {
      // Doc "Reports" (v1, no children) next to folder "Reports": the
      // folder's child is stored beneath the Doc's path.
      const orgId = makeOrgId()
      const base = `${orgId}/PipesHub/records/c1/Reports`
      const docRecord = { _id: new mongoose.Types.ObjectId(), documentPath: base, documentName: 'record_v1' }
      const docMeta = { _id: new mongoose.Types.ObjectId(), documentPath: base, documentName: 'metadata_v1' }
      const folderChild = { _id: new mongoose.Types.ObjectId(), documentPath: `${base}/plan.txt`, documentName: 'record_c1' }
      const { controller, moveRemote, moveLocal } = setup([docRecord, docMeta, folderChild])
      const res = makeRes()

      await controller.moveTree(
        makeReq({ orgId, body: { oldPath: 'records/c1/Reports', newPath: 'records/c1/Q3', virtualRecordIds: ['v1'] } }),
        res,
        sinon.stub(),
      )

      expect(moveLocal.called).to.be.false
      expect(moveRemote.firstCall.args[4]).to.deep.equal([docRecord, docMeta].map(withStringId))
      expect(res.body).to.deep.equal({ moved: 2, collision: true })
    })

    it('does not rename the directory over a soft-deleted twin\'s files', async () => {
      const orgId = makeOrgId()
      const base = `${orgId}/PipesHub/records/kb/Folder`
      const own = { _id: new mongoose.Types.ObjectId(), documentPath: `${base}/f`, documentName: 'record_v1' }
      const deletedTwin = {
        _id: new mongoose.Types.ObjectId(), documentPath: `${base}/g`, documentName: 'record_v9', isDeleted: true,
      }
      const { controller, moveRemote, moveLocal } = setup([own, deletedTwin])
      const res = makeRes()

      await controller.moveTree(
        makeReq({ orgId, body: { oldPath: 'records/kb/Folder', newPath: 'records/kb/Moved', virtualRecordIds: ['v1'] } }),
        res,
        sinon.stub(),
      )

      expect(moveLocal.called).to.be.false
      expect(moveRemote.firstCall.args[4]).to.deep.equal([withStringId(own)])
      expect(res.body).to.deep.equal({ moved: 1, collision: true })
    })

    it('still renames the whole directory when its soft-deleted rows are its own', async () => {
      const orgId = makeOrgId()
      const base = `${orgId}/PipesHub/records/kb/Folder`
      const own = { _id: new mongoose.Types.ObjectId(), documentPath: `${base}/f`, documentName: 'record_v1' }
      const ownDeleted = {
        _id: new mongoose.Types.ObjectId(), documentPath: `${base}/old`, documentName: 'record_v2', isDeleted: true,
      }
      const { controller, moveRemote, moveLocal } = setup([own, ownDeleted])
      const res = makeRes()

      await controller.moveTree(
        makeReq({ orgId, body: { oldPath: 'records/kb/Folder', newPath: 'records/kb/Moved', virtualRecordIds: ['v1', 'v2'] } }),
        res,
        sinon.stub(),
      )

      expect(moveRemote.called).to.be.false
      expect(moveLocal.firstCall.args[3]).to.deep.equal([own, ownDeleted].map(withStringId))
      expect(res.body).to.deep.equal({ moved: 1, collision: false })
    })

    it('moves nothing for an empty folder that shares its prefix with another', async () => {
      const orgId = makeOrgId()
      const sibling = {
        _id: new mongoose.Types.ObjectId(), documentPath: `${orgId}/PipesHub/records/kb/a_b/under-file`, documentName: 'record_v2',
      }
      const { controller, moveRemote, moveLocal } = setup([sibling])
      const res = makeRes()

      await controller.moveTree(
        makeReq({ orgId, body: { oldPath: 'records/kb/a_b', newPath: 'records/kb/HR/a_b', virtualRecordIds: [] } }),
        res,
        sinon.stub<unknown[]>(),
      )

      expect(moveRemote.called).to.be.false
      expect(moveLocal.called).to.be.false
      expect(res.body).to.deep.equal({ moved: 0, collision: true })
    })
  })

  it('scopes the tree lookup by orgId, not just the path prefix', async () => {
    const logger = { info: sinon.stub(), error: sinon.stub(), warn: sinon.stub(), debug: sinon.stub() }
    const controller = new StorageController({ endpoint: 'http://localhost:3000' } as any, logger as any, {} as any, 'test-scoped-secret')
    sinon.stub(controller as any, 'getConfiguredStorageType').resolves('local')
    const orgId = makeOrgId()
    const find = sinon.stub(DocumentModel, 'find').returns({
      select: () => ({ lean: () => Promise.resolve([]) }),
    } as any)

    await controller.moveTree(
      makeReq({ orgId, body: { oldPath: 'records/c1/Folder', newPath: 'records/c1/Renamed' } }),
      makeRes(),
      sinon.stub() as never,
    )

    expect(String(((find.firstCall.args as unknown[])[0] as { orgId?: unknown }).orgId)).to.equal(String(orgId))
  })

  it('allows folder names containing ".." but rejects a ".." segment', async () => {
    const logger = { info: sinon.stub(), error: sinon.stub(), warn: sinon.stub(), debug: sinon.stub() }
    const controller = new StorageController({ endpoint: 'http://localhost:3000' } as any, logger as any, {} as any)
    sinon.stub(controller as any, 'getConfiguredStorageType').resolves('local')
    const orgId = makeOrgId()
    sinon.stub(DocumentModel, 'find').returns({
      select: () => ({ lean: () => Promise.resolve([]) }),
    } as any)

    const okRes = makeRes()
    const okNext = sinon.stub()
    await controller.moveTree(
      makeReq({ orgId, body: { oldPath: 'records/c1/Q1..Q2', newPath: 'records/c1/Notes...Draft' } }),
      okRes,
      okNext,
    )
    expect(okNext.called).to.be.false
    expect(okRes.body).to.deep.equal({ moved: 0 })

    const badNext = sinon.stub()
    await controller.moveTree(
      makeReq({ orgId, body: { oldPath: 'records/c1/../c2', newPath: 'records/c1/x' } }),
      makeRes(),
      badNext,
    )
    expect(badNext.calledOnce).to.be.true
  })
})

describe('StorageController.listVirtualRecordDocuments', () => {
  afterEach(() => sinon.restore())

  it('lists only this org\'s live record_/metadata_ documents, newest first', async () => {
    const logger = { info: sinon.stub(), error: sinon.stub(), warn: sinon.stub(), debug: sinon.stub() }
    const controller = new StorageController({ endpoint: 'http://localhost:3000' } as any, logger as any, {} as any)
    const orgId = makeOrgId()
    const rec = { _id: new mongoose.Types.ObjectId(), documentName: 'record_v1', documentPath: `${orgId}/PipesHub/records/c/a`, createdAt: 2 }
    const sort = sinon.stub().returns({ lean: () => Promise.resolve([rec]) })
    const select = sinon.stub().returns({ sort })
    const find = sinon.stub(DocumentModel, 'find').returns({ select } as any)
    const res = makeRes()
    const next = sinon.stub()

    await controller.listVirtualRecordDocuments(
      makeReq({ orgId, params: { virtualRecordId: 'v1' } }) as any,
      res,
      next,
    )

    expect(next.called).to.be.false
    const filter = find.firstCall.args[0] as any
    expect(String(filter.orgId)).to.equal(String(orgId))
    expect(filter.documentName).to.deep.equal({ $in: ['record_v1', 'metadata_v1'] })
    expect(filter.isDeleted).to.deep.equal({ $ne: true })
    expect(sort.firstCall.args[0]).to.deep.equal({ createdAt: -1, _id: -1 })
    expect(filter.$expr).to.equal(undefined)
    expect(res.body).to.deep.equal({
      documents: [{ _id: String(rec._id), documentName: 'record_v1', documentPath: rec.documentPath, createdAt: 2, retiredAt: null }],
    })
  })
})

describe('StorageController.listFlatRecordDocuments', () => {
  afterEach(() => sinon.restore())

  it('pages this org\'s live documents still filed under records/<vrid>', async () => {
    const logger = { info: sinon.stub(), error: sinon.stub(), warn: sinon.stub(), debug: sinon.stub() }
    const controller = new StorageController({ endpoint: 'http://localhost:3000' } as any, logger as any, {} as any)
    const orgId = makeOrgId()
    const doc = { _id: new mongoose.Types.ObjectId(), documentName: 'record_v1', documentPath: `${orgId}/PipesHub/records/v1` }
    const limit = sinon.stub().returns({ lean: () => Promise.resolve([doc]) })
    const sort = sinon.stub().returns({ limit })
    const find = sinon.stub(DocumentModel, 'find').returns({ select: () => ({ sort }) } as any)
    const after = new mongoose.Types.ObjectId().toString()
    const res = makeRes()

    await controller.listFlatRecordDocuments(makeReq({ orgId, query: { after, limit: '50' } }) as any, res, sinon.stub())

    const filter = find.firstCall.args[0] as any
    expect(String(filter.orgId)).to.equal(String(orgId))
    expect(String(filter._id.$gt)).to.equal(after)
    expect(filter.isDeleted).to.deep.equal({ $ne: true })
    // documentPath must equal "<org>/PipesHub/records/" + the vrid after the name prefix
    expect(JSON.stringify(filter.$or)).to.contain(`${orgId}/PipesHub/records/`)
    expect(filter.$or).to.have.length(2)
    expect(sort.firstCall.args[0]).to.deep.equal({ _id: 1 })
    expect(limit.firstCall.args[0]).to.equal(50)
    expect(res.body.documents[0]).to.deep.include({ documentName: 'record_v1' })
  })
})
