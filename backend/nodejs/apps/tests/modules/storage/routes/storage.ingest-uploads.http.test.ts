import 'reflect-metadata'
import { expect } from 'chai'
import { createHash, createHmac } from 'crypto'
import sinon from 'sinon'
import fs from 'fs'
import os from 'os'
import path from 'path'
import http from 'http'
import { AddressInfo } from 'net'
import { Readable } from 'stream'
import express from 'express'
import { Container } from 'inversify'
import { createStorageRouter } from '../../../../src/modules/storage/routes/storage.routes'
import { StorageController } from '../../../../src/modules/storage/controllers/storage.controller'
import { StorageServiceAdapter } from '../../../../src/modules/storage/adapter/base-storage.adapter'
import { StorageServiceInterface } from '../../../../src/modules/storage/services/storage.service'
import LocalStorageAdapter from '../../../../src/modules/storage/providers/local-storage.provider'
import {
  fitsType,
  readUploadLink,
  signUploadLink,
  UPLOAD_MIN_FREE_BYTES,
} from '../../../../src/modules/storage/services/ingest-uploads.service'
import {
  endpoint as ENDPOINTS_KEY,
  storageEtcdPaths,
} from '../../../../src/modules/storage/constants/constants'
import {
  getDocumentRepository,
  DocumentRepository,
  setDocumentRepository,
} from '../../../../src/libs/repositories/document'
import { AuthMiddleware } from '../../../../src/libs/middlewares/auth.middleware'
import { xssSanitizationMiddleware } from '../../../../src/libs/middlewares/xss-sanitization.middleware'
import { AuthTokenService } from '../../../../src/libs/services/authtoken.service'
import { ErrorMiddleware } from '../../../../src/libs/middlewares/error.middleware'
import { Logger } from '../../../../src/libs/services/logger.service'
import { KeyValueStoreService } from '../../../../src/libs/services/keyValueStore.service'
import { scopedStorageServiceJwtGenerator } from '../../../../src/libs/utils/createJwt'
import {
  DefaultStorageConfig,
  localPublicOrigin,
} from '../../../../src/modules/tokens_manager/services/cm.service'
import { FakeBackend } from '../../tokens_manager/routes/connectors-http-harness'
import { FakeKeyValueStore } from '../../knowledge_base/routes/kb-http-harness'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'

const JWT_SECRET = 'uploads-test-jwt-secret'
const SCOPED_JWT_SECRET = 'uploads-test-scoped-secret'
const ORG_A = '64d000000000000000000a01'
const ORG_B = '64d000000000000000000b02'
const MOUNT = 'uploads-mount'
const SOURCE = '3f0c9a52-1111-4222-8333-944444444444'
const PDF = Buffer.from('%PDF-1.4 the content of the file')

type Row = Record<string, any>

/** Just what the upload routes and the download route ask of the document repository. */
function memoryRepository(rows: Map<string, Row>): DocumentRepository {
  let next = 0
  const owned = (orgId: string, id: string): Row | null => {
    const row = rows.get(id)
    return row && row.orgId === orgId ? row : null
  }
  const create = (input: Row): Row => {
    const _id = `64e${String(++next).padStart(21, '0')}`
    const row = { ...input, _id, isDeleted: false }
    rows.set(_id, row)
    return row
  }
  return {
    ensureIndexes: async () => undefined,
    createIdempotent: async (input: Row, claim: Row, first: Row) => {
      const found = [...rows.values()].find((r) => r.orgId === input.orgId && r.idempotencyKey === claim.key)
      if (found) return { document: { ...found }, replayed: true }
      return {
        document: { ...create({ ...input, ...first, idempotencyKey: claim.key, idempotencyFingerprint: claim.fingerprint }) },
        replayed: false,
      }
    },
    update: async (orgId: string, id: string, patch: Row, opts: { holdLease?: string } = {}) => {
      const row = owned(orgId, id)
      if (!row || (opts.holdLease !== undefined && row.uploadLeaseToken !== opts.holdLease)) return null
      Object.assign(row, patch)
      if (opts.holdLease !== undefined) {
        delete row.uploadLeaseToken
        delete row.uploadLeaseExpiresAt
      }
      return { ...row }
    },
    get: async (orgId: string, id: string) => owned(orgId, id),
    getLive: async (orgId: string, id: string) => owned(orgId, id),
    claimUpload: async (id: string, vendor: string, token: string, leaseMs: number) => {
      const row = rows.get(id)
      if (!row || row[vendor] || (row.uploadLeaseExpiresAt ?? 0) > Date.now()) return null
      Object.assign(row, { uploadLeaseToken: token, uploadLeaseExpiresAt: Date.now() + leaseMs })
      return { ...row }
    },
    removeUnstored: async (id: string, vendor: string, lease?: string) => {
      const row = rows.get(id)
      if (!row || row[vendor] || (lease !== undefined && row.uploadLeaseToken !== lease)) return false
      return rows.delete(id)
    },
    remove: async (id: string, orgId?: string) => {
      if (orgId === undefined || owned(orgId, id)) rows.delete(id)
    },
    listByFolders: async (orgId: string, folders: string[]) =>
      [...rows.values()].filter((r) => r.orgId === orgId && folders.includes(r.documentPath)),
  } as unknown as DocumentRepository
}

describe('Signed uploads over HTTP: local disk', () => {
  let backend: FakeBackend
  let kv: FakeKeyValueStore
  let server: http.Server
  let baseUrl: string
  let home: string
  const rows = new Map<string, Row>()
  let logged: string[]

  const mount = (): string =>
    path.join(home, process.platform === 'darwin' ? 'Library' : process.platform === 'win32' ? 'AppData' : '.local', MOUNT)

  const files = (): string[] =>
    fs.existsSync(mount())
      ? (fs.readdirSync(mount(), { recursive: true }) as string[])
          .filter((p) => fs.statSync(path.join(mount(), p)).isFile())
          .sort()
      : []

  const temporary = (org: string, upload: string): string => `${org}/PipesHub/ingest/${SOURCE}/${upload}/pending`

  const call = async (
    route: string,
    body: unknown,
    org: string = ORG_A,
    authorization?: string | null,
  ): Promise<{ status: number; body: Row }> => {
    const headers: Record<string, string> = { 'content-type': 'application/json' }
    if (authorization !== null) {
      headers.authorization = authorization ?? `Bearer ${scopedStorageServiceJwtGenerator(org, SCOPED_JWT_SECRET)}`
    }
    const res = await fetch(`${baseUrl}/api/v1/document/internal/ingest-uploads/${route}`, {
      method: 'POST',
      headers,
      body: JSON.stringify(body),
    })
    return { status: res.status, body: (await res.json().catch(() => ({}))) as Row }
  }

  const hashOf = (content: Buffer): string => createHash('sha256').update(content).digest('hex')

  const sign = async (upload: string, content: Buffer = PDF, org: string = ORG_A) => {
    const answer = await call(
      'sign',
      { connectorId: SOURCE, uploadId: upload, extension: 'pdf', size: content.length, sha256: hashOf(content) },
      org,
    )
    expect(answer.status, JSON.stringify(answer.body)).to.equal(200)
    return answer.body as { url: string; headers: Record<string, string>; linkUntil: string }
  }

  /** A raw PUT: fetch would correct a length the test means to get wrong. */
  const put = (
    url: string,
    headers: Record<string, string>,
    chunks: Buffer[],
  ): Promise<number> =>
    new Promise((resolve, reject) => {
      const req = http.request(url, { method: 'PUT', headers, agent: false }, (res) => {
        res.resume()
        res.on('end', () => resolve(res.statusCode ?? 0))
      })
      req.on('error', reject)
      for (const chunk of chunks) req.write(chunk)
      req.end()
    })

  const without = (headers: Record<string, string>, name: string): Record<string, string> =>
    Object.fromEntries(Object.entries(headers).filter(([key]) => key !== name))

  const upload = async (uploadId: string, content: Buffer = PDF, org: string = ORG_A): Promise<void> => {
    const link = await sign(uploadId, content, org)
    expect(await put(link.url, link.headers, [content])).to.equal(200)
  }

  const complete = (uploadId: string, copyId: string, content: Buffer = PDF, org: string = ORG_A) =>
    call(
      'complete',
      { connectorId: SOURCE, uploadId, copyId, extension: 'pdf', size: content.length, sha256: hashOf(content) },
      org,
    )

  beforeEach(async () => {
    home = fs.mkdtempSync(path.join(os.tmpdir(), 'kbnode-uploads-home-'))
    sinon.stub(os, 'homedir').returns(home)
    logged = []
    for (const level of ['info', 'warn', 'error', 'debug'] as const) {
      sinon.stub(Logger.prototype, level).callsFake((...args: unknown[]) => {
        logged.push(JSON.stringify(args))
      })
    }

    backend = new FakeBackend()
    await backend.start()
    backend.on('GET', '/api/v1/configurationManager/internal/storageConfig', {
      status: 200,
      body: { storageType: 'local', mountName: MOUNT },
    })
    registerUpstreams({ nodejs: [backend.url] })
    kv = new FakeKeyValueStore()
    kv.values.set(storageEtcdPaths, JSON.stringify({ storageType: 'local' }))

    const tokens = new AuthTokenService(JWT_SECRET, SCOPED_JWT_SECRET)
    const container = new Container()
    const defaults: DefaultStorageConfig = { storageType: 'local', endpoint: backend.url }
    container.bind<KeyValueStoreService>('KeyValueStoreService').toConstantValue(kv as unknown as KeyValueStoreService)
    container.bind<AuthMiddleware>('AuthMiddleware').toConstantValue(new AuthMiddleware(Logger.getInstance(), tokens))
    container.bind<DefaultStorageConfig>('StorageConfig').toConstantValue(defaults)
    container
      .bind<StorageController>('StorageController')
      .toConstantValue(
        new StorageController(defaults, Logger.getInstance(), kv as unknown as KeyValueStoreService, SCOPED_JWT_SECRET),
      )
    sinon.stub(StorageController.prototype, 'uploadSizeLimitBytes').resolves(1024 * 1024)

    rows.clear()
    setDocumentRepository(memoryRepository(rows))

    const app = express()
    // The app's parsers come first, as in app.ts.
    app.use(express.json({ limit: '10mb' }))
    app.use(express.urlencoded({ extended: true }))
    app.use(xssSanitizationMiddleware)
    app.use('/api/v1/document', createStorageRouter(container))
    app.use(ErrorMiddleware.handleError())
    server = http.createServer((req, res) => void app(req, res))
    await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve))
    baseUrl = `http://127.0.0.1:${(server.address() as AddressInfo).port}`
    kv.values.set(
      ENDPOINTS_KEY,
      JSON.stringify({
        cm: { endpoint: backend.url },
        storage: { endpoint: baseUrl },
        frontend: { publicEndpoint: `${baseUrl}/` },
      }),
    )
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

  describe('asking for a link', () => {
    it('signs a link to the public address for 15 minutes and creates nothing', async () => {
      const before = Date.now()
      const link = await sign('u1')

      expect(link.url).to.equal(`${baseUrl}/api/v1/document/ingest-uploads/local`)
      expect(link.headers['Content-Type']).to.equal('application/octet-stream')
      expect(Date.parse(link.linkUntil) - before).to.be.within(890_000, 901_000)
      expect(files()).to.deep.equal([])
      expect(rows.size).to.equal(0)
    })

    it('answers only a service token with the storage scope', async () => {
      const body = { connectorId: SOURCE, uploadId: 'u1', extension: 'pdf', size: 1, sha256: hashOf(PDF) }
      const link = await sign('u1')

      expect((await call('sign', body, ORG_A, null)).status).to.equal(401)
      expect((await call('sign', body, ORG_A, `Bearer ${link.headers['x-upload-token']}`)).status).to.equal(401)
      const otherScope = createHmac('sha256', SCOPED_JWT_SECRET)
      const head = Buffer.from('{"alg":"HS256","typ":"JWT"}').toString('base64url')
      const claims = Buffer.from(JSON.stringify({ orgId: ORG_A, scopes: ['fetch:config'] })).toString('base64url')
      const signature = otherScope.update(`${head}.${claims}`).digest('base64url')
      expect((await call('sign', body, ORG_A, `Bearer ${head}.${claims}.${signature}`)).status).to.equal(401)
    })

    it('signs for the address the server uses only when the body says the server sends the file', async () => {
      const asked: Array<boolean | undefined> = []
      sinon.stub(StorageController.prototype, 'resolveStorageType').resolves('s3')
      sinon.stub(StorageController.prototype, 'initializeStorageAdapter').resolves({
        canKeepUploads: () => true,
        signObjectUrl: async (_key: string, options: { ownUse?: boolean }) => {
          asked.push(options.ownUse)
          return { url: 'https://store.example.test/x', headers: {} }
        },
      } as never)
      const good = { connectorId: SOURCE, uploadId: 'u1', extension: 'pdf', size: 1, sha256: hashOf(PDF) }

      for (const body of [good, { ...good, forServer: false }, { ...good, forServer: true }]) {
        expect((await call('sign', body)).status).to.equal(200)
      }
      expect((await call('sign', { ...good, forServer: 'true' })).status).to.equal(400)

      expect(asked).to.deep.equal([false, false, true])
    })

    it('refuses at the start where storage cannot check and keep what is sent', async () => {
      const signObjectUrl = sinon.stub().resolves({ url: 'https://store.example.test/x', headers: {} })
      const adapter = new StorageServiceAdapter({ signObjectUrl } as unknown as StorageServiceInterface)
      sinon.stub(StorageController.prototype, 'resolveStorageType').resolves('gcs')
      sinon.stub(StorageController.prototype, 'initializeStorageAdapter').resolves(adapter)
      const file = { connectorId: SOURCE, uploadId: 'u1', extension: 'pdf', size: PDF.length, sha256: hashOf(PDF) }

      expect((await call('sign', file)).status).to.equal(501)
      expect((await complete('u1', 'c1')).status).to.equal(501)
      expect(signObjectUrl.called).to.equal(false)
      expect(rows.size).to.equal(0)
    })

    it('knows from its abilities whether a storage can keep uploads', () => {
      const ability = async () => null
      const all = { statUpload: ability, inspectUpload: ability, promoteUpload: ability, removeUpload: ability }
      const keeps = (abilities: object) =>
        new StorageServiceAdapter(abilities as unknown as StorageServiceInterface).canKeepUploads()

      expect(keeps(all)).to.equal(true)
      for (const missing of Object.keys(all)) expect(keeps({ ...all, [missing]: undefined }), missing).to.equal(false)
    })

    it('takes the source code types that have no registered type of their own', async () => {
      const good = { connectorId: SOURCE, size: 1, sha256: hashOf(PDF) }
      for (const extension of ['pyi', 'pyx', 'pxd', 'mts', 'cts', 'scala', 'groovy', 'gradle', 'lua']) {
        const answer = await call('sign', { ...good, uploadId: `code-${extension}`, extension })
        expect(answer.status, extension).to.equal(200)
      }
    })

    it('refuses an org id in the body, ids that could leave a folder, and unknown types', async () => {
      const good = { connectorId: SOURCE, uploadId: 'u1', extension: 'pdf', size: 1, sha256: hashOf(PDF) }
      for (const bad of [
        { ...good, orgId: ORG_B },
        { ...good, connectorId: '..' },
        { ...good, connectorId: `../../${ORG_B}` },
        { ...good, uploadId: 'a/b' },
        { ...good, uploadId: '%2e%2e' },
        { ...good, uploadId: 'a\\b' },
        { ...good, uploadId: '' },
        { ...good, extension: '../pdf' },
        { ...good, size: -1 },
        { ...good, size: 1.5 },
        { ...good, sha256: undefined },
        { ...good, sha256: 'ab' },
      ]) {
        expect((await call('sign', bad)).status, JSON.stringify(bad)).to.equal(400)
      }
      expect((await call('sign', { ...good, extension: 'nosuchtype' })).status).to.equal(415)
      expect((await call('sign', { ...good, size: 1024 * 1024 + 1 })).status).to.equal(413)
      const copy = { ...good, copyId: 'pending' }
      expect((await call('complete', copy)).status).to.equal(400)
      expect((await call('complete', { ...copy, copyId: 'c1', sha256: undefined })).status).to.equal(400)
      expect((await call('delete', { connectorId: SOURCE, uploadId: 'u1', copyId: '..' })).status).to.equal(400)
      expect(files()).to.deep.equal([])
    })

    it('names the address the install is reached at, never one only PipesHub can use', async () => {
      const endpoints = JSON.parse(kv.values.get(ENDPOINTS_KEY) as string) as Row
      delete endpoints.frontend
      kv.values.set(ENDPOINTS_KEY, JSON.stringify(endpoints))
      const before = process.env.FRONTEND_PUBLIC_URL
      try {
        delete process.env.FRONTEND_PUBLIC_URL
        expect((await sign('u1')).url).to.equal(`${localPublicOrigin()}/api/v1/document/ingest-uploads/local`)
        process.env.FRONTEND_PUBLIC_URL = 'https://files.example.test/'
        expect((await sign('u2')).url).to.equal('https://files.example.test/api/v1/document/ingest-uploads/local')
      } finally {
        if (before === undefined) delete process.env.FRONTEND_PUBLIC_URL
        else process.env.FRONTEND_PUBLIC_URL = before
      }
    })
  })

  describe('the local link', () => {
    it('writes the one temporary file of the signing org and source', async () => {
      await upload('u1')

      expect(files()).to.deep.equal([temporary(ORG_A, 'u1')])
      expect(fs.readFileSync(path.join(mount(), temporary(ORG_A, 'u1')))).to.deep.equal(PDF)
      expect(fs.statSync(path.join(mount(), temporary(ORG_A, 'u1'))).mode & 0o777).to.equal(0o600)
    })

    it('accepts an empty file', async () => {
      await upload('u1', Buffer.alloc(0))

      expect((await complete('u1', 'c1', Buffer.alloc(0))).body.status).to.equal('ready')
    })

    it('refuses a missing, changed, expired or borrowed token', async () => {
      const link = await sign('u1')
      const token = link.headers['x-upload-token'] as string
      const [body, signature] = token.split('.') as [string, string]
      const claims = JSON.parse(Buffer.from(body, 'base64url').toString()) as Row
      const moved = Buffer.from(JSON.stringify({ ...claims, orgId: ORG_B })).toString('base64url')
      const flipped = Buffer.from(signature, 'base64url')
      flipped[0] = (flipped[0] as number) ^ 1
      const rawKeyed = `${body}.${createHmac('sha256', SCOPED_JWT_SECRET).update(body).digest('base64url')}`

      for (const [name, value] of Object.entries({
        missing: undefined,
        moved: `${moved}.${signature}`,
        flipped: `${body}.${flipped.toString('base64url')}`,
        truncated: `${body}.${signature.slice(0, 20)}`,
        extra: `${token}.x`,
        unsigned: body,
        rawKeyed,
        serviceToken: scopedStorageServiceJwtGenerator(ORG_A, SCOPED_JWT_SECRET),
      })) {
        const headers: Record<string, string> = { ...link.headers }
        if (value === undefined) delete headers['x-upload-token']
        else headers['x-upload-token'] = value
        expect(await put(link.url, headers, [PDF]), name).to.equal(401)
      }

      const clock = sinon.useFakeTimers({ now: Date.parse(link.linkUntil), toFake: ['Date'] })
      try {
        expect(await put(link.url, link.headers, [PDF])).to.equal(401)
      } finally {
        clock.restore()
      }
      expect(files()).to.deep.equal([])
    })

    it('takes the bytes only as application/octet-stream and with no query', async () => {
      const link = await sign('u1')

      for (const type of ['application/json', 'application/x-www-form-urlencoded', 'text/plain']) {
        expect(await put(link.url, { ...link.headers, 'Content-Type': type }, [PDF]), type).to.be.oneOf([400, 415])
      }
      expect(await put(`${link.url}?uploadId=u2`, link.headers, [PDF])).to.equal(400)
      expect(files()).to.deep.equal([])
    })

    it('refuses more or fewer bytes than were signed, and keeps nothing of them', async () => {
      const link = await sign('u1')
      const chunked = without(link.headers, 'Content-Length')

      expect(await put(link.url, { ...link.headers, 'Content-Length': String(PDF.length + 1) }, [PDF, Buffer.from('!')])).to.equal(413)
      expect(await put(link.url, chunked, [PDF, Buffer.alloc(200_000)])).to.equal(413)
      expect(await put(link.url, chunked, [PDF.subarray(1)])).to.equal(400)
      expect(files()).to.deep.equal([])
    })

    it('refuses other bytes than the signed hash names', async () => {
      const link = await sign('u1')
      const other = Buffer.from(PDF).fill('x', 10)

      expect(await put(link.url, link.headers, [other])).to.equal(400)
      expect(files()).to.deep.equal([])
      expect(await put(link.url, link.headers, [PDF])).to.equal(200)
    })

    for (const level of ['org', 'ingest', 'source', 'upload']) {
      it(`writes nothing through a symlinked ${level} folder, even one that stays inside the storage folder`, async () => {
        const victim = path.join(mount(), ORG_B, 'PipesHub', 'ingest', SOURCE, 'u1')
        fs.mkdirSync(victim, { recursive: true })
        const parts = [ORG_A, 'PipesHub', 'ingest', SOURCE, 'u1']
        const at = { org: 0, ingest: 2, source: 3, upload: 4 }[level] as number
        const linked = path.join(mount(), ...parts.slice(0, at + 1))
        fs.mkdirSync(path.dirname(linked), { recursive: true })
        fs.symlinkSync(path.join(mount(), ORG_B, ...parts.slice(1, at + 1)), linked)
        const link = await sign('u1')

        expect(await put(link.url, link.headers, [PDF])).to.equal(503)
        expect((await complete('u1', 'c1')).status).to.equal(503)
        expect((await call('delete', { connectorId: SOURCE, uploadId: 'u1' })).status).to.equal(503)
        expect(fs.readdirSync(victim)).to.deep.equal([])
      })
    }

    it('replaces a symlink at the file itself instead of writing through it', async () => {
      const outside = path.join(home, 'outside.txt')
      fs.writeFileSync(outside, 'untouched')
      const target = path.join(mount(), temporary(ORG_A, 'u1'))
      fs.mkdirSync(path.dirname(target), { recursive: true })
      fs.symlinkSync(outside, target)

      expect((await complete('u1', 'c0', Buffer.from('untouched'))).status).to.equal(503)
      await upload('u1')

      expect(fs.readFileSync(outside, 'utf8')).to.equal('untouched')
      expect(fs.lstatSync(target).isSymbolicLink()).to.equal(false)
    })

    it('puts no token, key or link in a log line', async () => {
      const link = await sign('u1')
      await put(link.url, link.headers, [PDF])
      await put(link.url, { ...link.headers, 'x-upload-token': `${link.headers['x-upload-token']}x` }, [PDF])
      await complete('u1', 'c1')
      await complete('u9', 'c1')

      const all = logged.join('\n')
      expect(all).to.not.contain((link.headers['x-upload-token'] as string).split('.')[0] as string)
      expect(all).to.not.contain('PipesHub/ingest')
      expect(all).to.not.contain('ingest-uploads/local?')
    })
  })

  describe('completing', () => {
    it('keeps a checked copy that the link cannot change, readable through the storage download', async () => {
      const link = await sign('u1')
      await put(link.url, link.headers, [PDF])

      const done = await complete('u1', 'c1')
      expect(done.body).to.include({ status: 'ready', size: PDF.length })
      const row = rows.get(String(done.body.documentId)) as Row
      expect(row).to.include({ orgId: ORG_A, extension: '.pdf', sizeInBytes: PDF.length })
      expect(row.documentPath).to.equal(`${ORG_A}/PipesHub/ingest/${SOURCE}/u1/c1`)
      // Nothing ties it to the clean-up of connectors.
      expect(row.customMetadata).to.equal(undefined)

      // The link takes only the signed bytes; whatever else reaches the temporary key leaves the copy alone.
      const later = Buffer.from(PDF).fill('z', 10)
      expect(await put(link.url, link.headers, [later])).to.equal(400)
      fs.writeFileSync(path.join(mount(), temporary(ORG_A, 'u1')), later)
      const download = await fetch(`${baseUrl}/api/v1/document/internal/${row._id}/download`, {
        headers: { authorization: `Bearer ${scopedStorageServiceJwtGenerator(ORG_A, SCOPED_JWT_SECRET)}` },
      })
      expect(Buffer.from(await download.arrayBuffer())).to.deep.equal(PDF)

      const again = await complete('u1', 'c1')
      expect(again.body).to.deep.equal(done.body)
      expect(rows.size).to.equal(1)
    })

    it('refuses a missing, wrong-sized or wrong-typed upload and removes what it refused', async () => {
      expect((await complete('u1', 'c1')).body).to.deep.equal({ status: 'not_found' })

      await upload('u2')
      expect((await complete('u2', 'c1', Buffer.alloc(PDF.length - 1))).body).to.deep.equal({ status: 'size_mismatch' })

      const html = Buffer.from('<html>not a pdf at all</html>')
      await upload('u3', html)
      expect((await complete('u3', 'c1', html)).body).to.deep.equal({ status: 'type_mismatch' })

      expect(files()).to.deep.equal([])
      expect(rows.size).to.equal(0)
    })

    it('does not copy an object that is too large', async () => {
      await upload('u1')
      const promote = sinon.spy(LocalStorageAdapter.prototype, 'promoteUpload')

      await complete('u1', 'c1', Buffer.alloc(3))

      expect(promote.called).to.equal(false)
    })

    it('leaves no row or copy when storage fails', async () => {
      await upload('u1')
      sinon.stub(LocalStorageAdapter.prototype, 'promoteUpload').rejects(new Error('disk is gone'))

      expect((await complete('u1', 'c1')).status).to.equal(503)
      expect(rows.size).to.equal(0)
      expect(files()).to.deep.equal([temporary(ORG_A, 'u1')])
    })

    it('answers another org as if nothing were there, and leaves the owner’s files alone', async () => {
      await upload('u1')
      const done = await complete('u1', 'c1')
      const before = files()

      expect((await complete('u1', 'c2', PDF, ORG_B)).body).to.deep.equal({ status: 'not_found' })
      // Even the same copyId is another org's own claim.
      expect((await complete('u1', 'c1', PDF, ORG_B)).body).to.deep.equal({ status: 'not_found' })
      expect((await call('delete', { connectorId: SOURCE, uploadId: 'u1' }, ORG_B)).status).to.equal(200)
      expect((await call('delete', { connectorId: SOURCE, uploadId: 'u1', copyId: 'c1' }, ORG_B)).status).to.equal(200)

      expect(files()).to.deep.equal(before)
      expect(rows.has(String(done.body.documentId))).to.equal(true)
    })
  })

  describe('a copy whose maker does not come back', () => {
    const LEASE_MS = 10 * 60 * 1000
    const folder = `${ORG_A}/PipesHub/ingest/${SOURCE}/u1/c1/`
    const copies = (): string[] => files().filter((f) => f.startsWith(folder))
    const promote = LocalStorageAdapter.prototype.promoteUpload
    let clock: sinon.SinonFakeTimers
    let letGo: () => void

    // A request still held would keep the server open.
    afterEach(() => letGo())

    beforeEach(async () => {
      letGo = () => undefined
      await upload('u1')
      clock = sinon.useFakeTimers({ now: Date.now(), toFake: ['Date'] })
    })

    /** The first copy stops half written, until `goOn` or `fail`; the ones after it run as they are. */
    const stopFirst = () => {
      let goOn!: () => void
      let fail!: (error: Error) => void
      const held = new Promise<void>((resolve, reject) => ([goOn, fail] = [resolve, reject]))
      letGo = goOn
      let begun!: () => void
      const started = new Promise<void>((resolve) => (begun = resolve))
      const stub = sinon.stub(LocalStorageAdapter.prototype, 'promoteUpload').callsFake(async function (this: LocalStorageAdapter, ...args) {
        if (stub.callCount > 1) return promote.apply(this, args)
        const half = path.join(mount(), args[1])
        fs.mkdirSync(path.dirname(half), { recursive: true })
        fs.writeFileSync(half, 'half')
        begun()
        await held
        fs.rmSync(half, { force: true })
        return promote.apply(this, args)
      })
      return { stub, started, goOn, fail }
    }

    const expectOneCopy = (documentId: unknown): void => {
      expect([...rows.keys()]).to.deep.equal([documentId])
      const row = rows.get(String(documentId)) as Row
      expect(copies()).to.have.length(1)
      expect(row.local.localPath).to.match(new RegExp(`${copies()[0]}$`))
      expect(fs.readFileSync(path.join(mount(), copies()[0]!))).to.deep.equal(PDF)
      expect(row.uploadLeaseToken).to.equal(undefined)
    }

    it('is waited for while its time runs, and then the same request makes it anew, by one of two that ask at once', async () => {
      const first = stopFirst()
      const dead = complete('u1', 'c1')
      await first.started

      clock.tick(LEASE_MS - 1000)
      expect((await complete('u1', 'c1')).status).to.equal(409)
      expect(first.stub.callCount).to.equal(1)

      clock.tick(1001)
      const both = await Promise.all([complete('u1', 'c1'), complete('u1', 'c1')])
      const done = both.filter((a) => a.body.status === 'ready')
      expect(done, JSON.stringify(both)).to.not.have.length(0)
      expect(both.every((a) => a.status === 409 || a.body.documentId === done[0]!.body.documentId)).to.equal(true)
      expect(first.stub.callCount).to.equal(2)
      expect((await complete('u1', 'c1')).body).to.deep.equal(done[0]!.body)
      expectOneCopy(done[0]!.body.documentId)

      first.fail(new Error('gone'))
      await dead
    })

    for (const late of ['finishes', 'fails', 'finds other bytes'] as const) {
      it(`that ${late} after another took over changes nothing of the other's`, async () => {
        const first = stopFirst()
        const slow = complete('u1', 'c1')
        await first.started
        clock.tick(LEASE_MS)
        const done = await complete('u1', 'c1')
        expect(done.body.status, JSON.stringify(done)).to.equal('ready')

        if (late === 'finds other bytes') fs.writeFileSync(path.join(mount(), temporary(ORG_A, 'u1')), Buffer.from(PDF).fill('x', 10))
        if (late === 'fails') first.fail(new Error('gone'))
        else first.goOn()

        expect((await slow).status).to.equal(late === 'fails' ? 503 : 409)
        expectOneCopy(done.body.documentId)
        expect(files()).to.include(temporary(ORG_A, 'u1'))
        expect((await complete('u1', 'c1')).body).to.deep.equal(done.body)
      })
    }

    it('that ends while the other is still copying takes neither its row nor its file', async () => {
      const first = stopFirst()
      const slow = complete('u1', 'c1')
      await first.started
      clock.tick(LEASE_MS)
      const inspect = LocalStorageAdapter.prototype.inspectUpload
      let ended = false
      sinon.stub(LocalStorageAdapter.prototype, 'inspectUpload').callsFake(async function (this: LocalStorageAdapter, ...args) {
        if (!ended) {
          ended = true
          first.fail(new Error('gone'))
          await slow
        }
        return inspect.apply(this, args)
      })

      const done = await complete('u1', 'c1')

      expect(done.body.status, JSON.stringify(done)).to.equal('ready')
      expect((await slow).status).to.equal(503)
      expectOneCopy(done.body.documentId)
    })

    it('is made anew at once after a copy that failed and could not be cleaned up either; its file goes with the copy', async () => {
      const first = stopFirst()
      const failing = complete('u1', 'c1')
      await first.started
      const remove = sinon.stub(LocalStorageAdapter.prototype, 'removeUpload').rejects(new Error('no answer'))
      first.fail(new Error('no answer'))
      expect((await failing).status).to.equal(503)
      remove.restore()
      expect(copies()).to.have.length(1)

      const done = await complete('u1', 'c1')

      expect(done.body.status, JSON.stringify(done)).to.equal('ready')
      expect([...rows.keys()]).to.deep.equal([done.body.documentId])
      expect(copies()).to.have.length(2)
      expect((await call('delete', { connectorId: SOURCE, uploadId: 'u1', copyId: 'c1' })).body).to.deep.equal({ deleted: true })
      expect(copies()).to.deep.equal([])
    })

    it('goes with its row when it is deleted, also when the first delete fails', async () => {
      const first = stopFirst()
      const dead = complete('u1', 'c1')
      await first.started
      clock.tick(LEASE_MS)
      expect((await complete('u1', 'c1')).body.status).to.equal('ready')
      const copy = { connectorId: SOURCE, uploadId: 'u1', copyId: 'c1' }
      // Of an attempt no row names any more.
      fs.writeFileSync(path.join(mount(), `${folder}content-0`), 'half')
      for (const step of ['removeUpload', 'deleteTree'] as const) {
        const remove = sinon.stub(LocalStorageAdapter.prototype, step).rejects(new Error('no answer'))
        expect((await call('delete', copy)).status, step).to.equal(503)
        remove.restore()
      }

      expect((await call('delete', copy)).body).to.deep.equal({ deleted: true })

      expect(copies()).to.deep.equal([])
      expect(rows.size).to.equal(0)
      first.goOn()
      expect((await dead).body.status).to.equal('not_found')
      expect(copies()).to.deep.equal([])
    })

    it('is not made anew where the file is kept on the storage used before', async () => {
      const done = await complete('u1', 'c1')
      const row = rows.get(String(done.body.documentId)) as Row
      Object.assign(row, { storageVendor: 's3', s3: { url: 'https://store.example.test/x' } })
      delete row.local
      const before = { ...row }
      clock.tick(LEASE_MS)

      expect((await complete('u1', 'c1')).status).to.equal(409)

      expect(row).to.deep.equal(before)
    })
  })

  describe('an attempt that stops, is taken over, and goes on', () => {
    const LEASE_MS = 10 * 60 * 1000
    const folder = `${ORG_A}/PipesHub/ingest/${SOURCE}/u1/c1/`
    const copies = (): string[] => files().filter((f) => f.startsWith(folder))
    let clock: sinon.SinonFakeTimers
    let release: () => void = () => undefined
    afterEach(() => release())
    beforeEach(async () => {
      release = () => undefined
      await upload('u1')
      clock = sinon.useFakeTimers({ now: Date.now(), toFake: ['Date'] })
    })
    const gate = () => {
      let open!: () => void
      let begun!: () => void
      const opened = new Promise<void>((r) => (open = r))
      const started = new Promise<void>((r) => (begun = r))
      release = open
      return { open, begun, opened, started }
    }
    const P = LocalStorageAdapter.prototype as any
    /** Call number `at` of `name` waits (before or after its work) for the gate. */
    const hook = (target: any, name: string, g: ReturnType<typeof gate>, at: number, side: 'before' | 'after') => {
      const real = target[name]
      let n = 0
      sinon.stub(target, name).callsFake(async function (this: any, ...args: any[]) {
        const me = ++n
        if (me === at && side === 'before') { g.begun(); await g.opened }
        const out = await real.apply(this, args)
        if (me === at && side === 'after') { g.begun(); await g.opened }
        return out
      })
    }
    /** The same request once more is ready, and its row names the only file there is. */
    const sound = async (what: string): Promise<void> => {
      const last = await complete('u1', 'c1')
      expect(last.body.status, `${what}: ${JSON.stringify(last)}`).to.equal('ready')
      expect([...rows.keys()], what).to.deep.equal([last.body.documentId])
      expect(copies(), what).to.have.length(1)
      expect(rows.get(String(last.body.documentId))!.local.localPath, what).to.match(new RegExp(`${copies()[0]}$`))
      expect(fs.readFileSync(path.join(mount(), copies()[0]!))).to.deep.equal(PDF)
    }
    const failOnce = async () => {
      const stat = sinon.stub(P, 'statUpload').rejects(new Error('no answer'))
      expect((await complete('u1', 'c1')).status).to.equal(503)
      stat.restore()
    }
    const points: [string, () => any, string, 'before' | 'after'][] = [
      ['before its copy', () => P, 'promoteUpload', 'before'],
      ['after its copy', () => P, 'promoteUpload', 'after'],
      ['after its check', () => P, 'inspectUpload', 'after'],
      ['before its finish', () => getDocumentRepository(), 'update', 'before'],
    ]
    for (const [where, target, name, side] of points) {
      for (const second of ['succeeds', 'fails, a third succeeds'] as const) {
        it(`first stops ${where}; the second ${second}`, async () => {
          const g = gate()
          hook(target(), name, g, 1, side)
          const slow = complete('u1', 'c1')
          await g.started
          clock.tick(LEASE_MS + 1)
          if (second !== 'succeeds') await failOnce()
          const good = await complete('u1', 'c1')
          expect(good.body.status, JSON.stringify(good)).to.equal('ready')
          g.open()
          const late = await slow
          await sound(`first stops ${where}, second ${second}, first ends ${late.status} ${late.body.status ?? ''}`)
        })
      }
    }
    for (const second of ['succeeds', 'fails, a third succeeds'] as const) {
      it(`first stops in its clean-up; the second ${second}`, async () => {
        const g = gate()
        const promote = P.promoteUpload
        let n = 0
        sinon.stub(P, 'promoteUpload').callsFake(async function (this: any, ...a: any[]) {
          if (++n === 1) throw new Error('no answer')
          return promote.apply(this, a)
        })
        hook(P, 'removeUpload', g, 1, 'before')
        const slow = complete('u1', 'c1')
        await g.started
        clock.tick(LEASE_MS + 1)
        if (second !== 'succeeds') await failOnce()
        const good = await complete('u1', 'c1')
        expect(good.body.status, JSON.stringify(good)).to.equal('ready')
        g.open()
        const late = await slow
        await sound(`first stops in its clean-up, second ${second}, first ends ${late.status}`)
      })
    }
    it('the finish is stored but its answer is lost', async () => {
      const repo = getDocumentRepository() as any
      const real = repo.update
      const s = sinon.stub(repo, 'update').callsFake(async (...a: any[]) => { await real(...a); throw new Error('connection lost') })
      const first = await complete('u1', 'c1')
      s.restore()
      await sound(`finish stored, answer lost (${first.status})`)
    })
    it('five ask at once after the time is over', async () => {
      const g = gate()
      hook(P, 'promoteUpload', g, 1, 'before')
      const slow = complete('u1', 'c1')
      await g.started
      clock.tick(LEASE_MS + 1)
      const all = await Promise.all([1, 2, 3, 4, 5].map(() => complete('u1', 'c1')))
      g.open()
      await slow
      expect(all.every((a) => a.status === 409 || a.body.status === 'ready')).to.equal(true)
      await sound(`five at once ${all.map((a) => `${a.status}${a.body.status ?? ''}`).join(' ')}`)
    })
  })

  describe('what is kept and what is left', () => {
    /** A send that stays open one byte short, until `finish` or `abort`. */
    const held = (url: string, headers: Record<string, string>, content: Buffer = PDF) => {
      const req = http.request(url, { method: 'PUT', headers, agent: false })
      const answer = new Promise<{ status: number; retryAfter?: string }>((resolve) => {
        req.on('response', (res) => {
          res.resume()
          resolve({ status: res.statusCode ?? 0, retryAfter: res.headers['retry-after'] })
        })
        req.on('error', () => resolve({ status: 0 }))
      })
      req.write(content.subarray(0, content.length - 1))
      return {
        answer,
        finish: () => req.end(content.subarray(content.length - 1)),
        abort: () => req.destroy(),
      }
    }
    const staged = (): string[] => files().filter((f) => f.endsWith('.tmp'))
    const until = async (check: () => boolean | Promise<boolean>): Promise<void> => {
      for (let i = 0; i < 200; i++) {
        if (await check()) return
        await new Promise((resolve) => setTimeout(resolve, 10))
      }
      expect.fail('not true in time')
    }

    it('keeps the copy only when it matches the declared hash', async () => {
      await upload('u1')
      // The object at the temporary key is another one of the same size and type.
      fs.writeFileSync(path.join(mount(), temporary(ORG_A, 'u1')), Buffer.from(PDF).fill('x', 10))

      expect((await complete('u1', 'c1')).body).to.deep.equal({ status: 'hash_mismatch' })
      expect(files()).to.deep.equal([])
      expect(rows.size).to.equal(0)
    })

    it('removes what the store will not hand over as uploaded bytes', async () => {
      await upload('u1')
      // What a provider answers for an object that holds no bytes sent to it.
      sinon.stub(LocalStorageAdapter.prototype, 'promoteUpload').resolves(null as never)

      expect((await complete('u1', 'c1')).body).to.deep.equal({ status: 'hash_mismatch' })
      expect(files()).to.deep.equal([])
      expect(rows.size).to.equal(0)
    })

    it('leaves no file when the copy is deleted while it is being made', async () => {
      await upload('u1')
      const promote = LocalStorageAdapter.prototype.promoteUpload
      const remove = LocalStorageAdapter.prototype.deleteTree
      let copying!: () => void
      const started = new Promise<void>((resolve) => (copying = resolve))
      let goOn!: () => void
      const resume = new Promise<void>((resolve) => (goOn = resolve))
      sinon.stub(LocalStorageAdapter.prototype, 'promoteUpload').callsFake(async function (this: LocalStorageAdapter, ...args) {
        copying()
        await resume
        return promote.apply(this, args)
      })
      const completing = complete('u1', 'c1')
      await started
      // The delete has removed the folder, not yet there, and the copy lands before it goes on.
      sinon.stub(LocalStorageAdapter.prototype, 'deleteTree').callsFake(async function (this: LocalStorageAdapter, folder) {
        const answer = await remove.call(this, folder)
        goOn()
        await completing
        return answer
      })
      const deleted = await call('delete', { connectorId: SOURCE, uploadId: 'u1', copyId: 'c1' })

      expect(deleted.body).to.deep.equal({ deleted: true })
      await completing
      expect(rows.size).to.equal(0)
      expect(files()).to.deep.equal([temporary(ORG_A, 'u1')])
    })

    it('takes one send at a time for a link, and the next one once that is over', async () => {
      const link = await sign('u1')
      const first = held(link.url, link.headers)
      await until(() => staged().length === 1)

      const others = Array.from({ length: 39 }, () => held(link.url, link.headers))
      for (const other of others) {
        const answer = await other.answer
        expect(answer.status).to.equal(429)
        expect(Number(answer.retryAfter)).to.be.greaterThan(0)
        other.abort()
      }
      expect(staged()).to.have.length(1)

      first.finish()
      expect((await first.answer).status).to.equal(200)
      expect(await put(link.url, link.headers, [PDF])).to.equal(200)

      const cut = held(link.url, link.headers)
      await until(() => staged().length === 1)
      cut.abort()
      // The file goes before the link is free again: until then a send is told to try again.
      let status = 0
      await until(async () => (status = await put(link.url, link.headers, [PDF])) !== 429)
      expect(status).to.equal(200)
      expect(staged()).to.have.length(0)
    })

    it('takes only so many sends of one org at once, whatever another org does', async () => {
      const links = []
      for (let i = 0; i < 9; i++) links.push(await sign(`u${i}`))
      const open = links.slice(0, 8).map((link) => held(link.url, link.headers))
      await until(() => staged().length === 8)

      expect(await put(links[8]!.url, links[8]!.headers, [PDF])).to.equal(429)
      await upload('u1', PDF, ORG_B)

      for (const one of open) one.finish()
      for (const one of open) expect((await one.answer).status).to.equal(200)
      expect(await put(links[8]!.url, links[8]!.headers, [PDF])).to.equal(200)
    })

    it('turns a second send away before looking anything up', async () => {
      const link = await sign('u1')
      const first = held(link.url, link.headers)
      await until(() => staged().length === 1)
      const lookup = sinon.spy(StorageController.prototype, 'resolveStorageType')

      for (const headers of [link.headers, { ...link.headers, 'Content-Type': 'text/plain' }]) {
        expect(await put(link.url, headers, [PDF])).to.equal(429)
      }
      expect(lookup.called).to.equal(false)

      first.finish()
      expect((await first.answer).status).to.equal(200)
    })

    it('keeps the free-space floor with the sends still arriving', async () => {
      // Room for one file above the floor, whatever is being written.
      sinon.stub(fs.promises, 'statfs').resolves({ bavail: UPLOAD_MIN_FREE_BYTES + PDF.length, bsize: 1 } as never)
      const one = await sign('u1')
      const two = await sign('u2')
      const first = held(one.url, one.headers)
      await until(() => staged().length === 1)

      expect(await put(two.url, two.headers, [PDF])).to.equal(503)
      first.finish()
      expect((await first.answer).status).to.equal(200)
      expect(await put(two.url, two.headers, [PDF])).to.equal(200)
    })

    it('takes nothing when the disk is nearly full', async () => {
      const link = await sign('u1')
      sinon.stub(fs.promises, 'statfs').resolves({ bavail: 1024, bsize: 1024 } as never)

      expect(await put(link.url, link.headers, [PDF])).to.equal(503)
      expect(files()).to.deep.equal([])
    })
  })

  describe('deleting', () => {
    it('removes the temporary file, or one copy with its document, and can be repeated', async () => {
      await upload('u1')
      await complete('u1', 'c1')
      const stray = path.join(mount(), path.dirname(temporary(ORG_A, 'u1')), '.left-by-a-crash.tmp')
      fs.writeFileSync(stray, 'half')

      expect((await call('delete', { connectorId: SOURCE, uploadId: 'u1' })).body).to.deep.equal({ deleted: true })
      expect(files()).to.have.length(1)
      expect(files()[0]).to.match(new RegExp(`^${ORG_A}/PipesHub/ingest/${SOURCE}/u1/c1/content-[^/]+$`))
      expect(rows.size).to.equal(1)

      for (let i = 0; i < 2; i++) {
        expect((await call('delete', { connectorId: SOURCE, uploadId: 'u1', copyId: 'c1' })).status).to.equal(200)
      }
      expect(files()).to.deep.equal([])
      expect(rows.size).to.equal(0)
    })

    describe('on a storage that cannot keep uploads', () => {
      const file = { connectorId: SOURCE, uploadId: 'u1' }
      const copy = { ...file, copyId: 'c1' }
      const use = (abilities: object): void => {
        sinon.stub(StorageController.prototype, 'resolveStorageType').resolves('gcs')
        sinon
          .stub(StorageController.prototype, 'initializeStorageAdapter')
          .resolves(new StorageServiceAdapter(abilities as unknown as StorageServiceInterface))
      }
      const hold = (storageVendor: string): void => {
        const documentPath = `${ORG_A}/PipesHub/ingest/${SOURCE}/u1/c1`
        rows.set('d1', { _id: 'd1', orgId: ORG_A, storageVendor, documentPath })
      }

      beforeEach(async () => {
        // The folder a real copy's row names.
        await upload('u1')
        await complete('u1', 'c1')
        const [row] = [...rows.values()]
        expect(row!.documentPath).to.equal(`${ORG_A}/PipesHub/ingest/${SOURCE}/u1/c1`)
        rows.clear()
      })

      it('deletes a copy that is there, and one that is gone, with its document', async () => {
        const deleteTree = sinon.stub().resolves()
        use({ deleteObjects: sinon.stub().resolves(), deleteTree })
        hold('gcs')

        for (let i = 0; i < 2; i++) {
          expect(await call('delete', copy)).to.deep.equal({ status: 200, body: { deleted: true } })
        }
        expect(deleteTree.firstCall.args).to.deep.equal([`${ORG_A}/PipesHub/ingest/${SOURCE}/u1/c1`])
        expect(rows.size).to.equal(0)
      })

      it('says that a file of the storage used before is not deleted, and keeps the row that names it', async () => {
        use({ deleteObjects: sinon.stub().resolves(), deleteTree: sinon.stub().resolves() })
        hold('s3')

        expect((await call('delete', copy)).body).to.deep.equal({ deleted: false })
        expect((await call('delete', file)).body).to.deep.equal({ deleted: false })
        expect(rows.size).to.equal(1)
      })

      it('answers 503 when the delete fails', async () => {
        const refuse = sinon.stub().rejects(new Error('no access'))
        use({ deleteObjects: refuse, deleteTree: refuse })

        expect((await call('delete', copy)).status).to.equal(503)
        expect((await call('delete', file)).status).to.equal(503)
      })

      it('never says deleted where nothing can be deleted', async () => {
        use({})
        hold('gcs')

        expect((await call('delete', copy)).body).to.deep.equal({ deleted: false })
        expect((await call('delete', file)).body).to.deep.equal({ deleted: false })
        expect(rows.size).to.equal(1)
      })
    })
  })
})

describe('Signed uploads: the local link and the first-bytes check', () => {
  const key = Buffer.alloc(32, 7)
  const link = { orgId: ORG_A, connectorId: SOURCE, uploadId: 'u1', size: 3, sha256: 'a'.repeat(64), expires: 1000 }

  it('reads back what it signed until its time, under the same key only', () => {
    const token = signUploadLink(key, link)

    expect(readUploadLink(key, token, 999_999)).to.deep.equal(link)
    expect(readUploadLink(key, token, 1_000_000)).to.equal(null)
    expect(readUploadLink(Buffer.alloc(32, 8), token, 0)).to.equal(null)
  })

  it('knows the first bytes of common types and lets other types through', () => {
    const fits = (ext: string, mime: string, bytes: string | Buffer) => fitsType(ext, mime, Buffer.from(bytes))

    expect(fits('pdf', 'application/pdf', 'junk%PDF-1.7')).to.equal(true)
    expect(fits('pdf', 'application/pdf', 'MZ\x90\x00')).to.equal(false)
    expect(fits('png', 'image/png', Buffer.from('89504e470d0a1a0a00', 'hex'))).to.equal(true)
    expect(fits('png', 'image/png', 'GIF89a')).to.equal(false)
    expect(fits('docx', 'application/x', 'PK\x03\x04rest')).to.equal(true)
    // Saved with a password, a .docx is an OLE2 file.
    expect(fits('docx', 'application/x', Buffer.from('d0cf11e0a1b11ae100', 'hex'))).to.equal(true)
    expect(fits('docx', 'application/x', '%PDF-')).to.equal(false)
    expect(fits('txt', 'text/plain', 'plain')).to.equal(true)
    expect(fits('txt', 'text/plain', 'bin\x00ary')).to.equal(false)
    expect(fits('csv', 'text/csv', Buffer.from('fffe61002c00', 'hex'))).to.equal(true)
    expect(fits('bin', 'application/octet-stream', '\x00\x01')).to.equal(true)
    expect(fits('pdf', 'application/pdf', '')).to.equal(true)
  })
})

describe('LocalStorageAdapter.writeUpload', () => {
  const hashOf = (content: Buffer): string => createHash('sha256').update(content).digest('hex')
  let home: string
  let adapter: LocalStorageAdapter
  const key = `${ORG_A}/PipesHub/ingest/${SOURCE}/u1/pending`

  beforeEach(() => {
    home = fs.mkdtempSync(path.join(os.tmpdir(), 'kbnode-uploads-adapter-'))
    sinon.stub(os, 'homedir').returns(home)
    adapter = new LocalStorageAdapter({ mountName: MOUNT, baseUrl: 'http://localhost' })
  })

  afterEach(() => {
    sinon.restore()
    fs.rmSync(home, { recursive: true, force: true })
  })

  const left = (): string[] =>
    (fs.readdirSync(home, { recursive: true }) as string[]).filter((p) => fs.statSync(path.join(home, p)).isFile())

  it('stops reading as soon as the signed size is passed', async () => {
    let produced = 0
    const source = Readable.from(
      (function* () {
        while (produced < 10_000) {
          produced++
          yield Buffer.alloc(64 * 1024)
        }
      })(),
      { objectMode: false },
    )

    expect(await adapter.writeUpload(key, source, { size: 64 * 1024, sha256: hashOf(PDF), minFreeBytes: 0, notAfter: Date.now() + 60_000 })).to.equal('too_large')
    expect(produced).to.be.lessThan(20)
    expect(left()).to.deep.equal([])
  })

  it('stores nothing when the link runs out while the bytes are still arriving', async () => {
    const source = new Readable({ read() {} })
    source.push(Buffer.from('ab'))

    expect(await adapter.writeUpload(key, source, { size: 4, sha256: hashOf(PDF), minFreeBytes: 0, notAfter: Date.now() + 50 })).to.equal('expired')
    expect(left()).to.deep.equal([])
  })

  it('says so when the link runs out before the first byte is read', async () => {
    const source = new Readable({ read() {} })

    expect(await adapter.writeUpload(key, source, { size: 4, sha256: hashOf(PDF), minFreeBytes: 0, notAfter: Date.now() - 1 })).to.equal('expired')
    expect(left()).to.deep.equal([])
  })

  it('says the link ran out even when its timer fires before the clock gets there', async () => {
    const now = Date.now()
    sinon.stub(Date, 'now').returns(now)
    const source = new Readable({ read() {} })
    source.push(Buffer.from('ab'))

    expect(await adapter.writeUpload(key, source, { size: 4, sha256: hashOf(PDF), minFreeBytes: 0, notAfter: now + 20 })).to.equal('expired')
    expect(left()).to.deep.equal([])
  })

  it('refuses a key that steps out of its folder', async () => {
    for (const bad of ['../x', `${ORG_A}/../../x`, '/etc/x', `${ORG_A}//x`, `${ORG_A}/a\\..\\b`]) {
      const outcome = await adapter
        .writeUpload(bad, Readable.from([Buffer.from('a')]), { size: 1, sha256: hashOf(PDF), minFreeBytes: 0, notAfter: Date.now() + 60_000 })
        .catch((error: unknown) => (error as Error).constructor.name)
      expect(outcome, bad).to.equal('StorageValidationError')
    }
    expect(left()).to.deep.equal([])
  })
})

describe('fitsType and a name every object has', () => {
  it('judges such a file by its media type alone', () => {
    for (const name of ['constructor', '__proto__', 'valueof', 'tostring']) {
      expect(fitsType(name, 'text/plain', Buffer.from([0, 1])), name).to.equal(false)
    }
  })
})
