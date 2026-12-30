/** A signed storage link works for at most one hour, whoever asks and whatever they ask for. */
import 'reflect-metadata'
import { expect } from 'chai'
import { readdirSync, readFileSync } from 'fs'
import { join, relative, sep } from 'path'
import sinon from 'sinon'
import mongoose from 'mongoose'
import { generateKeyPairSync } from 'crypto'
import { BlobServiceClient, ContainerClient } from '@azure/storage-blob'
import { ValidationMiddleware } from '../../../src/libs/middlewares/validation.middleware'
import { ValidationError } from '../../../src/libs/errors/validation.error'
import { StorageController } from '../../../src/modules/storage/controllers/storage.controller'
import AmazonS3Adapter from '../../../src/modules/storage/providers/s3.provider'
import AzureBlobStorageAdapter, { forgetVerifiedContainers } from '../../../src/modules/storage/providers/azure.provider'
import GoogleCloudStorageAdapter from '../../../src/modules/storage/providers/gcs.provider'
import { StorageServiceInterface } from '../../../src/modules/storage/services/storage.service'
import { StorageVendor } from '../../../src/modules/storage/types/storage.service.types'
import * as storageUtils from '../../../src/modules/storage/utils/utils'
import { signedLinkLifetimeSeconds } from '../../../src/modules/storage/utils/signed-link-lifetime'
import { DocumentIdParamsWithVersion } from '../../../src/modules/storage/validators/validators'
import { useInertWriteState } from '../../support/inert-write-state'

const HOUR = 3600
const WEEK = 604800
const ORG = '64b000000000000000000001'
const NOW = Date.UTC(2030, 0, 1)

// Signing is local arithmetic over the key: no request leaves the process.
const s3 = (): StorageServiceInterface =>
  new AmazonS3Adapter({
    accessKeyId: 'AKIAIOSFODNN7EXAMPLE',
    secretAccessKey: 'wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY',
    region: 'us-east-1',
    bucket: 'bucket',
  })

const azure = (): StorageServiceInterface => {
  const adapter = new AzureBlobStorageAdapter({
    azureBlobConnectionString: `DefaultEndpointsProtocol=https;AccountName=account;AccountKey=${Buffer.alloc(32, 1).toString('base64')};EndpointSuffix=core.windows.net`,
    containerName: 'container',
  })
  return adapter
}

const azureIdentity = (): StorageServiceInterface =>
  new AzureBlobStorageAdapter({ authMethod: 'identity', accountName: 'account', containerName: 'container' } as any)

const googleKey = generateKeyPairSync('rsa', {
  modulusLength: 2048,
  privateKeyEncoding: { type: 'pkcs8', format: 'pem' },
  publicKeyEncoding: { type: 'spki', format: 'pem' },
}).privateKey
const google = (): StorageServiceInterface =>
  new GoogleCloudStorageAdapter({
    bucketName: 'bucket',
    authMethod: 'serviceAccountKey',
    serviceAccountKey: JSON.stringify({
      type: 'service_account', project_id: 'proj', client_email: 'sa@proj.iam.gserviceaccount.com', private_key: googleKey,
    }),
  })

const storedDocument = (vendor: StorageVendor): any => ({
  _id: new mongoose.Types.ObjectId(),
  documentName: 'report',
  extension: '.pdf',
  isVersionedFile: false,
  storageVendor: vendor,
  versionHistory: [],
  orgId: ORG,
  s3: { url: `https://bucket.s3.us-east-1.amazonaws.com/${ORG}/PipesHub/report.pdf` },
  azureBlob: { url: `https://account.blob.core.windows.net/container/${ORG}/PipesHub/report.pdf` },
  gcs: { url: `https://storage.googleapis.com/bucket/${ORG}/PipesHub/report.pdf` },
})

/** Seconds the link itself says it works for, from the moment it was signed (the clock is frozen at NOW). */
const s3Lifetime = (url: string): number => Number(new URL(url).searchParams.get('X-Amz-Expires'))
const googleLifetime = (url: string): number => Number(new URL(url).searchParams.get('X-Goog-Expires'))
const azureLifetime = (url: string): number =>
  (Date.parse(new URL(url).searchParams.get('se') as string) - NOW) / 1000

const kinds = [
  { name: 'S3', vendor: StorageVendor.S3, build: s3, lifetime: s3Lifetime },
  { name: 'Azure Blob', vendor: StorageVendor.AzureBlob, build: azure, lifetime: azureLifetime },
  { name: 'Azure Blob under a managed identity', vendor: StorageVendor.AzureBlob, build: azureIdentity, lifetime: azureLifetime },
  { name: 'Google Cloud Storage', vendor: StorageVendor.Gcs, build: google, lifetime: googleLifetime },
]

describe('Signed storage links: at most one hour', () => {
  useInertWriteState()

  let clock: sinon.SinonFakeTimers
  beforeEach(() => {
    clock = sinon.useFakeTimers({ now: NOW, toFake: ['Date'] })
    // An Azure adapter checks its container as it is built, a request to the store.
    sinon.stub(ContainerClient.prototype, 'createIfNotExists').resolves({ succeeded: false } as any)
    // Azure's answer when it is asked for a key to sign with, good for longer than any link here.
    sinon.stub(BlobServiceClient.prototype, 'getUserDelegationKey').resolves({
      signedObjectId: 'o', signedTenantId: 't', signedStartsOn: new Date(NOW), signedExpiresOn: new Date(NOW + WEEK * 1000),
      signedService: 'b', signedVersion: '2024-11-04', value: Buffer.alloc(32, 1).toString('base64'),
    } as any)
  })
  afterEach(() => {
    clock.restore()
    // Kept for the process: a container this suite's stub answered for would count as checked, and a delegation key as held.
    forgetVerifiedContainers()
    sinon.restore()
  })

  describe('the rule', () => {
    for (const [asked, given] of [
      [undefined, HOUR],
      [1, 1],
      [300, 300],
      [HOUR, HOUR],
      [HOUR + 1, HOUR],
      [WEEK, HOUR],
      [Number.MAX_SAFE_INTEGER, HOUR],
      [90.9, 90],
      [0.5, 1],
    ] as const) {
      it(`${String(asked)} seconds asked gives ${given}`, () => {
        expect(signedLinkLifetimeSeconds(asked)).to.equal(given)
      })
    }

    for (const bad of [0, -1, Number.NaN, Number.POSITIVE_INFINITY, '7200', null]) {
      it(`refuses ${typeof bad === 'string' ? `the text "${bad}"` : String(bad)}`, () => {
        expect(() => signedLinkLifetimeSeconds(bad)).to.throw(RangeError)
      })
    }
  })

  for (const kind of kinds) {
    describe(`on ${kind.name}`, () => {
      const download = async (seconds?: number): Promise<number> => {
        const res = await kind.build().getSignedUrl(storedDocument(kind.vendor), undefined, undefined, seconds)
        return kind.lifetime(res.data as string)
      }

      it('a download link asked for 7 days works for 1 hour', async () => {
        expect(await download(WEEK)).to.equal(HOUR)
      })

      it('keeps the default of 1 hour and a shorter lifetime', async () => {
        expect(await download()).to.equal(HOUR)
        expect(await download(300)).to.equal(300)
      })

      it('signs nothing for a lifetime of 0 or one that is not a number', async () => {
        for (const bad of [0, Number.NaN]) {
          const outcome = await download(bad).then(
            () => 'signed',
            (error: Error) => error.name,
          )
          expect(outcome).to.equal('PresignedUrlError')
        }
      })

      it('cuts an object link for reading or writing to 1 hour', async () => {
        for (const method of ['GET', 'PUT'] as const) {
          const signed = await kind.build().signObjectUrl!(`${ORG}/PipesHub/set/file.json`, { method, expiresInSeconds: WEEK })
          expect(kind.lifetime(signed.url), method).to.equal(HOUR)
        }
      })

      it('signs a direct upload for 1 hour', async () => {
        const res = await kind.build().generatePresignedUrlForDirectUpload!(`${ORG}/PipesHub/report.pdf`)
        expect(kind.lifetime((res.data as { url: string }).url)).to.equal(HOUR)
      })
    })
  }

  it('on S3, signs a multipart upload part for 1 hour', async () => {
    const res = await s3().generatePresignedUrlForPart!(`${ORG}/PipesHub/report.pdf`, 1, 'upload-1')
    expect(s3Lifetime((res.data as { url: string }).url)).to.equal(HOUR)
  })

  // The same request path every caller of the download route takes: the validator, then the controller.
  describe('the download route', () => {
    const request = async (expirationTimeInSeconds: string, vendor: StorageVendor, adapter: StorageServiceInterface) => {
      const doc = storedDocument(vendor)
      const req: any = {
        user: { orgId: ORG, userId: 'u1' },
        headers: { authorization: 'Bearer t' },
        params: { documentId: String(doc._id) },
        query: { expirationTimeInSeconds },
        body: {},
      }
      let refused: unknown
      await ValidationMiddleware.validate(DocumentIdParamsWithVersion)(req, {} as any, (error?: unknown) => {
        refused = error
      })
      if (refused !== undefined) return { refused, url: undefined }

      sinon.stub(storageUtils, 'getDocumentInfo').resolves({ document: doc })
      const kv = { get: sinon.stub().resolves(JSON.stringify({ storageType: vendor })), set: sinon.stub(), watchKey: sinon.stub() }
      const controller = new StorageController(
        { endpoint: 'http://localhost:3000' } as any,
        { debug() {}, info() {}, warn() {}, error() {} } as any,
        kv as any,
        'secret',
      )
      sinon.stub(controller, 'initializeStorageAdapter').resolves(adapter as any)
      let body: any
      const res: any = { status: () => res, json: (data: unknown) => (body = data), setHeader() {} }
      let failed: unknown
      await controller.downloadDocument(req, res, (error?: unknown) => {
        failed = error
      })
      expect(failed).to.equal(undefined)
      return { refused: undefined, url: body.signedUrl as string }
    }

    for (const kind of kinds) {
      for (const asked of [HOUR + 1, 86400, WEEK]) {
        it(`on ${kind.name}, answers a request for ${asked} s with a 1-hour link instead of refusing it`, async () => {
          const { refused, url } = await request(String(asked), kind.vendor, kind.build())
          expect(refused).to.equal(undefined)
          expect(kind.lifetime(url as string)).to.equal(HOUR)
        })
      }
    }

    for (const asked of [String(WEEK + 1), '0', '-1', 'NaN', 'Infinity', '1h']) {
      it(`refuses expirationTimeInSeconds=${asked}`, async () => {
        const { refused } = await request(asked, StorageVendor.S3, s3())
        expect(refused).to.be.instanceOf(ValidationError)
      })
    }
  })

  // A new caller gets the rule only if it signs through one of the places that apply it.
  describe('nothing else signs a storage link', () => {
    const src = join(__dirname, '../../../src')
    const sources = (dir: string): string[] =>
      readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
        const path = join(dir, entry.name)
        if (entry.isDirectory()) return entry.name === 'node_modules' ? [] : sources(path)
        return entry.name.endsWith('.ts') ? [path] : []
      })
    const uses = (pattern: RegExp): Record<string, number> =>
      Object.fromEntries(
        sources(src)
          .map((file) => [
            relative(src, file).split(sep).join('/'),
            (readFileSync(file, 'utf8').match(pattern) ?? []).length,
          ] as const)
          .filter(([, count]) => count > 0),
      )

    it('presigns S3 URLs only in s3-client.ts', () => {
      expect(Object.keys(uses(/@aws-sdk\/s3-request-presigner|createPresignedPost/g))).to.deep.equal([
        'modules/storage/providers/s3-client.ts',
      ])
    })

    it('signs Azure SAS URLs only in one function of the Azure provider', () => {
      expect(uses(/\.generate(?:UserDelegation)?SasUrl\(|generate(?:Blob|Account)SASQueryParameters/g)).to.deep.equal({
        'modules/storage/providers/azure.provider.ts': 2,
      })
    })

    it('signs Google Cloud Storage URLs only in one function of its provider, and a 60 s probe when settings are saved', () => {
      expect(uses(/\.getSignedUrl\(\{/g)).to.deep.equal({
        'modules/storage/providers/gcs.provider.ts': 1,
        'modules/storage/utils/gcs-health-check.util.ts': 1,
      })
    })
  })
})
