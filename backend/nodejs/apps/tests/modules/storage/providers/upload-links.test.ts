import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { Readable } from 'stream'
import { IngestUploadsController } from '../../../../src/modules/storage/controllers/ingest-uploads.controller'
import type { StorageController } from '../../../../src/modules/storage/controllers/storage.controller'
import { StorageServiceAdapter } from '../../../../src/modules/storage/adapter/base-storage.adapter'
import AzureBlobStorageAdapter, {
  forgetVerifiedContainers,
} from '../../../../src/modules/storage/providers/azure.provider'
import AmazonS3Adapter from '../../../../src/modules/storage/providers/s3.provider'
import { resetUploadAddressWarnings } from '../../../../src/modules/storage/providers/s3-client'
import {
  UPLOAD_SENDS_PER_ORG,
  UPLOAD_SENDS_PER_PROCESS,
  readContent,
  UploadSends,
} from '../../../../src/modules/storage/services/ingest-uploads.service'
import { StorageVendor } from '../../../../src/modules/storage/types/storage.service.types'
import { Logger } from '../../../../src/libs/services/logger.service'
import type { KeyValueStoreService } from '../../../../src/libs/services/keyValueStore.service'

const UPLOAD = {
  method: 'PUT' as const,
  contentType: 'application/pdf',
  contentLength: 3,
  sha256: 'a'.repeat(64),
  expiresInSeconds: 900,
  uploadLink: true,
}

describe('Signed upload links: the address and protocol they name', () => {
  let warnings: string[]
  const saved = { ...process.env }

  beforeEach(() => {
    warnings = []
    sinon.stub(Logger.prototype, 'warn').callsFake((message: unknown) => {
      warnings.push(String(message))
    })
    for (const name of Object.keys(process.env)) {
      if (name.startsWith('PIPESHUB_STORAGE_S3_') || name.startsWith('AWS_')) delete process.env[name]
    }
    resetUploadAddressWarnings()
    forgetVerifiedContainers()
  })

  afterEach(() => {
    sinon.restore()
    for (const name of Object.keys(process.env)) if (!(name in saved)) delete process.env[name]
    Object.assign(process.env, saved)
  })

  describe('S3', () => {
    beforeEach(() => {
      sinon.stub(AmazonS3Adapter.prototype as any, 'assertChecksSignedHeaders').resolves()
    })

    const adapter = (env: Record<string, string>): AmazonS3Adapter => {
      Object.assign(process.env, { PIPESHUB_STORAGE_S3_FORCE_PATH_STYLE: 'true' }, env)
      return new AmazonS3Adapter({ accessKeyId: 'k', secretAccessKey: 's', region: 'us-east-1', bucket: 'files' })
    }
    const origin = async (s3: AmazonS3Adapter, options: object = UPLOAD): Promise<string> =>
      new URL((await s3.signObjectUrl('org/key', options as typeof UPLOAD)).url).origin

    it('signs upload links, and nothing else, for the public address', async () => {
      const s3 = adapter({
        PIPESHUB_STORAGE_S3_ENDPOINT: 'http://minio:9000',
        PIPESHUB_STORAGE_S3_PUBLIC_ENDPOINT: 'https://files.example.test/',
      })

      expect(await origin(s3)).to.equal('https://files.example.test')
      expect(await origin(s3, { ...UPLOAD, uploadLink: undefined })).to.equal('http://minio:9000')
      expect(await origin(s3, { method: 'GET', expiresInSeconds: 60 })).to.equal('http://minio:9000')
      expect(s3.getObjectUrl('org/key')).to.match(/^http:\/\/minio:9000\//)
      expect(warnings).to.deep.equal([])
    })

    it('signs a link the server sends to itself for the storage endpoint, whatever the public setting', async () => {
      for (const setting of ['https://files.example.test/', 'files.example.test']) {
        const s3 = adapter({
          PIPESHUB_STORAGE_S3_ENDPOINT: 'http://minio:9000',
          PIPESHUB_STORAGE_S3_PUBLIC_ENDPOINT: setting,
        })

        expect(await origin(s3, { ...UPLOAD, ownUse: true }), setting).to.equal('http://minio:9000')
      }
    })

    it('without one, uses the storage endpoint and says when that looks internal', async () => {
      for (const endpoint of ['http://minio:9000', 'http://localhost:9000', 'http://127.0.0.1:9000']) {
        resetUploadAddressWarnings()
        warnings = []
        expect(await origin(adapter({ PIPESHUB_STORAGE_S3_ENDPOINT: endpoint }))).to.equal(endpoint)
        expect(warnings.join(), endpoint).to.contain('looks internal')
        expect(warnings.join()).to.not.contain(endpoint)
      }
      resetUploadAddressWarnings()
      warnings = []
      adapter({ PIPESHUB_STORAGE_S3_ENDPOINT: 'https://s3.example.test' })
      expect(warnings).to.deep.equal([])
    })

    it('warns about a plain http public address', async () => {
      const s3 = adapter({ PIPESHUB_STORAGE_S3_PUBLIC_ENDPOINT: 'http://files.example.test' })

      expect(await origin(s3)).to.equal('http://files.example.test')
      expect(warnings.join()).to.contain('not encrypted')
    })

    it('signs no upload link for a setting that is not an address', async () => {
      const s3 = adapter({ PIPESHUB_STORAGE_S3_PUBLIC_ENDPOINT: 'files.example.test' })

      const refused = await origin(s3).catch((error: unknown) => (error as Error).constructor.name)
      expect(refused).to.equal('StorageConfigurationError')
    })
  })

  describe('Azure', () => {
    const account = `AccountName=acct;AccountKey=${Buffer.alloc(32).toString('base64')}`
    const azure = (connection: string): AzureBlobStorageAdapter => {
      // Signing needs no server; only the container check would call one.
      sinon.stub(AzureBlobStorageAdapter.prototype as any, 'ensureContainerExists').resolves()
      return new AzureBlobStorageAdapter({ azureBlobConnectionString: connection, containerName: 'files' })
    }
    const protocols = async (connection: string, options: object = UPLOAD): Promise<string | null> => {
      const { url } = await azure(connection).signObjectUrl('org/key', options as typeof UPLOAD)
      sinon.restore()
      return new URL(url).searchParams.get('spr')
    }

    it('limits an upload link to https when the account is reached over https', async () => {
      const secure = `DefaultEndpointsProtocol=https;${account};EndpointSuffix=core.windows.net`
      expect(await protocols(secure)).to.equal('https')
      expect(await protocols(secure, { ...UPLOAD, uploadLink: undefined })).to.equal(null)
      expect(await protocols(`DefaultEndpointsProtocol=http;${account};BlobEndpoint=http://127.0.0.1:1/acct`)).to.equal(null)
    })

    it('answers 503 when the settings cannot sign', async () => {
      const adapter = azure('BlobEndpoint=https://acct.blob.core.windows.net;SharedAccessSignature=sv=2021-08-06&sig=x')
      const controller = new IngestUploadsController(
        () =>
          ({
            resolveStorageType: async () => StorageVendor.AzureBlob,
            initializeStorageAdapter: async () => new StorageServiceAdapter(adapter),
            uploadSizeLimitBytes: async () => 1024,
          }) as unknown as StorageController,
        {} as KeyValueStoreService,
        () => ({ storageType: 'azureBlob', endpoint: '' }),
      )
      const body = { connectorId: 'c', uploadId: 'u', extension: 'pdf', size: 1, sha256: 'a'.repeat(64) }

      const answer = await controller
        .sign({ body, tokenPayload: { orgId: '64d000000000000000000a01' } } as never, { setHeader: () => undefined } as never)
        .then(() => 200)
        .catch((error: unknown) => (error as { statusCode: number }).statusCode)

      expect(answer).to.equal(503)
    })
  })
})

describe('Signed uploads: sends taken at once', () => {
  it('takes only so many in one process, and frees a place when one ends', () => {
    const sends = new UploadSends()
    const releases = Array.from({ length: UPLOAD_SENDS_PER_PROCESS }, (_, i) =>
      sends.take(`key${i}`, `org${Math.floor(i / UPLOAD_SENDS_PER_ORG)}`, 1),
    )

    expect(releases.every((release) => release !== null)).to.equal(true)
    expect(sends.take('one-more', 'another-org', 1)).to.equal(null)
    releases[0]!()
    expect(sends.take('one-more', 'another-org', 1)).to.not.equal(null)
  })
})

describe('Signed uploads: reading a copy', () => {
  it('stops once the copy is longer than declared', async () => {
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

    const read = await readContent(source, 16, 100_000)

    expect(read.size).to.be.within(100_001, 1024 * 1024)
    expect(produced).to.be.lessThan(20)
  })
})
