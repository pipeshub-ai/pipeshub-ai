import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import fs from 'fs'
import os from 'os'
import path from 'path'
import http from 'http'
import { AddressInfo } from 'net'
import express from 'express'
import { Container } from 'inversify'
import { createStorageRouter } from '../../../../src/modules/storage/routes/storage.routes'
import { StorageController } from '../../../../src/modules/storage/controllers/storage.controller'
import { DocumentModel } from '../../../../src/modules/storage/schema/document.schema'
import { recordOrgHarnessReader } from '../../../../src/modules/agent-harness/config'
import {
  endpoint as ENDPOINTS_KEY,
  STORAGE_WRITE_FAILED_MESSAGE,
  storageEtcdPaths,
} from '../../../../src/modules/storage/constants/constants'
import { AuthMiddleware } from '../../../../src/libs/middlewares/auth.middleware'
import { AuthTokenService } from '../../../../src/libs/services/authtoken.service'
import { ErrorMiddleware } from '../../../../src/libs/middlewares/error.middleware'
import { Logger } from '../../../../src/libs/services/logger.service'
import { KeyValueStoreService } from '../../../../src/libs/services/keyValueStore.service'
import { scopedStorageServiceJwtGenerator } from '../../../../src/libs/utils/createJwt'
import { DefaultStorageConfig } from '../../../../src/modules/tokens_manager/services/cm.service'
import { FakeBackend } from '../../tokens_manager/routes/connectors-http-harness'
import { FakeKeyValueStore } from '../../knowledge_base/routes/kb-http-harness'
import { useInertWriteState } from '../../../support/inert-write-state'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'
import { processUploadGuard } from '../../../../src/libs/utils/upload-budget'

const JWT_SECRET = 'storage-http-test-jwt-secret'
const SCOPED_JWT_SECRET = 'storage-http-test-scoped-secret'
const ORG_ID = '64d000000000000000000a01'
const USER_ID = '64d0000000000000000000a2'
const MOUNT = 'kbnode-storage-mount'

describe('Storage internal upload over HTTP: the local disk path', () => {
  useInertWriteState()
  let backend: FakeBackend
  let kv: FakeKeyValueStore
  let server: http.Server
  let baseUrl: string
  let home: string
  let defaultEndpoint: string
  const documents = new Map<string, InstanceType<typeof DocumentModel>>()

  const upload = async (
    name = 'report.pdf',
    userId: string = USER_ID,
    route = '/internal/upload',
  ): Promise<{ status: number; body: Record<string, unknown> }> => {
    const form = new FormData()
    form.append('file', new Blob(['%PDF-1.4 tiny'], { type: 'application/pdf' }), name)
    form.append('documentPath', `PipesHub/KnowledgeBase/private/${USER_ID}`)
    form.append('isVersionedFile', 'true')
    form.append('documentName', path.parse(name).name)
    const res = await fetch(`${baseUrl}${route}`, {
      method: 'POST',
      headers: { authorization: `Bearer ${scopedStorageServiceJwtGenerator(ORG_ID, SCOPED_JWT_SECRET, userId)}` },
      body: form,
    })
    const text = await res.text()
    return { status: res.status, body: text ? (JSON.parse(text) as Record<string, unknown>) : {} }
  }

  // Where LocalStorageAdapter puts the mount on this platform.
  const mountParent = (): string =>
    path.join(home, process.platform === 'darwin' ? 'Library' : process.platform === 'win32' ? 'AppData' : '.local')

  const filesOnDisk = (): string[] => {
    const root = path.join(mountParent(), MOUNT)
    if (!fs.existsSync(root)) return []
    return (fs.readdirSync(root, { recursive: true }) as string[])
      .filter((p) => fs.statSync(path.join(root, p)).isFile())
      .sort()
  }

  beforeEach(async () => {
    home = fs.mkdtempSync(path.join(os.tmpdir(), 'kbnode-storage-home-'))
    // Not HOME: a suite that swaps out process.env leaves HOME edits unseen by os.homedir().
    sinon.stub(os, 'homedir').returns(home)

    backend = new FakeBackend()
    await backend.start()
    backend.on('GET', '/api/v1/configurationManager/internal/storageConfig', {
      status: 200,
      body: { storageType: 'local', mountName: MOUNT },
    })
    // The configured default is reached by IP, the stored endpoints by name,
    // so a test can tell which one a URL was built from.
    defaultEndpoint = backend.url
    const byName = backend.url.replace('127.0.0.1', 'localhost')
    registerUpstreams({ nodejs: [defaultEndpoint, byName] })

    kv = new FakeKeyValueStore()
    kv.values.set(storageEtcdPaths, JSON.stringify({ storageType: 'local' }))
    kv.values.set(ENDPOINTS_KEY, JSON.stringify({ cm: { endpoint: byName }, storage: { endpoint: byName } }))

    const tokens = new AuthTokenService(JWT_SECRET, SCOPED_JWT_SECRET)
    const container = new Container()
    const defaultConfig: DefaultStorageConfig = { storageType: 'local', endpoint: defaultEndpoint }
    container.bind<KeyValueStoreService>('KeyValueStoreService').toConstantValue(kv as unknown as KeyValueStoreService)
    container.bind<AuthMiddleware>('AuthMiddleware').toConstantValue(new AuthMiddleware(Logger.getInstance(), tokens))
    container
      .bind<StorageController>('StorageController')
      .toConstantValue(new StorageController(defaultConfig, Logger.getInstance(), kv as unknown as KeyValueStoreService))

    documents.clear()
    sinon.stub(DocumentModel, 'create').callsFake((async (info: Record<string, unknown>) => {
      const doc = new DocumentModel(info)
      sinon.stub(doc, 'save').callsFake(async () => {
        documents.set(String(doc._id), doc)
        return doc
      })
      documents.set(String(doc._id), doc)
      return doc
    }) as unknown as typeof DocumentModel.create)
    // The repository reloads the row it updates.
    sinon.stub(DocumentModel, 'findOne').callsFake(((filter: { _id: unknown }) =>
      Promise.resolve(documents.get(String(filter._id)) ?? null)) as unknown as typeof DocumentModel.findOne)
    sinon.stub(DocumentModel, 'deleteOne').callsFake(((filter: { _id: unknown }) => {
      documents.delete(String(filter._id))
      return Promise.resolve({ acknowledged: true, deletedCount: 1 })
    }) as unknown as typeof DocumentModel.deleteOne)

    const app = express()
    app.use(express.json())
    app.use('/api/v1/document', createStorageRouter(container))
    app.use(ErrorMiddleware.handleError())
    server = http.createServer(app)
    await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve))
    baseUrl = `http://127.0.0.1:${(server.address() as AddressInfo).port}/api/v1/document`

    // The controller caches the storage config for the whole process.
    kv.changed(storageEtcdPaths)
  })

  afterEach(async () => {
    // Other suites in this worker expect the controller's cache to start empty.
    kv.changed(storageEtcdPaths)
    sinon.restore()
    registerUpstreams({})
    await new Promise<void>((resolve) => server.close(() => resolve()))
    await backend.stop()
    fs.rmSync(home, { recursive: true, force: true })
  })

  it('stores the file and answers with its download link', async () => {
    const r = await upload()

    expect(r.status).to.equal(200)
    const id = String(r.body._id)
    expect((r.body.local as { url: string }).url).to.equal(`${backend.url.replace('127.0.0.1', 'localhost')}/api/v1/document/${id}/download`)
    expect(filesOnDisk().every((f) => f.includes(id))).to.equal(true)
    expect(filesOnDisk()).to.have.length(2)
  })

  it("holds a person's upload to the admin's limit, and PipesHub's own content and versions to a fixed one", async () => {
    // Without the agent harness, whose own input cap would lift the route's. The file is 13 bytes.
    recordOrgHarnessReader(null)
    sinon.stub(StorageController.prototype, 'uploadSizeLimitBytes').resolves(10)

    expect((await upload()).status).to.equal(413)
    expect((await upload('report.pdf', USER_ID, '/internal/upload?content=other')).status).to.equal(413)
    expect(documents.size).to.equal(0)

    const own = await upload('report.pdf', USER_ID, '/internal/upload?content=own')
    expect(own.status).to.equal(200)
    const next = await upload('report.pdf', USER_ID, `/internal/${String(own.body._id)}/uploadNextVersion`)
    expect(next.status).to.equal(200)
  })

  it('builds the download link from the configured default when the endpoints have no storage entry', async () => {
    kv.values.set(ENDPOINTS_KEY, JSON.stringify({ cm: { endpoint: backend.url.replace('127.0.0.1', 'localhost') } }))

    const r = await upload()

    expect(r.status).to.equal(200)
    expect((r.body.local as { url: string }).url).to.equal(`${defaultEndpoint}/api/v1/document/${String(r.body._id)}/download`)
  })

  for (const storage of [{ endpoint: 42 }, null]) {
    it(`falls back to the configured default for a storage entry of ${JSON.stringify(storage)}`, async () => {
      kv.values.set(ENDPOINTS_KEY, JSON.stringify({ cm: { endpoint: backend.url }, storage }))

      const r = await upload()

      expect(r.status).to.equal(200)
      expect((r.body.local as { url: string }).url).to.equal(`${defaultEndpoint}/api/v1/document/${String(r.body._id)}/download`)
    })
  }

  it('leaves exactly one document and its files per upload, with no storage entry, however often it is retried', async () => {
    kv.values.set(ENDPOINTS_KEY, JSON.stringify({ cm: { endpoint: backend.url } }))

    const first = await upload()
    const second = await upload()

    expect([first.status, second.status]).to.deep.equal([200, 200])
    expect([...documents.keys()].sort()).to.deep.equal([String(first.body._id), String(second.body._id)].sort())
    for (const doc of documents.values()) expect(doc.get('local.url'), String(doc._id)).to.be.a('string')
    const files = filesOnDisk()
    expect(files).to.have.length(4)
    for (const id of documents.keys()) expect(files.filter((f) => f.includes(id)), id).to.have.length(2)
  })

  it('refuses a token whose user id is malformed with 400, and stores nothing', async () => {
    const r = await upload('report.pdf', 'not-a-user-id')

    expect(r.status).to.equal(400)
    expect((r.body.error as { message: string }).message).to.contain("The user id in the storage token isn't valid")
    expect(documents.size).to.equal(0)
    expect(filesOnDisk()).to.have.length(0)
  })

  it('says the file was not saved, with 503 and no document, when the storage folder cannot be made', async () => {
    // A plain file where the mount folder belongs: every attempt to make it fails.
    fs.mkdirSync(mountParent(), { recursive: true })
    fs.writeFileSync(path.join(mountParent(), MOUNT), '')

    const r = await upload()

    expect(r.status).to.equal(503)
    expect(r.body.error).to.deep.include({ code: 'HTTP_SERVICE_UNAVAILABLE', message: STORAGE_WRITE_FAILED_MESSAGE })
    expect(documents.size).to.equal(0)
  })

  // The indexing services retry a storage write for about a second and ignore Retry-After, so a 503 would fail indexing.
  it('a service storage write takes no share of the upload memory budget: it is not refused while the budget is full', async () => {
    const { budget } = processUploadGuard()
    const full = budget.tryReserve(budget.limitBytes + 1)
    // The budget is the process's own: other files in this worker may have left shares on it.
    const holders = budget.holderCount
    try {
      expect(budget.tryReserve(1), 'the budget is full').to.equal(null)
      const r = await upload()
      expect(r.status).to.equal(200)

      // The other two service writes reach their handlers: the unknown document is theirs to refuse, not the budget's.
      const send = async (route: string, method: string): Promise<number> => {
        const form = new FormData()
        form.append('file', new Blob(['%PDF-1.4 tiny'], { type: 'application/pdf' }), 'report.pdf')
        const res = await fetch(`${baseUrl}${route}`, {
          method,
          headers: { authorization: `Bearer ${scopedStorageServiceJwtGenerator(ORG_ID, SCOPED_JWT_SECRET, USER_ID)}` },
          body: form,
        })
        await res.text()
        return res.status
      }
      const unknown = '64d000000000000000000c01'
      expect(await send(`/internal/${unknown}/buffer`, 'PUT')).to.not.equal(503)
      expect(await send(`/internal/${unknown}/uploadNextVersion`, 'POST')).to.not.equal(503)
      expect(budget.holderCount).to.equal(holders)
    } finally {
      full?.release()
    }
  })

  const configCalls = () => backend.callsTo('GET', '/api/v1/configurationManager/internal/storageConfig')

  it('reaches the configuration manager at the configured default when the endpoints have no cm entry', async () => {
    kv.values.set(ENDPOINTS_KEY, JSON.stringify({ storage: { endpoint: defaultEndpoint } }))

    const r = await upload()

    expect(r.status).to.equal(200)
    expect(configCalls().map((c) => c.headers.host)).to.deep.equal([new URL(defaultEndpoint).host])
    expect([...documents.keys()]).to.deep.equal([String(r.body._id)])
  })

  it('keeps accepting uploads, one after another, when the endpoints have no cm entry', async () => {
    kv.values.set(ENDPOINTS_KEY, JSON.stringify({ storage: { endpoint: defaultEndpoint } }))

    const first = await upload('first.pdf')
    const second = await upload('second.pdf')

    expect([first.status, second.status]).to.deep.equal([200, 200])
    // The storage config is fetched once and cached for the next upload.
    expect(configCalls()).to.have.length(1)
    expect([...documents.keys()].sort()).to.deep.equal([String(first.body._id), String(second.body._id)].sort())
    expect(filesOnDisk()).to.have.length(4)
  })

  // J26-N1, J26-N2 (WP-69): with the harness on, the worker stores a run's inputs here as workspace objects, so the
  // route takes the larger of the platform's upload cap and the deployment's HARNESS_INPUT_MAX_MB (100 MiB by default).
  // With it off the route keeps the platform's cap alone.
  const harnessObject = async (bytes: number): Promise<number> => {
    const form = new FormData()
    form.append('file', new Blob([Buffer.alloc(bytes, 0x30)], { type: 'application/octet-stream' }), 'object.bin')
    form.append('documentPath', 'attachments/agent-harness-object-0')
    form.append('isVersionedFile', 'false')
    form.append('documentName', 'object')
    form.append('extension', 'bin')
    const res = await fetch(`${baseUrl}/internal/upload`, {
      method: 'POST',
      headers: { authorization: `Bearer ${scopedStorageServiceJwtGenerator(ORG_ID, SCOPED_JWT_SECRET, USER_ID)}` },
      body: form,
    })
    await res.text()
    return res.status
  }

  const withEnv = async (vars: Record<string, string | undefined>, body: () => Promise<void>): Promise<void> => {
    const saved = Object.fromEntries(Object.keys(vars).map((k) => [k, process.env[k]]))
    const put = (values: Record<string, string | undefined>): void => {
      for (const [k, v] of Object.entries(values)) {
        if (v === undefined) delete process.env[k]
        else process.env[k] = v
      }
    }
    put(vars)
    try {
      await body()
    } finally {
      put(saved)
    }
  }

  it("J26-N1: a 40 MB run input is stored past the platform's 30 MB upload cap", async () => {
    await withEnv({ AGENT_HARNESS_WORKER_ENABLED: 'true', HARNESS_INPUT_MAX_MB: undefined }, async () => {
      expect(await harnessObject(40 * 1000 * 1000)).to.equal(200)
    })
  })

  it('J26-N2: past both caps an upload is still refused, and nothing is stored', async () => {
    await withEnv({ AGENT_HARNESS_WORKER_ENABLED: 'true', HARNESS_INPUT_MAX_MB: '20' }, async () => {
      expect(await harnessObject(40 * 1000 * 1000)).to.not.equal(200)
      expect(filesOnDisk()).to.have.length(0)
    })
  })

  it("J26-N4: with the harness off the platform's 30 MB cap holds, and nothing is stored", async () => {
    await withEnv({ AGENT_HARNESS_WORKER_ENABLED: 'false', HARNESS_INPUT_MAX_MB: undefined }, async () => {
      expect(await harnessObject(40 * 1000 * 1000)).to.equal(413)
      expect(filesOnDisk()).to.have.length(0)
    })
  })
})
