/**
 * POST /internal/upload when MongoDB times out a writer-token update (`maxTimeMS` on `beginWrite`): the indexing service's
 * storage client (`blob_storage.py`) retries a 502/503/504 only, so the answer must be one of those, and a retry with the
 * same Idempotency-Key must finish the same document, not make a second one.
 *
 * The real `MongoDocumentRepository.beginWrite` runs over a stubbed `DocumentModel`; the error is the driver's own class.
 */
import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import fs from 'fs'
import os from 'os'
import path from 'path'
import http from 'http'
import { AddressInfo } from 'net'
import express from 'express'
import mongoose from 'mongoose'
import { Container } from 'inversify'
import { createStorageRouter } from '../../../../src/modules/storage/routes/storage.routes'
import { StorageController } from '../../../../src/modules/storage/controllers/storage.controller'
import { DocumentModel } from '../../../../src/modules/storage/schema/document.schema'
import { endpoint as ENDPOINTS_KEY, storageEtcdPaths } from '../../../../src/modules/storage/constants/constants'
import { AuthMiddleware } from '../../../../src/libs/middlewares/auth.middleware'
import { AuthTokenService } from '../../../../src/libs/services/authtoken.service'
import { ErrorMiddleware } from '../../../../src/libs/middlewares/error.middleware'
import { Logger } from '../../../../src/libs/services/logger.service'
import { KeyValueStoreService } from '../../../../src/libs/services/keyValueStore.service'
import { scopedStorageServiceJwtGenerator } from '../../../../src/libs/utils/createJwt'
import { DefaultStorageConfig } from '../../../../src/modules/tokens_manager/services/cm.service'
import { MongoDocumentRepository } from '../../../../src/libs/repositories/document/mongo'
import { setDocumentRepository } from '../../../../src/libs/repositories/document'
import type { DocumentRepository } from '../../../../src/libs/repositories/document'
import { FakeBackend } from '../../tokens_manager/routes/connectors-http-harness'
import { FakeKeyValueStore } from '../../knowledge_base/routes/kb-http-harness'
import { inertWriteState } from '../../../support/inert-write-state'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'
import { requestContextMiddleware } from '../../../../src/libs/middlewares/request.context'
import { captureLogRecords, newRequestId, recordsOf, type LogRecord } from '../../../helpers/log-capture'

const JWT_SECRET = 'storage-timeout-test-jwt-secret'
const SCOPED_JWT_SECRET = 'storage-timeout-test-scoped-secret'
const ORG_ID = '64d000000000000000000b01'
const USER_ID = '64d0000000000000000000b2'
const MOUNT = 'kbnode-storage-timeout-mount'

const { MongoServerError, MongoWriteConcernError } = mongoose.mongo

/** What the server answers a write whose `maxTimeMS` ran out, in each shape the driver throws. */
const TIMEOUTS: Array<[string, () => Error]> = [
  [
    'maxTimeMS ran out before the write applied (MaxTimeMSExpired)',
    () => new MongoServerError({ ok: 0, code: 50, codeName: 'MaxTimeMSExpired', errmsg: 'operation exceeded time limit' }),
  ],
  [
    'maxTimeMS ran out waiting for the w:majority journal commit (write concern error)',
    () =>
      new MongoWriteConcernError({
        ok: 1,
        n: 1,
        nModified: 1,
        writeConcernError: { code: 50, codeName: 'MaxTimeMSExpired', errmsg: 'operation exceeded time limit' },
      } as never),
  ],
  [
    'wtimeout ran out (WriteConcernTimeout)',
    () =>
      new MongoWriteConcernError({
        ok: 1,
        n: 1,
        nModified: 1,
        writeConcernError: { code: 64, codeName: 'WriteConcernTimeout', errmsg: 'waiting for replication timed out' },
      } as never),
  ],
]

/** A Mongoose query stand-in: chainable, and settles only when awaited. */
function query(settle: () => Promise<unknown>) {
  const q = {
    maxTimeMS: () => q,
    select: () => q,
    lean: () => q,
    then: (ok: (v: unknown) => unknown, fail: (e: unknown) => unknown) => settle().then(ok, fail),
  }
  return q
}

describe('Storage internal upload over HTTP: a MongoDB timeout on a writer-token update', () => {
  let backend: FakeBackend
  let kv: FakeKeyValueStore
  let server: http.Server
  let baseUrl: string
  let home: string
  let tokenTimeout: (() => Error) | undefined
  /** Run the real `beginWrite` (with `pushFailure` failing its token write once), not the inert one. */
  let realBegin: boolean
  let pushFailure: (() => Error) | undefined
  let writers: Array<{ t: string }>
  let records: LogRecord[]
  const documents = new Map<string, InstanceType<typeof DocumentModel>>()

  const upload = async (key?: string, requestId = newRequestId('mongo-timeout')): Promise<{ status: number; body: Record<string, unknown> }> => {
    const form = new FormData()
    form.append('file', new Blob(['{"a":1}'], { type: 'application/json' }), 'record_1.json')
    form.append('documentPath', 'records/vr-1')
    form.append('isVersionedFile', 'false')
    form.append('documentName', 'record_1')
    const headers: Record<string, string> = {
      authorization: `Bearer ${scopedStorageServiceJwtGenerator(ORG_ID, SCOPED_JWT_SECRET, USER_ID)}`,
      'x-request-id': requestId,
    }
    if (key) headers['idempotency-key'] = key
    const res = await fetch(`${baseUrl}/internal/upload`, { method: 'POST', headers, body: form })
    const text = await res.text()
    return { status: res.status, body: text ? (JSON.parse(text) as Record<string, unknown>) : {} }
  }

  const mountParent = (): string =>
    path.join(home, process.platform === 'darwin' ? 'Library' : process.platform === 'win32' ? 'AppData' : '.local')

  const filesOnDisk = (): string[] => {
    const root = path.join(mountParent(), MOUNT)
    if (!fs.existsSync(root)) return []
    return (fs.readdirSync(root, { recursive: true }) as string[]).filter((p) => fs.statSync(path.join(root, p)).isFile())
  }

  beforeEach(async () => {
    home = fs.mkdtempSync(path.join(os.tmpdir(), 'kbnode-storage-timeout-home-'))
    sinon.stub(os, 'homedir').returns(home)

    backend = new FakeBackend()
    await backend.start()
    backend.on('GET', '/api/v1/configurationManager/internal/storageConfig', {
      status: 200,
      body: { storageType: 'local', mountName: MOUNT },
    })
    registerUpstreams({ nodejs: [backend.url] })
    kv = new FakeKeyValueStore()
    kv.values.set(storageEtcdPaths, JSON.stringify({ storageType: 'local' }))
    kv.values.set(ENDPOINTS_KEY, JSON.stringify({ cm: { endpoint: backend.url }, storage: { endpoint: backend.url } }))

    const container = new Container()
    const defaultConfig: DefaultStorageConfig = { storageType: 'local', endpoint: backend.url }
    container.bind<KeyValueStoreService>('KeyValueStoreService').toConstantValue(kv as unknown as KeyValueStoreService)
    container
      .bind<AuthMiddleware>('AuthMiddleware')
      .toConstantValue(new AuthMiddleware(Logger.getInstance(), new AuthTokenService(JWT_SECRET, SCOPED_JWT_SECRET)))
    container
      .bind<StorageController>('StorageController')
      .toConstantValue(new StorageController(defaultConfig, Logger.getInstance(), kv as unknown as KeyValueStoreService, SCOPED_JWT_SECRET))

    // An in-memory collection behind DocumentModel: create, find by id or by idempotency key, claim, release.
    documents.clear()
    sinon.stub(DocumentModel.collection, 'createIndex').resolves('built')
    sinon.stub(DocumentModel, 'create').callsFake((async (info: Record<string, unknown>) => {
      const doc = new DocumentModel(info)
      sinon.stub(doc, 'save').callsFake(async () => doc)
      documents.set(String(doc._id), doc)
      return doc
    }) as unknown as typeof DocumentModel.create)
    sinon.stub(DocumentModel, 'findOne').callsFake(((filter: Record<string, unknown>) => {
      const key = (filter.idempotencyKey as { $eq?: string } | undefined)?.$eq
      const found =
        key !== undefined
          ? [...documents.values()].find((d) => d.get('idempotencyKey') === key)
          : documents.get(String(filter._id))
      return query(async () => found ?? null)
    }) as unknown as typeof DocumentModel.findOne)
    sinon.stub(DocumentModel, 'findOneAndUpdate').callsFake(((filter: Record<string, unknown>, update: Record<string, unknown>) => {
      const doc = documents.get(String(filter._id))
      // beginWrite's token write: applied, then (when set) the driver reports it unconfirmed
      if ('$push' in update) {
        writers.push((update.$push as { writers: { t: string } }).writers)
        const failure = pushFailure
        pushFailure = undefined
        return query(async () => (failure ? Promise.reject(failure()) : { writeSeq: writers.length }))
      }
      const set = update.$set as Record<string, unknown> | undefined
      // claimUpload: only a document with no stored file and no live lease
      const claimable = doc && !doc.get('local') && !(Number(doc.get('uploadLeaseExpiresAt')) > Date.now())
      if (set?.uploadLeaseToken && claimable) doc.set(set)
      return query(async () => (set?.uploadLeaseToken && claimable ? doc : null))
    }) as unknown as typeof DocumentModel.findOneAndUpdate)
    sinon.stub(DocumentModel, 'updateOne').callsFake(((filter: Record<string, unknown>, update: Record<string, unknown>) => {
      if ('$pull' in update && tokenTimeout) {
        const error = tokenTimeout()
        return query(async () => Promise.reject(error))
      }
      const doc = documents.get(String(filter._id))
      // releaseUpload
      if (doc && filter.uploadLeaseToken !== undefined && doc.get('uploadLeaseToken') === filter.uploadLeaseToken) {
        doc.set({ uploadLeaseToken: undefined, uploadLeaseExpiresAt: undefined })
      }
      return query(async () => ({ acknowledged: true, matchedCount: doc ? 1 : 0 }))
    }) as unknown as typeof DocumentModel.updateOne)

    // The write state is the real MongoDB code for beginWrite; the rest stays inert.
    const mongoRepo = new MongoDocumentRepository()
    sinon.stub(mongoRepo, 'serverClockMs').resolves(Date.now())
    const inert = inertWriteState(mongoRepo)
    tokenTimeout = undefined
    realBegin = false
    pushFailure = undefined
    writers = []
    setDocumentRepository(
      new Proxy(inert, {
        get: (target, prop, receiver) =>
          prop === 'beginWrite'
            ? async (...args: Parameters<DocumentRepository['beginWrite']>) =>
                tokenTimeout || realBegin ? mongoRepo.beginWrite(...args) : { writeSeq: 1 }
            : Reflect.get(target, prop, receiver),
      }),
    )
    records = captureLogRecords()

    const app = express()
    app.use(requestContextMiddleware)
    app.use(express.json())
    app.use('/api/v1/document', createStorageRouter(container))
    app.use(ErrorMiddleware.handleError())
    server = http.createServer(app as http.RequestListener)
    await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve))
    baseUrl = `http://127.0.0.1:${(server.address() as AddressInfo).port}/api/v1/document`
    kv.changed(storageEtcdPaths)
  })

  afterEach(async () => {
    kv.changed(storageEtcdPaths)
    setDocumentRepository()
    sinon.restore()
    registerUpstreams({})
    await new Promise<void>((resolve) => server.close(() => resolve()))
    await backend.stop()
    fs.rmSync(home, { recursive: true, force: true })
  })

  for (const [what, timeout] of TIMEOUTS) {
    it(`answers 504, which the storage client retries, not 500, when ${what}`, async () => {
      tokenTimeout = timeout
      const id = newRequestId('mongo-timeout')

      const r = await upload('k-timeout-1', id)

      expect(r.status, JSON.stringify(r.body)).to.equal(504)
      expect(JSON.stringify(r.body), 'no driver text reaches the caller').to.not.contain('exceeded time limit')
      expect(JSON.stringify(r.body)).to.not.contain('waiting for replication')
      const failures = recordsOf(records, id).filter((rec) => rec.message === 'http.request.error')
      expect(failures.map((rec) => [rec.status, rec.error_class])).to.deep.equal([[504, 'timeout']])
      expect(filesOnDisk(), 'no byte is written before the window begins').to.have.length(0)
    })
  }

  it('finishes the same document with one file when the token write applied but was unconfirmed, and the upload is retried', async () => {
    realBegin = true
    pushFailure = TIMEOUTS[1]![1]
    const first = await upload('k-timeout-3')
    expect(first.status, JSON.stringify(first.body)).to.equal(504)
    expect(writers, 'the first token was applied').to.have.length(1)

    const retry = await upload('k-timeout-3')

    expect(retry.status, JSON.stringify(retry.body)).to.equal(200)
    expect(documents.size).to.equal(1)
    expect(String(retry.body._id)).to.equal([...documents.keys()][0])
    expect(filesOnDisk()).to.have.length(1)
    // the first attempt's token is left until it expires (fail-closed for fingerprint reads), as on main
    expect(writers).to.have.length(2)
  })

  it('finishes the same document, and makes no second one, when the upload is retried with its Idempotency-Key', async () => {
    tokenTimeout = TIMEOUTS[1]![1]
    const first = await upload('k-timeout-2')
    expect(first.status).to.equal(504)
    expect(documents.size).to.equal(1)
    const [firstId] = [...documents.keys()]

    tokenTimeout = undefined
    const retry = await upload('k-timeout-2')

    expect(retry.status, JSON.stringify(retry.body)).to.equal(200)
    expect(String(retry.body._id)).to.equal(firstId)
    expect(documents.size).to.equal(1)
    expect(filesOnDisk()).to.have.length(1)
  })
})
