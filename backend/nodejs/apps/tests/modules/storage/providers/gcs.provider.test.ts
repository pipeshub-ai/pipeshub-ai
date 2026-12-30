import { execFile } from 'child_process'
import 'reflect-metadata'
import { createHash, generateKeyPairSync } from 'crypto'
import { tmpdir } from 'os'
import { createServer, type IncomingMessage, type Server, type ServerResponse } from 'http'
import type { AddressInfo } from 'net'
import { Readable, Writable } from 'stream'
import { inspect, promisify } from 'util'
import { expect } from 'chai'
import sinon from 'sinon'
import nock from 'nock'
import axios from 'axios'
import { Bucket, File, Storage } from '@google-cloud/storage'
import { gcpMetadata, GoogleAuth, PassThroughClient } from 'google-auth-library'
import GoogleCloudStorageAdapter from '../../../../src/modules/storage/providers/gcs.provider'
import { temporarySigningStatus, endRequestsAtDeadline, gcsClient, gcsRequestDeadline, gcsUploadRetry, parseServiceAccountKey, readGcsObject, writeGcsObject } from '../../../../src/modules/storage/utils/gcs-client.util'
import { checkGcsAccess, gcsCheckMessage } from '../../../../src/modules/storage/utils/gcs-health-check.util'
import {
  MultipartUploadError,
  StorageConfigurationError,
  StorageDownloadError,
  StorageError,
  StorageUrlParseError,
  StorageValidationError,
} from '../../../../src/libs/errors/storage.errors'
import { Logger } from '../../../../src/libs/services/logger.service'

const { privateKey } = generateKeyPairSync('rsa', {
  modulusLength: 2048,
  privateKeyEncoding: { type: 'pkcs8', format: 'pem' },
  publicKeyEncoding: { type: 'spki', format: 'pem' },
})
const KEY = JSON.stringify({
  type: 'service_account',
  project_id: 'proj',
  client_email: 'sa@proj.iam.gserviceaccount.com',
  private_key: privateKey,
  token_uri: 'https://attacker.example/token',
})
const SETTINGS = { bucketName: 'bucket', authMethod: 'serviceAccountKey', serviceAccountKey: KEY }

const vendorError = (message: string, code?: number): Error =>
  Object.assign(new Error(message), code === undefined ? {} : { code })

const md5Base64 = Buffer.from('0123456789abcdef').toString('base64')
const md5Hex = Buffer.from('0123456789abcdef').toString('hex')

function fakeClient(file: Record<string, sinon.SinonStub>, bucketExtra: object = {}) {
  const fileOf = sinon.stub().returns(file)
  const bucket = { file: fileOf, ...bucketExtra }
  return { client: { bucket: sinon.stub().returns(bucket) } as unknown as Storage, fileOf }
}

const documentAt = (url: string) => ({ gcs: { url } }) as never
const STORED = 'https://storage.googleapis.com/bucket/a%20b/c.pdf'

// chai-as-promised is not wired into this suite, so assert rejections by hand.
const rejection = async (promise: Promise<unknown>): Promise<unknown> =>
  promise.then(
    () => expect.fail('expected a rejection'),
    (error: unknown) => error,
  )

describe('GoogleCloudStorageAdapter', () => {
  afterEach(() => { sinon.restore() })

  it('signs a V4 download link offline with the key, capped at one hour', async () => {
    const adapter = new GoogleCloudStorageAdapter(SETTINGS)

    const { data } = await adapter.getSignedUrl(documentAt(STORED), undefined, 'report', 30 * 86400)

    const url = new URL(data as string)
    expect(url.host).to.equal('storage.googleapis.com')
    expect(decodeURIComponent(url.pathname)).to.equal('/bucket/a b/c.pdf')
    expect(url.searchParams.get('X-Goog-Algorithm')).to.equal('GOOG4-RSA-SHA256')
    expect(url.searchParams.get('X-Goog-Credential')).to.include('sa@proj.iam.gserviceaccount.com')
    expect(Number(url.searchParams.get('X-Goog-Expires'))).to.be.within(3590, 3600)
    expect(url.searchParams.get('response-content-disposition')).to.include('attachment')
  })

  it('caps a link signed with the server identity at one hour', async () => {
    const getSignedUrl = sinon.stub().resolves(['https://signed'])
    const adapter = new GoogleCloudStorageAdapter(
      { bucketName: 'bucket', authMethod: 'applicationDefault' },
      fakeClient({ getSignedUrl }).client,
    )

    await adapter.getSignedUrl(documentAt(STORED), undefined, 'report', 7 * 86400)

    const remaining = getSignedUrl.firstCall.args[0].expires - Date.now()
    expect(remaining).to.be.within(3600_000 - 5000, 3600_000)
  })

  it('signs a create-only upload with the generation condition', async () => {
    const adapter = new GoogleCloudStorageAdapter(SETTINGS)

    const signed = await adapter.signObjectUrl('k/x', { method: 'PUT', expiresInSeconds: 60, ifAbsent: true } as never)

    expect(signed.headers).to.deep.equal({
      'Content-Type': 'application/octet-stream',
      'x-goog-if-generation-match': '0',
    })
    expect(new URL(signed.url).searchParams.get('X-Goog-SignedHeaders')).to.include('x-goog-if-generation-match')
  })

  it('turns a matching ETag into the generation, and a stale one into a condition that cannot hold', async () => {
    const file = {
      getMetadata: sinon.stub().resolves([{ md5Hash: md5Base64, generation: '42' }]),
      getSignedUrl: sinon.stub().resolves(['https://signed']),
    }
    const adapter = new GoogleCloudStorageAdapter(SETTINGS, fakeClient(file).client)
    const sign = (ifMatch: string) =>
      adapter.signObjectUrl('k', { method: 'PUT', expiresInSeconds: 60, ifMatch } as never)

    expect((await sign(`"${md5Hex}"`)).headers['x-goog-if-generation-match']).to.equal('42')
    expect((await sign('other')).headers['x-goog-if-generation-match']).to.equal('1')
  })

  it('treats a missing object as absent and a missing bucket as a failure', async () => {
    const getMetadata = sinon.stub()
    getMetadata.onFirstCall().rejects(vendorError('No such object: bucket/k', 404))
    getMetadata.onSecondCall().rejects(vendorError('The specified bucket does not exist.', 404))
    const adapter = new GoogleCloudStorageAdapter(SETTINGS, fakeClient({ getMetadata }).client)

    expect(await adapter.objectExistsAtPath('k')).to.equal(false)
    const error = (await rejection(adapter.objectExistsAtPath('k'))) as StorageDownloadError
    expect(error.metadata).to.include({ statusCode: 404 })
  })

  it('keeps the vendor text out of its errors', async () => {
    const createReadStream = sinon.stub().callsFake(() =>
      new Readable({ read() { this.destroy(vendorError('secret bucket path', 403)) } }))
    const adapter = new GoogleCloudStorageAdapter(SETTINGS, fakeClient({ createReadStream }).client)

    await adapter.getBufferFromStorageService(documentAt(STORED)).then(
      () => expect.fail(),
      (error: StorageDownloadError) => {
        expect(error).to.be.instanceOf(StorageDownloadError)
        expect(error.metadata).to.include({ statusCode: 403 })
        expect(error.message).to.not.include('secret')
        expect(JSON.stringify(error.metadata)).to.not.include('secret')
      },
    )
  })

  it('deletes only the version the caller saw', async () => {
    const remove = sinon.stub().resolves()
    remove.onSecondCall().rejects(vendorError('conditionNotMet', 412))
    const file = {
      getMetadata: sinon.stub().resolves([{ md5Hash: md5Base64, generation: '7' }]),
      delete: remove,
    }
    const adapter = new GoogleCloudStorageAdapter(SETTINGS, fakeClient(file).client)

    const result = await adapter.deleteObjectsIfMatch([
      { key: 'kept', etag: md5Hex },
      { key: 'raced', etag: md5Hex },
      { key: 'stale', etag: 'old' },
    ])

    expect(remove.firstCall.args[0]).to.deep.equal({ ifGenerationMatch: 7 })
    expect(result.changed).to.have.members(['raced', 'stale'])
  })

  for (const url of [
    'https://storage.googleapis.com/other/a.pdf',
    'https://attacker.example/bucket/a.pdf',
    'https://storage.googleapis.com/bucket/',
  ]) {
    it(`refuses the URL ${url}`, async () => {
      const adapter = new GoogleCloudStorageAdapter(SETTINGS, fakeClient({}).client)

      await adapter.getSignedUrl(documentAt(url)).then(
        () => expect.fail(),
        (error: Error) => expect(error).to.be.instanceOf(StorageUrlParseError),
      )
    })
  }

  // Google stores such a name as written; URL parsing would turn it into another object's.
  for (const key of ['org1/PipesHub/a/../../../org2/x', 'a/./b', '../x']) {
    it(`reads back exactly the stored object ${key}`, async () => {
      const file = { createReadStream: sinon.stub().callsFake(() => Readable.from([Buffer.from('x')])) }
      const { client, fileOf } = fakeClient(file)
      const adapter = new GoogleCloudStorageAdapter(SETTINGS, client)

      await adapter.getBufferFromStorageService(documentAt(adapter.getObjectUrl(key)))

      expect(fileOf.lastCall.args[0]).to.equal(key)
    })

    it(`refuses to write or sign a link to ${key}`, async () => {
      const createWriteStream = sinon.stub()
      const getSignedUrl = sinon.stub().resolves(['https://signed'])
      const adapter = new GoogleCloudStorageAdapter(SETTINGS, fakeClient({ createWriteStream, getSignedUrl }).client)

      for (const call of [
        () => adapter.generatePresignedUrlForDirectUpload(key),
        () => adapter.uploadDocumentToStorageService({ buffer: Buffer.from('x'), documentPath: key, mimeType: 'text/plain' } as never),
        () => adapter.copyObject('k', key),
      ]) {
        expect(await rejection(call())).to.be.instanceOf(StorageValidationError)
      }
      expect(createWriteStream.called).to.equal(false)
      expect(getSignedUrl.called).to.equal(false)
    })
  }

  it('refuses a key file whose key cannot sign RS256', () => {
    const { privateKey: ec } = generateKeyPairSync('ec', {
      namedCurve: 'P-256',
      privateKeyEncoding: { type: 'pkcs8', format: 'pem' },
      publicKeyEncoding: { type: 'spki', format: 'pem' },
    })

    expect(parseServiceAccountKey(JSON.stringify({ ...JSON.parse(KEY), private_key: ec }))).to.equal(null)
  })

  // One object written twice with the same bytes: the MD5, and so the ETag, stays; the generation moves.
  const rewritten = () => {
    let generation = 7
    const file = {
      getMetadata: sinon.stub().callsFake(async () => [{ md5Hash: md5Base64, generation: String(generation) }]),
      delete: sinon.stub().callsFake(async (options: { ifGenerationMatch: number }) => {
        if (options.ifGenerationMatch !== generation) throw vendorError('conditionNotMet', 412)
      }),
      getSignedUrl: sinon.stub().resolves(['https://signed']),
    }
    const getFiles = sinon.stub().resolves([[{ name: 'p/a', metadata: { md5Hash: md5Base64, generation: '7' } }], null])
    const adapter = new GoogleCloudStorageAdapter(SETTINGS, fakeClient(file, { getFiles }).client)
    return { adapter, file, rewrite: () => { generation = 8 } }
  }

  it('keeps an object written again with the same bytes after it was listed', async () => {
    const { adapter, file, rewrite } = rewritten()
    const [listed] = (await adapter.listObjects('p/', { limit: 10 })).objects
    rewrite()

    const result = await adapter.deleteObjectsIfMatch([{ key: 'p/a', etag: listed!.etag! }])

    expect(result).to.deep.equal({ changed: ['p/a'] })
    expect(file.delete.firstCall.args[0]).to.deep.equal({ ifGenerationMatch: 7 })
  })

  it('signs a write over the listed generation, not a later one with the same bytes', async () => {
    const { adapter, rewrite } = rewritten()
    const [listed] = (await adapter.listObjects('p/', { limit: 10 })).objects
    rewrite()

    const signed = await adapter.signObjectUrl('p/a', { method: 'PUT', expiresInSeconds: 60, ifMatch: listed!.etag } as never)

    expect(signed.headers['x-goog-if-generation-match']).to.equal('7')
  })

  it('starts no delete once its deadline has passed', async () => {
    const remove = sinon.stub().resolves()
    const getMetadata = sinon.stub().resolves([{ md5Hash: md5Base64, generation: '7' }])
    const adapter = new GoogleCloudStorageAdapter(SETTINGS, fakeClient({ getMetadata, delete: remove }).client)
    adapter.callDeadlineMs = 20
    // Working out the ETag can take a read of its own, after the metadata was in time.
    sinon.stub(adapter as unknown as { etagOf: () => Promise<string> }, 'etagOf').callsFake(async () => {
      await new Promise((resolve) => setTimeout(resolve, 60))
      return md5Hex
    })

    expect(await rejection(adapter.deleteObjectsIfMatch([{ key: 'k', etag: md5Hex }]))).to.be.instanceOf(StorageError)
    await new Promise((resolve) => setTimeout(resolve, 90))

    expect(remove.called).to.equal(false)
  })

  it('sends a file above 1 MiB as a resumable upload, which shows its progress', async () => {
    const createWriteStream = sinon.stub().callsFake(() => new Writable({ write: (_c, _e, done) => done() }))
    const file = { createWriteStream, getMetadata: sinon.stub().rejects(vendorError('No such object: bucket/x', 404)) }
    const adapter = new GoogleCloudStorageAdapter(SETTINGS, fakeClient(file).client)

    await adapter.uploadDocumentToStorageService({
      buffer: Buffer.alloc(1024 * 1024 + 1), documentPath: 'k', mimeType: 'text/plain',
    } as never)

    expect(createWriteStream.firstCall.args[0]).to.include({ resumable: true })
  })

  // Nothing shows whether an upload this small is moving: the buffers on the way take all of it at once.
  const answeredAfter = async (seconds: number) => {
    const clock = sinon.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    let answer: (() => void) | undefined
    const file = {
      getMetadata: sinon.stub().rejects(vendorError('No such object: bucket/k', 404)),
      createWriteStream: () => new Writable({
        write: (_chunk, _encoding, done) => done(),
        final: (done) => { answer = done },
      }),
    } as unknown as File
    const outcome = writeGcsObject(file, Buffer.alloc(1024 * 1024), { resumable: false }).then(
      () => 'written',
      (error: Error) => error.name,
    )
    for (let i = 0; i < 100 && !answer; i += 1) await new Promise((resolve) => setImmediate(resolve))
    await clock.tickAsync(seconds * 1000)
    answer!()
    return outcome
  }

  it('waits for 1 MiB sent at 16 KiB/s', async () => {
    expect(await answeredAfter(64)).to.equal('written')
  })

  it('does not wait for ever for an upload that is never answered', async () => {
    sinon.stub(gcsUploadRetry, 'attempts').value(1)

    expect(await answeredAfter(95)).to.equal('TimeoutError')
  })

  it('writes the whole buffer in one request, with its type', async () => {
    const written: Buffer[] = []
    const createWriteStream = sinon.stub().callsFake(() =>
      new Writable({ write: (chunk, _encoding, done) => { written.push(chunk); done() } }))
    const file = { createWriteStream, getMetadata: sinon.stub().rejects(vendorError('No such object: bucket/x', 404)) }
    const adapter = new GoogleCloudStorageAdapter(SETTINGS, fakeClient(file).client)

    const { data } = await adapter.uploadDocumentToStorageService({
      buffer: Buffer.from('hello'), documentPath: 'a b/c.txt', mimeType: 'text/plain',
    } as never)

    expect(Buffer.concat(written).toString()).to.equal('hello')
    expect(createWriteStream.firstCall.args[0]).to.deep.equal({
      contentType: 'text/plain', resumable: false, preconditionOpts: { ifGenerationMatch: 0 },
    })
    expect(data).to.equal('https://storage.googleapis.com/bucket/a%20b/c.txt')
  })

  it('deletes a page of a folder before it lists the next', async () => {
    // The list of a large connector's folder alone would fill the heap.
    const steps: string[] = []
    const stored = (name: string) => ({
      name,
      delete: async () => { steps.push(`delete ${name}`) },
    })
    const getFiles = async ({ prefix, pageToken }: { prefix: string; pageToken?: string }) => {
      steps.push(`list ${prefix} ${pageToken ?? 'from the start'}`)
      return pageToken === undefined
        ? [[stored('dir/a'), stored('dir/b')], { pageToken: 'after-b' }]
        : [[stored('dir/c')], null]
    }
    const bucket = { file: stored, getFiles }
    const client = { bucket: () => bucket } as unknown as Storage

    await new GoogleCloudStorageAdapter(SETTINGS, client).deleteTree('dir')

    expect(steps).to.deep.equal([
      'list dir/ from the start', 'delete dir/a', 'delete dir/b', 'list dir/ after-b', 'delete dir/c', 'delete dir',
    ])
  })

  it('lists one page and returns its cursor', async () => {
    const getFiles = sinon.stub().resolves([[{ name: 'p/a', metadata: { size: '3', md5Hash: md5Base64 } }], { pageToken: 'n' }])
    const adapter = new GoogleCloudStorageAdapter(SETTINGS, fakeClient({}, { getFiles }).client)

    const page = await adapter.listObjects('p/', { limit: 1 })

    expect(page).to.deep.equal({ objects: [{ key: 'p/a', size: 3, lastModifiedMs: 0, etag: md5Hex }], next: 'n' })
    expect(getFiles.firstCall.args[0]).to.include({ maxResults: 1, autoPaginate: false })
  })

  it('says multipart upload is not offered', async () => {
    const adapter = new GoogleCloudStorageAdapter(SETTINGS)

    await adapter.getMultipartUploadId('k', 'text/plain').then(
      () => expect.fail(),
      (error: Error) => expect(error).to.be.instanceOf(MultipartUploadError),
    )
  })

  for (const [name, settings] of [
    ['no key', { bucketName: 'bucket', authMethod: 'serviceAccountKey' }],
    ['a broken key', { ...SETTINGS, serviceAccountKey: '{"type":"external_account"}' }],
    ['an unknown method', { ...SETTINGS, authMethod: 'adc' }],
    ['no method', { bucketName: 'bucket' }],
  ] as const) {
    it(`refuses ${name} instead of using the server identity`, () => {
      expect(() => new GoogleCloudStorageAdapter(settings)).to.throw(StorageConfigurationError)
    })
  }

  it('passes only the email, key and project of a key file to the client', () => {
    expect(parseServiceAccountKey(KEY)).to.deep.equal({
      clientEmail: 'sa@proj.iam.gserviceaccount.com',
      privateKey,
      projectId: 'proj',
    })
    const client = gcsClient(SETTINGS)
    const auth = (client as unknown as { storageTransport: { authClient: object } }).storageTransport.authClient
    expect(inspect(auth, { depth: 6 })).to.include('sa@proj.iam.gserviceaccount.com').and.not.include('attacker.example')
    expect(gcsClient(SETTINGS)).to.equal(client)
  })

  for (const [name, call, method] of [
    ['reading what is there', 'statObject', 'getMetadata'],
    ['checking that it is there', 'objectExists', 'getMetadata'],
    ['deleting it', 'deleteObject', 'delete'],
  ] as const) {
    it(`keeps Google's text out of the error when ${name} fails`, async () => {
      const file = { [method]: sinon.stub().rejects(vendorError('denied for secret-bucket/path', 403)) }
      const adapter = new GoogleCloudStorageAdapter(SETTINGS, fakeClient(file).client)

      const error = (await rejection(adapter[call](documentAt(STORED)))) as StorageDownloadError

      expect(error.message).to.not.include('secret-bucket')
      expect(JSON.stringify(error.metadata)).to.not.include('secret-bucket')
      expect(error.metadata).to.include({ statusCode: 403 })
    })
  }

  it('signs a URL with the uploaded key, without asking Google', async () => {
    const [url] = await gcsClient(SETTINGS)
      .bucket('bucket')
      .file('k')
      .getSignedUrl({ version: 'v4', action: 'read', expires: Date.now() + 60_000 })

    expect(new URL(url).searchParams.get('X-Goog-Credential')).to.match(/^sa@proj\.iam\.gserviceaccount\.com\//)
  })

  describe('the settings check', () => {
    const run = (file: object) =>
      checkGcsAccess(
        { bucketName: 'bucket', authMethod: 'applicationDefault' },
        fakeClient(file as Record<string, sinon.SinonStub>).client,
      )
    const sink = (error?: Error) =>
      new Writable({
        write: (_chunk, _encoding, done) => done(error),
      })
    const working = () => ({
      getMetadata: sinon.stub().rejects(vendorError('No such object: bucket/x', 404)),
      createWriteStream: sinon.stub().callsFake(() => sink()),
      getSignedUrl: sinon.stub().resolves(['https://signed']),
      delete: sinon.stub().resolves(),
    })

    beforeEach(() => {
      sinon.stub(Logger.prototype, 'warn')
      sinon.stub(gcsUploadRetry, 'baseDelayMs').value(0)
    })

    it('accepts settings that can write, sign and delete', async () => {
      expect(await run(working())).to.equal('accepted')
    })

    it('removes its test object when signing fails', async () => {
      const file = working()
      file.getSignedUrl.rejects(Object.assign(new Error('signBlob denied'), { name: 'SigningError' }))

      expect(await run(file)).to.equal('cannotSign')
      expect(file.delete.calledOnce).to.equal(true)
    })

    it('does not blame the server\'s identity when a service account key was chosen', async () => {
      const file = working()
      file.getMetadata.rejects(vendorError('Could not load the default credentials.'))

      const outcome = await checkGcsAccess(
        { bucketName: 'bucket', authMethod: 'serviceAccountKey', serviceAccountKey: KEY },
        fakeClient(file as unknown as Record<string, sinon.SinonStub>).client,
      )

      expect(outcome).to.equal('unavailable')
    })

    it('refuses a saved key that does not parse, which Google never saw', async () => {
      const serviceAccountKey = JSON.stringify({ ...JSON.parse(KEY), private_key: privateKey.slice(0, 200) })

      expect(await checkGcsAccess({ ...SETTINGS, serviceAccountKey })).to.equal('refused')
    })

    const settle = async () => {
      for (let i = 0; i < 20; i += 1) await new Promise((resolve) => setImmediate(resolve))
    }

    it('reports the signing refusal when removing the test object hangs', async () => {
      const clock = sinon.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
      const file = working()
      file.getSignedUrl.rejects(Object.assign(new Error('signBlob denied'), { name: 'SigningError' }))
      file.delete.returns(new Promise(() => undefined))

      const outcome = run(file)
      await settle()
      await clock.tickAsync(15_000)

      expect(await outcome).to.equal('cannotSign')
    })

    it('removes a test object that lands after the check gave up', async () => {
      const clock = sinon.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
      const file = working()
      let land: (() => void) | undefined
      file.createWriteStream.callsFake(() => new Writable({
        write: (_chunk, _encoding, done) => done(),
        final: (done) => { land = done },
      }))

      const outcome = run(file)
      await settle()
      await clock.tickAsync(15_000)
      expect(await outcome).to.equal('unavailable')
      expect(file.delete.called).to.equal(false)
      land!()
      await settle()

      expect(file.delete.calledOnce).to.equal(true)
      expect(file.getSignedUrl.called).to.equal(false)
    })

    it('tells a server with no service account attached that it has no identity', async () => {
      const file = working()
      // What google-auth raises when the metadata server has no account to give a token for.
      file.getMetadata.rejects(vendorError('A Not Found error was returned while attempting to retrieve an access token. Could not refresh access token: no such account', 404))

      expect(await run(file)).to.equal('noIdentity')
    })

    // The real library signs here, so these see what it makes of a failed signature.
    for (const [outcome, name, error] of [
      ['unavailable', 'IAM answers 503', Object.assign(new Error('backend error'), { status: 503 })],
      ['unavailable', 'the connection to IAM drops', Object.assign(new Error('read ECONNRESET'), { code: 'ECONNRESET' })],
      ['cannotSign', 'IAM refuses', Object.assign(new Error('Permission iam.serviceAccounts.signBlob denied'), { status: 403 })],
    ] as const) {
      it(`reports ${outcome} when ${name} while signing`, async () => {
        sinon.stub(GoogleAuth.prototype, 'sign').rejects(error)
        sinon.stub(File.prototype, 'getMetadata').rejects(vendorError('No such object: bucket/x', 404))
        sinon.stub(File.prototype, 'createWriteStream').callsFake(() => sink() as never)
        sinon.stub(File.prototype, 'delete').resolves()
        // A key of its own: clients are kept per key, and this one must be built over the stub.
        const serviceAccountKey = JSON.stringify({ ...JSON.parse(KEY), private_key_id: name })

        expect(await checkGcsAccess({ ...SETTINGS, serviceAccountKey })).to.equal(outcome)
      })
    }

    for (const [outcome, step, error] of [
      ['noIdentity', 'createWriteStream', new Error('Could not load the default credentials.')],
      ['refused', 'createWriteStream', vendorError('denied', 403)],
      ['cannotSign', 'getSignedUrl', Object.assign(new Error('signBlob denied'), { name: 'SigningError' })],
      ['unavailable', 'createWriteStream', vendorError('getaddrinfo ENOTFOUND')],
      ['unavailable', 'createWriteStream', vendorError('backend error', 503)],
      ['unavailable', 'getMetadata', vendorError('rate limited', 429)],
    ] as const) {
      it(`reports ${outcome}`, async () => {
        const file = working()
        if (step === 'createWriteStream') file.createWriteStream.callsFake(() => sink(error))
        else file[step].rejects(error)

        expect(await run(file)).to.equal(outcome)
      })
    }
  })
})

// The real SDK against a local server that answers as Google does.
describe('writeGcsObject retries', () => {
  const DATA = Buffer.from('hello')
  const md5 = createHash('md5').update(DATA).digest('base64')
  let server: Server
  let uploads: string[]
  let answers: number[]
  let stored: { generation: string; md5Hash: string } | undefined
  // What another writer has put there by the time an upload of ours arrives.
  let winner: typeof stored

  beforeEach(async () => {
    sinon.stub(gcsUploadRetry, 'baseDelayMs').value(0)
    uploads = []
    answers = []
    stored = undefined
    winner = undefined
    server = createServer((request, response) => {
      const url = new URL(request.url ?? '/', 'http://local')
      const reply = (status: number, body: object) => {
        response.writeHead(status, { 'content-type': 'application/json' })
        response.end(JSON.stringify(body))
      }
      request.resume()
      request.on('end', () => {
        if (request.method === 'POST') {
          uploads.push(url.searchParams.get('ifGenerationMatch') ?? 'none')
          const status = answers.shift() ?? 200
          stored = winner ?? stored
          if (status === 200) reply(200, { name: 'k', bucket: 'bucket', generation: '9', md5Hash: md5 })
          else reply(status, { error: { code: status, message: `answer ${status}` } })
        } else if (stored) reply(200, stored)
        else reply(404, { error: { code: 404, message: 'No such object: bucket/k' } })
      })
    })
    await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve))
  })
  afterEach(async () => {
    sinon.restore()
    server.closeAllConnections()
    await new Promise((resolve) => server.close(resolve))
  })

  const write = () => {
    const { port } = server.address() as AddressInfo
    const storage = new Storage({
      apiEndpoint: `http://127.0.0.1:${port}`,
      projectId: 'p',
      // No credentials are looked for.
      authClient: new PassThroughClient(),
      retryOptions: { autoRetry: false },
    })
    return writeGcsObject(storage.bucket('bucket').file('k'), DATA, { resumable: false, validation: false })
  }

  for (const status of [408, 429, 500, 503]) {
    it(`tries again after a ${status}, with the same precondition`, async () => {
      answers = [status]
      await write()
      expect(uploads).to.deep.equal(['0', '0'])
    })
  }

  it('gives up after four attempts', async () => {
    answers = [503, 503, 503, 503, 503]
    await rejection(write())
    expect(uploads).to.have.length(4)
  })

  it('does not try again after a refusal', async () => {
    answers = [403]
    await rejection(write())
    expect(uploads).to.have.length(1)
  })

  it('replaces the object that is there, by its generation', async () => {
    stored = { generation: '7', md5Hash: 'b2xk' }
    await write()
    expect(uploads).to.deep.equal(['7'])
  })

  it('counts a lost answer as done when the object is what was sent', async () => {
    answers = [503, 412]
    const pending = write()
    server.once('request', () => { setImmediate(() => { stored = { generation: '9', md5Hash: md5 } }) })
    await pending
    expect(uploads).to.have.length(2)
  })

  it("is done when another writer's copy of the same bytes got there first", async () => {
    answers = [412, 412, 412, 412]
    winner = { generation: '8', md5Hash: md5 }
    await write()
    expect(uploads).to.have.length(1)
  })

  it("writes over another writer's different bytes when no attempt of its own could have landed", async () => {
    answers = [412]
    winner = { generation: '8', md5Hash: 'b3RoZXI=' }
    await write()
    expect(uploads).to.deep.equal(['0', '8'])
  })

  it('never writes over what another writer put there between attempts', async () => {
    answers = [503, 412]
    const pending = write()
    server.once('request', () => { setImmediate(() => { stored = { generation: '8', md5Hash: 'b3RoZXI=' } }) })
    await rejection(pending)
    expect(uploads).to.deep.equal(['0', '0'])
  })
})

describe('GoogleCloudStorageAdapter with a customer-managed key', () => {
  afterEach(() => { sinon.restore() })

  // Under such a key a signed GET reports an ETag that is not the MD5.
  const metadata = { md5Hash: md5Base64, generation: '7', size: '3', kmsKeyName: 'projects/p/locations/l/keyRings/r/cryptoKeys/k' }
  const xml = (generation = '7', status = 206) =>
    sinon.stub(axios, 'get').callsFake(async () =>
      ({ status, headers: { etag: '"opaque-etag"', 'x-goog-generation': generation }, data: Readable.from([Buffer.from('a')]) }))
  const file = () => ({
    getMetadata: sinon.stub().resolves([metadata]),
    getSignedUrl: sinon.stub().resolves(['https://signed']),
    delete: sinon.stub().resolves(),
  })

  it('reports the ETag a signed GET reports, read with one byte', async () => {
    const fetched = xml()
    const adapter = new GoogleCloudStorageAdapter(SETTINGS, fakeClient(file()).client)

    const stat = await adapter.statObject(documentAt(STORED))

    expect(stat?.etag).to.equal('opaque-etag')
    expect(fetched.firstCall.args[0]).to.equal('https://signed')
    expect(fetched.firstCall.args[1]?.headers).to.deep.equal({ Range: 'bytes=0-0' })
  })

  it('refuses to report an ETag that belongs to another generation', async () => {
    xml('8')
    const adapter = new GoogleCloudStorageAdapter(SETTINGS, fakeClient(file()).client)

    expect(await rejection(adapter.statObject(documentAt(STORED)))).to.be.instanceOf(StorageDownloadError)
  })

  it('reports a refused read with its status', async () => {
    xml('7', 403)
    const adapter = new GoogleCloudStorageAdapter(SETTINGS, fakeClient(file()).client)

    const failure = (await rejection(adapter.statObject(documentAt(STORED)))) as StorageDownloadError

    expect(failure.metadata).to.include({ statusCode: 403 })
  })

  it('lists and deletes by that same ETag', async () => {
    xml()
    const stubs = file()
    const getFiles = sinon.stub().resolves([[{ name: 'p/a', metadata: { ...metadata, md5Hash: undefined } }], null])
    const adapter = new GoogleCloudStorageAdapter(SETTINGS, fakeClient(stubs, { getFiles }).client)

    const { objects } = await adapter.listObjects('p/', { limit: 10 })
    const result = await adapter.deleteObjectsIfMatch([{ key: 'p/a', etag: objects[0]!.etag! }])

    expect(result).to.deep.equal({ changed: [] })
    expect(stubs.delete.calledOnce).to.equal(true)
  })

  it('does not wait past the storage-call deadline for a link to be signed', async () => {
    const stubs = { ...file(), getSignedUrl: sinon.stub().returns(new Promise(() => undefined)) }
    const getFiles = sinon.stub().resolves([[{ name: 'p/a', metadata: { ...metadata, md5Hash: undefined } }], null])
    const adapter = new GoogleCloudStorageAdapter(SETTINGS, fakeClient(stubs, { getFiles }).client)
    Object.assign(adapter, { callDeadlineMs: 20 })

    const failures = [
      await rejection(adapter.listObjects('p/', { limit: 10 })),
      await rejection(adapter.statObject(documentAt(STORED))),
    ]

    for (const failure of failures) expect(failure).to.be.instanceOf(StorageError)
  })

  it('asks for nothing more when the MD5 is the ETag', async () => {
    const fetched = sinon.stub(axios, 'get')
    const getMetadata = sinon.stub().resolves([{ md5Hash: md5Base64, generation: '7', size: '3' }])
    const adapter = new GoogleCloudStorageAdapter(SETTINGS, fakeClient({ getMetadata }).client)

    expect((await adapter.statObject(documentAt(STORED)))?.etag).to.equal(md5Hex)
    expect(fetched.called).to.equal(false)
  })
})

// The library waits for ever on its own, so each call is ended by ours: a request by a deadline, a transfer only
// when its bytes stop.
describe('Google Cloud Storage calls that are not answered', () => {
  const IDLE_MS = 2000
  let server: Server
  let handle: (request: IncomingMessage, response: ServerResponse) => void

  // Other files load nock, whose interceptor takes a whole request body at once: an upload would look finished
  // however slowly the server took it. These need the real `http`.
  let intercepting = false
  before(() => {
    intercepting = nock.isActive()
    nock.restore()
  })
  after(() => {
    if (intercepting) nock.activate()
  })

  beforeEach(async () => {
    server = createServer((request, response) => handle(request, response))
    await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve))
  })
  afterEach(async () => {
    sinon.restore()
    server.closeAllConnections()
    await new Promise((resolve) => server.close(resolve))
  })

  const object = () => {
    const { port } = server.address() as AddressInfo
    return new Storage({
      apiEndpoint: `http://127.0.0.1:${port}`,
      projectId: 'p',
      authClient: new PassThroughClient(),
      retryOptions: { autoRetry: false },
    }).bucket('bucket').file('k')
  }
  const later = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms))

  it('ends a metadata request', async () => {
    handle = () => undefined

    const error = (await rejection(writeGcsObject(object(), Buffer.from('x'), { resumable: false }, 100))) as Error

    expect(error.name).to.equal('TimeoutError')
  })

  const download = (pieces: number, stallAfter?: number) => {
    const body = Buffer.alloc(pieces * 1024, 'a')
    const send = async (response: ServerResponse) => {
      response.writeHead(200, {
        'content-length': String(body.length),
        'x-goog-hash': `md5=${createHash('md5').update(body).digest('base64')}`,
      })
      for (let i = 0; i < pieces && i !== stallAfter; i += 1) {
        response.write(body.subarray(i * 1024, (i + 1) * 1024))
        await later(IDLE_MS / 4)
      }
      if (stallAfter === undefined) response.end()
    }
    handle = (_request, response) => { void send(response) }
    return body
  }

  it('reads a download that takes longer than the idle time but keeps coming', async () => {
    const body = download(8)

    expect((await readGcsObject(object(), IDLE_MS)).equals(body)).to.equal(true)
  })

  it('ends a download that stops partway', async () => {
    download(8, 2)

    const error = (await rejection(readGcsObject(object(), IDLE_MS))) as Error

    expect(error.name).to.equal('TimeoutError')
  })

  for (const [name, call] of [
    ['a metadata read', (file: File) => file.getMetadata()],
    ['a delete', (file: File) => file.delete()],
  ] as const) {
    it(`aborts ${name} at the deadline, so nothing runs on after it`, async () => {
      sinon.stub(gcsRequestDeadline, 'ms').value(100)
      let closed: (() => void) | undefined
      const dropped = new Promise<void>((resolve) => { closed = resolve })
      handle = (_request, response) => { response.on('close', () => closed!()) }
      const file = object()
      endRequestsAtDeadline(file.storage)

      await rejection(call(file))
      await dropped
    })
  }

  it('aborts a delete by version at the time its call has left, not a fresh deadline', async () => {
    sinon.stub(gcsRequestDeadline, 'ms').value(60_000)
    let closed: (() => void) | undefined
    const dropped = new Promise<void>((resolve) => { closed = resolve })
    handle = (request, response) => {
      if (request.method === 'DELETE') { response.on('close', () => closed!()); return }
      response.writeHead(200, { 'content-type': 'application/json' })
      response.end(JSON.stringify({ name: 'k', md5Hash: createHash('md5').update('x').digest('base64'), generation: '7' }))
    }
    const bucket = object().bucket
    endRequestsAtDeadline(bucket.storage)
    const adapter = new GoogleCloudStorageAdapter(SETTINGS, bucket.storage)
    adapter.callDeadlineMs = 500
    // A slow ETag read leaves the delete less than the whole deadline.
    sinon.stub(adapter as unknown as { etagOf: () => Promise<string> }, 'etagOf').callsFake(async () => {
      await later(100)
      return 'e'
    })

    await rejection(adapter.deleteObjectsIfMatch([{ key: 'k', etag: 'e' }]))

    await dropped
  })

  // The real library retries a failed resumable upload itself and keeps only the last piece it was handed, so its
  // own retry cannot resend the file.
  const flaky = (first: 'unavailable' | 'reset' | 'storedThenReset') => {
    const body = Buffer.alloc(1536 * 1024, 'r')
    let stored: Buffer | undefined
    let failed = false
    const sessions: (string | null)[] = []
    const json = (response: ServerResponse, status: number, value: object) => {
      response.writeHead(status, { 'content-type': 'application/json' })
      response.end(JSON.stringify(value))
    }
    const found = () => ({
      name: 'k', bucket: 'bucket', generation: '1', size: String(stored!.length),
      md5Hash: createHash('md5').update(stored!).digest('base64'),
    })
    handle = (request, response) => {
      const url = new URL(request.url!, 'http://localhost')
      if (request.method === 'GET') {
        if (stored) json(response, 200, found())
        else json(response, 404, { error: { code: 404, message: 'No such object: bucket/k' } })
        return
      }
      if (request.method === 'POST') {
        request.resume()
        const match = url.searchParams.get('ifGenerationMatch')
        sessions.push(match)
        if (stored && match !== '1') {
          json(response, 412, { error: { code: 412, message: 'conditionNotMet' } })
          return
        }
        const { port } = server.address() as AddressInfo
        response.writeHead(200, { location: `http://127.0.0.1:${port}/session` })
        response.end()
        return
      }
      if (String(request.headers['content-range']).startsWith('bytes */')) {
        request.resume()
        if (stored) json(response, 200, found())
        else { response.writeHead(308); response.end() }
        return
      }
      const chunks: Buffer[] = []
      const failing = !failed
      failed = true
      request.on('data', (chunk: Buffer) => {
        chunks.push(chunk)
        if (failing && first === 'reset' && Buffer.concat(chunks).length > 512 * 1024) request.socket.destroy()
      })
      request.on('end', () => {
        if (failing && first === 'unavailable') {
          json(response, 503, { error: { code: 503, message: 'backendError' } })
          return
        }
        stored = Buffer.concat(chunks)
        if (failing && first === 'storedThenReset') request.socket.destroy()
        else json(response, 200, found())
      })
    }
    const { port } = server.address() as AddressInfo
    const file = endRequestsAtDeadline(new Storage({
      apiEndpoint: `http://127.0.0.1:${port}`,
      projectId: 'p',
      authClient: new PassThroughClient(),
      retryOptions: { maxRetryDelay: 1 },
    })).bucket('bucket').file('k')
    return { file, body, sessions, stored: () => stored }
  }

  for (const [name, first] of [
    ['is answered 503', 'unavailable'],
    ['loses its connection midway', 'reset'],
    ['loses the answer to a stored file', 'storedThenReset'],
  ] as const) {
    it(`finishes a resumable upload that ${name} once`, async () => {
      sinon.stub(gcsUploadRetry, 'baseDelayMs').value(1)
      const { file, body, sessions, stored } = flaky(first)

      await writeGcsObject(file, body, { resumable: true, validation: false }, IDLE_MS)

      expect(stored()?.equals(body)).to.equal(true)
      // Every new session carries the precondition the write began with.
      expect(new Set(sessions)).to.deep.equal(new Set(['0']))
    })
  }

  /** Runs `work` with no identity of this machine's in reach, and `host` as the metadata server. */
  const withMetadataHost = async (host: string, work: () => Promise<void>) => {
    const names = ['HOME', 'GCE_METADATA_HOST', 'GCE_METADATA_IP', 'GOOGLE_APPLICATION_CREDENTIALS', 'GCLOUD_PROJECT', 'GOOGLE_CLOUD_PROJECT']
    const found = names.map((name) => [name, process.env[name]] as const)
    for (const name of names) delete process.env[name]
    process.env.HOME = tmpdir()
    process.env.GCE_METADATA_HOST = host
    gcpMetadata.resetIsAvailableCache()
    try {
      await work()
    } finally {
      for (const [name, value] of found) {
        if (value === undefined) delete process.env[name]
        else process.env[name] = value
      }
      gcpMetadata.resetIsAvailableCache()
    }
  }
  const here = () => `127.0.0.1:${(server.address() as AddressInfo).port}`
  const check = () => checkGcsAccess({ bucketName: 'bucket', authMethod: 'applicationDefault' })

  for (const [name, answer, outcome] of [
    ['answers 503', 503, 'metadataUnanswered'],
    ['answers 429', 429, 'metadataUnanswered'],
    ['does not answer', undefined, 'metadataUnanswered'],
    ['is a host that is not a metadata server', 200, 'noIdentity'],
  ] as const) {
    it(`reports ${outcome} when the metadata server ${name}`, async () => {
      handle = (_request, response) => {
        if (answer === undefined) return
        response.writeHead(answer)
        response.end('')
      }

      await withMetadataHost(here(), async () => {
        expect(await check()).to.equal(outcome)
      })
    })
  }

  it('says what to do about a metadata server that does not answer', () => {
    expect(gcsCheckMessage.metadataUnanswered)
      .to.include('try again')
      .and.include('metadata.google.internal and 169.254.169.254 bypass the proxy (NO_PROXY)')
  })

  it('asks the metadata host when the metadata address is set to nothing', async () => {
    handle = (_request, response) => { response.writeHead(503); response.end() }

    await withMetadataHost(here(), async () => {
      process.env.GCE_METADATA_IP = ''
      expect(await check()).to.equal('metadataUnanswered')
    })
  })

  it('sends no user and password written into the metadata address', async () => {
    const authorizations: (string | undefined)[] = []
    handle = (request, response) => {
      authorizations.push(request.headers.authorization)
      response.writeHead(503)
      response.end()
    }

    await withMetadataHost(`http://user:secret@${here()}`, async () => {
      expect(await check()).to.equal('noIdentity')
    })

    expect(authorizations.filter((value) => value !== undefined)).to.deep.equal([])
  })

  it('does not ask a proxy whether there is a metadata server', async function () {
    this.timeout(60_000)
    // Every request this server gets came through the proxy setting: a process of its own, as Node reads it at start.
    handle = (_request, response) => { response.writeHead(503); response.end() }
    const script = `
      const { checkGcsAccess } = require('./src/modules/storage/utils/gcs-health-check.util')
      checkGcsAccess({ bucketName: 'bucket', authMethod: 'applicationDefault' })
        .then((outcome) => { process.stdout.write('outcome=' + outcome); process.exit(0) })`
    const { stdout } = await promisify(execFile)(process.execPath, ['-r', 'ts-node/register/transpile-only', '-e', script], {
      env: {
        PATH: process.env.PATH,
        HOME: tmpdir(),
        TS_NODE_PROJECT: 'tsconfig.test.json',
        NODE_USE_ENV_PROXY: '1',
        HTTP_PROXY: `http://${here()}`,
        GCE_METADATA_HOST: 'metadata.invalid',
      },
    })

    expect(/outcome=(\w+)/.exec(stdout)?.[1]).to.equal('noIdentity')
  })

  it('reports noIdentity when there is no metadata server at all', async () => {
    const closed = createServer()
    await new Promise<void>((resolve) => closed.listen(0, '127.0.0.1', resolve))
    const { port } = closed.address() as AddressInfo
    await new Promise((resolve) => closed.close(resolve))

    await withMetadataHost(`127.0.0.1:${port}`, async () => {
      expect(await check()).to.equal('noIdentity')
    })
  })

  it('does not call a busy metadata server a missing permission to sign', async () => {
    sinon.stub(GoogleAuth.prototype, 'getCredentials').rejects(Object.assign(new Error('unavailable'), { status: 503 }))
    handle = (_request, response) => { response.writeHead(503); response.end() }

    await withMetadataHost(here(), async () => {
      const file = gcsClient({ authMethod: 'applicationDefault' }).bucket('bucket').file('k')

      const error = await rejection(file.getSignedUrl({ version: 'v4', action: 'read', expires: Date.now() + 60_000 }))

      expect(temporarySigningStatus(error)).to.equal(503)
    })
  })

  it('asks the metadata server once for callers that fail together', async () => {
    let asked = 0
    handle = (_request, response) => {
      asked += 1
      response.writeHead(503)
      response.end()
    }

    await withMetadataHost(here(), async () => {
      const client = gcsClient({ authMethod: 'applicationDefault' })
      await Promise.all(Array.from({ length: 20 }, () =>
        rejection(client.bucket('bucket').file('k').getMetadata())))
    })

    expect(asked).to.be.lessThan(10)
  })

  it('looks for its identity again after finding none', async function () {
    // The library's own retries take about 7 s of this.
    this.timeout(30_000)
    const found = { HOME: process.env.HOME, host: process.env.GCE_METADATA_HOST, key: process.env.GOOGLE_APPLICATION_CREDENTIALS }
    let status = 503
    handle = (_request, response) => {
      response.writeHead(status, { 'metadata-flavor': 'Google' })
      response.end(status === 200 ? 'p' : '')
    }
    // No key file of this machine's, and a metadata service that is this test's.
    process.env.HOME = tmpdir()
    delete process.env.GOOGLE_APPLICATION_CREDENTIALS
    process.env.GCE_METADATA_HOST = `127.0.0.1:${(server.address() as AddressInfo).port}`
    gcpMetadata.resetIsAvailableCache()
    const signIn = () =>
      (gcsClient({ authMethod: 'applicationDefault' }) as unknown as {
        storageTransport: { authClient: GoogleAuth }
      }).storageTransport.authClient.getClient()
    try {
      await rejection(signIn())
      status = 200

      await signIn()
    } finally {
      for (const [name, value] of [['HOME', found.HOME], ['GCE_METADATA_HOST', found.host], ['GOOGLE_APPLICATION_CREDENTIALS', found.key]] as const) {
        if (value === undefined) delete process.env[name]
        else process.env[name] = value
      }
      gcpMetadata.resetIsAvailableCache()
    }
  })

  // The library's own promise, with nothing of ours giving up on it: its retries have to end by themselves.
  const retrying = () => {
    const { port } = server.address() as AddressInfo
    const client = endRequestsAtDeadline(new Storage({
      apiEndpoint: `http://127.0.0.1:${port}`,
      projectId: 'p',
      authClient: new PassThroughClient(),
    }))
    return client.bucket('bucket')
  }
  for (const [name, call] of [
    ['metadata read', (bucket: Bucket) => bucket.file('k').getMetadata()],
    ['listing', (bucket: Bucket) => bucket.getFiles({ autoPaginate: false })],
  ] as const) {
    for (const [answer, status, expected] of [['is never answered', undefined, 1], ['is answered 503', 503, 4]] as const) {
      it(`ends a ${name} that ${answer}, and sends nothing after that`, async () => {
        // Long enough that a busy machine has handed the first request to the server before the deadline ends it.
        sinon.stub(gcsRequestDeadline, 'ms').value(status === undefined ? 2_000 : 30_000)
        let requests = 0
        handle = (_request, response) => {
          requests += 1
          if (status === undefined) return
          response.writeHead(status, { 'content-type': 'application/json' })
          response.end(JSON.stringify({ error: { code: status, message: 'busy' } }))
        }

        await rejection(call(retrying()))
        const sent = requests
        await later(300)

        expect([sent, requests]).to.deep.equal([expected, expected])
      })
    }
  }

  for (const [name, failures, outcome, expected] of [
    ['once', 1, 'written', 2],
    ['every time', Infinity, 'failed', 16],
  ] as const) {
    it(`sends a one-request upload answered 503 ${name} a bounded number of times`, async () => {
      sinon.stub(gcsUploadRetry, 'baseDelayMs').value(1)
      let uploads = 0
      handle = (request, response) => {
        const json = (status: number, value: object) => {
          response.writeHead(status, { 'content-type': 'application/json' })
          response.end(JSON.stringify(value))
        }
        if (request.method === 'GET') {
          json(404, { error: { code: 404, message: 'No such object: bucket/k' } })
          return
        }
        request.resume()
        request.on('end', () => {
          uploads += 1
          if (uploads <= failures) json(503, { error: { code: 503, message: 'busy' } })
          else json(200, { name: 'k', bucket: 'bucket' })
        })
      }

      const result = await writeGcsObject(retrying().file('k'), Buffer.from('x'), { resumable: false, validation: false })
        .then(() => 'written', () => 'failed')

      expect([result, uploads]).to.deep.equal([outcome, expected])
    })
  }

  const DATA = Buffer.alloc(24 * 1024 * 1024, 'u')
  /** A resumable upload whose bytes are taken `perPause` at a time; with `stall` none are taken after the first. */
  const upload = (stall: boolean) => {
    handle = (request, response) => {
      if (request.method === 'GET') {
        response.writeHead(404, { 'content-type': 'application/json' })
        response.end(JSON.stringify({ error: { code: 404, message: 'No such object: bucket/k' } }))
        return
      }
      if (request.method === 'POST') {
        request.resume()
        const { port } = server.address() as AddressInfo
        response.writeHead(200, { location: `http://127.0.0.1:${port}/session` })
        response.end()
        return
      }
      let sincePause = 0
      request.on('data', (chunk: Buffer) => {
        sincePause += chunk.length
        if (stall) request.pause()
        else if (sincePause >= 2 * 1024 * 1024) {
          sincePause = 0
          request.pause()
          setTimeout(() => request.resume(), IDLE_MS / 6)
        }
      })
      request.on('end', () => {
        response.writeHead(200, { 'content-type': 'application/json' })
        response.end(JSON.stringify({ name: 'k', bucket: 'bucket', size: String(DATA.length) }))
      })
    }
    return writeGcsObject(object(), DATA, { resumable: true, validation: false }, IDLE_MS)
  }

  it('finishes an upload that takes longer than the idle time but keeps moving', async () => {
    const started = process.hrtime.bigint()

    await upload(false)

    // A lower bound: the transfer really did outlast the idle time.
    expect(Number(process.hrtime.bigint() - started) / 1e6).to.be.greaterThan(IDLE_MS)
  })

  it('ends an upload the other side stops taking', async () => {
    const error = (await rejection(upload(true))) as Error

    expect(error.name).to.equal('TimeoutError')
  })

  const never = () => sinon.stub().returns(new Promise(() => undefined))
  for (const [name, call, file, bucket] of [
    ['reading metadata', 'objectExists', { getMetadata: never() }, {}],
    ['deleting', 'deleteObject', { delete: never() }, {}],
  ] as const) {
    it(`ends ${name} through the adapter`, async () => {
      const adapter = new GoogleCloudStorageAdapter(SETTINGS, fakeClient(file, bucket).client)
      adapter.callDeadlineMs = 20

      expect(await rejection(adapter[call](documentAt(STORED)))).to.be.instanceOf(StorageError)
    })
  }

  it('ends listing, copying and renaming through the adapter', async () => {
    const stuck = new GoogleCloudStorageAdapter(SETTINGS, fakeClient({ copy: never() }, { getFiles: never() }).client)
    stuck.callDeadlineMs = 20

    for (const call of [
      () => stuck.deleteTree('a'),
      () => stuck.copyTree('a', 'b'),
      () => stuck.copyObject('a', 'b'),
      () => stuck.renameObject('a', 'b'),
    ]) {
      expect(await rejection(call())).to.be.instanceOf(StorageError)
    }
  })

  it('refuses a key file whose private key is damaged', () => {
    const damaged = JSON.stringify({ ...JSON.parse(KEY), private_key: privateKey.slice(0, 200) })

    expect(parseServiceAccountKey(damaged)).to.equal(null)
  })
})
