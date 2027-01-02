/// <reference types="mocha" />
import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import mongoose from 'mongoose'
import { StorageController } from '../../../../src/modules/storage/controllers/storage.controller'
import { AuthenticatedServiceRequest } from '../../../../src/libs/middlewares/types'
import { UploadsPageSchema } from '../../../../src/modules/storage/validators/validators'
import { DocumentModel } from '../../../../src/modules/storage/schema/document.schema'
import { inertWriteState } from '../../../support/inert-write-state'
import { setDocumentRepository } from '../../../../src/libs/repositories/document'
import type { DocumentRepository } from '../../../../src/libs/repositories/document'

const oid = () => new mongoose.Types.ObjectId().toString()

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

function useRepo(overrides: Partial<DocumentRepository>): void {
  const base = inertWriteState()
  setDocumentRepository(
    new Proxy(base, {
      get: (t, prop, r) => (prop in overrides ? (overrides as any)[prop] : Reflect.get(t, prop, r)),
    }),
  )
}

const serviceReq = (orgId: string, extra: Record<string, unknown> = {}): AuthenticatedServiceRequest =>
  ({ tokenPayload: { orgId }, params: {}, query: {}, body: {}, headers: {}, ...extra }) as unknown as AuthenticatedServiceRequest

describe('storage upload clean-up routes', () => {
  let controller: StorageController
  let adapter: { objectExists: sinon.SinonStub; deleteObject: sinon.SinonStub }
  const logger = { info: sinon.stub(), error: sinon.stub(), warn: sinon.stub(), debug: sinon.stub() }

  beforeEach(() => {
    controller = new StorageController({ endpoint: 'http://localhost:3000' } as any, logger as any, {} as any, 'secret')
    adapter = { objectExists: sinon.stub().resolves(false), deleteObject: sinon.stub().resolves() }
    sinon.stub(controller, 'initializeStorageAdapter').resolves(adapter as any)
  })

  afterEach(() => {
    sinon.restore()
    setDocumentRepository()
  })

  describe('abandonUnstored', () => {
    const orgId = oid()
    const docId = oid()
    const row = (extra: Record<string, unknown> = {}) => ({ _id: docId, orgId, documentName: 'd', ...extra })

    const call = async () => {
      const res = makeRes()
      const next = sinon.stub()
      await controller.abandonUnstored(serviceReq(orgId, { params: { documentId: docId } }), res, next)
      return { res, next }
    }

    it('removes a row whose object is absent', async () => {
      const remove = sinon.stub().resolves(true)
      useRepo({
        get: async () => row() as any,
        peekWriteState: async () => ({ writeSeq: 3, writers: [] }),
        removeIfWriteSeq: remove,
      })
      const { res, next } = await call()
      expect(next.called).to.equal(false)
      expect(res.body).to.deep.equal({ deleted: true })
      expect(remove.calledOnceWith(orgId, docId, 3)).to.equal(true)
      expect(adapter.deleteObject.calledOnce).to.equal(true)
    })

    it('answers deleted false for a row that is already gone', async () => {
      useRepo({ get: async () => null })
      const { res } = await call()
      expect(res.body).to.deep.equal({ deleted: false })
    })

    it('keeps a row whose object exists', async () => {
      const remove = sinon.stub().resolves(true)
      adapter.objectExists.resolves(true)
      useRepo({ get: async () => row() as any, peekWriteState: async () => ({ writeSeq: 0, writers: [] }), removeIfWriteSeq: remove })
      const { next } = await call()
      expect(next.firstCall.args[0].statusCode).to.equal(409)
      expect(remove.called).to.equal(false)
    })

    it('keeps on stat error (503)', async () => {
      const remove = sinon.stub().resolves(true)
      adapter.objectExists.rejects(new Error('timeout'))
      useRepo({ get: async () => row() as any, peekWriteState: async () => ({ writeSeq: 0, writers: [] }), removeIfWriteSeq: remove })
      const { next } = await call()
      expect(next.firstCall.args[0].statusCode).to.equal(503)
      expect(remove.called).to.equal(false)
    })

    it('keeps when writeSeq moved', async () => {
      useRepo({
        get: async () => row() as any,
        peekWriteState: async () => ({ writeSeq: 1, writers: [] }),
        removeIfWriteSeq: async () => false,
      })
      const { next } = await call()
      expect(next.firstCall.args[0].statusCode).to.equal(409)
      expect(adapter.deleteObject.called).to.equal(false)
    })

    it('keeps a row a writer holds', async () => {
      const remove = sinon.stub().resolves(true)
      useRepo({
        get: async () => row() as any,
        peekWriteState: async () => ({ writeSeq: 1, writers: [{ t: 'w', until: Date.now() + 60_000 }] }),
        removeIfWriteSeq: remove,
      })
      const { next } = await call()
      expect(next.firstCall.args[0].statusCode).to.equal(409)
      expect(remove.called).to.equal(false)
    })

    for (const [what, extra] of [
      ['versions', { versionHistory: [{ version: 0 }] }],
      ['a retirement', { retiredAt: 1 }],
      ['an artifact set', { artifactSet: { virtualRecordId: 'v', rev: 'r' } }],
    ] as const) {
      it(`refuses rows with ${what}`, async () => {
        const remove = sinon.stub().resolves(true)
        useRepo({ get: async () => row(extra) as any, removeIfWriteSeq: remove })
        const { next } = await call()
        expect(next.firstCall.args[0].statusCode).to.equal(409)
        expect(remove.called).to.equal(false)
        expect(adapter.objectExists.called).to.equal(false)
      })
    }
  })

  describe('pageUploads', () => {
    const valid = (query: Record<string, unknown>) =>
      UploadsPageSchema.safeParse({ query, headers: { authorization: 'Bearer t' } }).success

    it('has an index that serves the path-ordered page and the exact-folder page', () => {
      const indexed = DocumentModel.schema.indexes().map(([keys]) => Object.keys(keys).join(','))
      expect(indexed).to.include('orgId,documentPath,_id')
    })

    it('rejects prefixes outside KnowledgeBase and the reports of dashboards', () => {
      const window = { createdAfter: '0', createdBefore: '10' }
      expect(valid({ prefix: 'PipesHub/KnowledgeBase/private/', ...window })).to.equal(true)
      expect(valid({ prefix: 'PipesHub/records/', ...window })).to.equal(false)
      expect(valid({ prefix: 'artifacts/dashboards/reports/', ...window })).to.equal(true)
      for (const other of ['artifacts/', 'artifacts/unscoped/', 'artifacts/dashboards/', 'artifacts/dashboards/reports', 'artifacts/dashboards/reports/../../unscoped/', 'artifacts/dashboards/reports/files/']) {
        expect(valid({ prefix: other, ...window }), other).to.equal(false)
      }
      expect(valid({ prefix: 'PipesHub/KnowledgeBase/../records/', ...window })).to.equal(false)
      expect(valid({ prefix: 'PipesHub/KnowledgeBase/private', ...window })).to.equal(false)
      expect(valid({ prefix: 'PipesHub/KnowledgeBase/private/', ...window, afterPath: 'x' })).to.equal(false)
      expect(valid({ prefix: 'PipesHub/KnowledgeBase/private/', ...window, scan: '2001' })).to.equal(false)
    })

    it('returns the window items with their tag and the next cursor', async () => {
      const orgId = oid()
      const page = sinon.stub().resolves({
        items: [
          { _id: 'a', documentPath: 'p/a', createdAt: 5, customMetadata: [{ key: 'connectorId', value: 'kb-1' }] },
          { _id: 'b', documentPath: 'p/b', createdAt: 6, awaitingDirectUpload: true },
        ],
        next: { documentPath: 'p/b', _id: 'b' },
      })
      useRepo({ pageUnderPrefix: page })
      const res = makeRes()
      const next = sinon.stub()
      await controller.pageUploads(
        serviceReq(orgId, {
          query: { prefix: 'PipesHub/KnowledgeBase/private/', createdAfter: '1', createdBefore: '9', afterPath: 'p/0', afterId: 'z', scan: '50' },
        }),
        res,
        next,
      )
      expect(next.called).to.equal(false)
      expect(page.firstCall.args).to.deep.equal([
        orgId,
        `${orgId}/PipesHub/PipesHub/KnowledgeBase/private/`,
        { documentPath: 'p/0', _id: 'z' },
        50,
        1,
        9,
      ])
      expect(res.body).to.deep.equal({
        items: [
          { _id: 'a', createdAt: 5, awaitingDirectUpload: false, tags: { connectorId: 'kb-1' } },
          { _id: 'b', createdAt: 6, awaitingDirectUpload: true, tags: {} },
        ],
        next: { afterPath: 'p/b', afterId: 'b' },
      })
    })
  })
})
