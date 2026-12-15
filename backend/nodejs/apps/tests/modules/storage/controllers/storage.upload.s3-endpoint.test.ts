import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { UploadDocumentService } from '../../../../src/modules/storage/controllers/storage.upload.service'
import { StorageServiceAdapter } from '../../../../src/modules/storage/adapter/base-storage.adapter'
import AmazonS3Adapter from '../../../../src/modules/storage/providers/s3.provider'
import { StorageVendor } from '../../../../src/modules/storage/types/storage.service.types'
import { DocumentModel } from '../../../../src/modules/storage/schema/document.schema'
import { HTTP_STATUS } from '../../../../src/libs/enums/http-status.enum'
import { useInertWriteState } from '../../../support/inert-write-state'
import { withTokenOrg } from '../../../helpers/request-org-context'
import { envGuard } from '../../../helpers/env-guard'

// A knowledge-base upload to an S3-compatible store (PIPESHUB_STORAGE_S3_ENDPOINT, path style): storage answers with a signed URL,
// saves the object URL on the placeholder, and every later read turns that saved URL back into the key the file went to.
// The SDK client is real (signing is local); only its object calls are stubbed.

const ORG = '507f1f77bcf86cd799439011'
const ENDPOINT = 'http://seaweedfs.pipeshub-local.svc:8333'

describe('A direct upload to an S3-compatible endpoint reads back', () => {
  useInertWriteState()
  const env = envGuard()
  beforeEach(() => env.snapshot())
  afterEach(() => {
    sinon.restore()
    env.restore()
  })

  for (const [style, pathStyle, origin] of [
    ['path-style', true, `${ENDPOINT}/pipeshub/`],
    ['virtual-hosted', false, 'http://pipeshub.seaweedfs.pipeshub-local.svc:8333/'],
  ] as const) {
    it(`saves a ${style} endpoint URL whose key every read finds`, async () => {
      // The resolver falls back to the older variables, so a value left in the environment would choose the style.
      delete process.env.AWS_S3_FORCE_PATH_STYLE
      delete process.env.AWS_ENDPOINT_URL_S3
      delete process.env.AWS_ENDPOINT_URL
      process.env.PIPESHUB_STORAGE_S3_ENDPOINT = ENDPOINT
      if (pathStyle) process.env.PIPESHUB_STORAGE_S3_FORCE_PATH_STYLE = 'true'
      else delete process.env.PIPESHUB_STORAGE_S3_FORCE_PATH_STYLE

      const provider = new AmazonS3Adapter({
        accessKeyId: 'AKIAIOSFODNN7EXAMPLE',
        secretAccessKey: 'wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY',
        region: 'us-east-1',
        bucket: 'pipeshub',
      })
      const stored = new Map<string, Buffer>()
      const sdk = (provider as unknown as { s3: Record<string, unknown> }).s3
      const getObject = sinon.stub().callsFake((params: { Bucket: string; Key: string }) => ({
        promise: async () => {
          const body = stored.get(`${params.Bucket}/${params.Key}`)
          if (!body) throw Object.assign(new Error('NoSuchKey'), { code: 'NoSuchKey' })
          return { Body: body }
        },
      }))
      const headObject = sinon.stub().callsFake((params: { Bucket: string; Key: string }) => ({
        promise: async () => {
          if (!stored.has(`${params.Bucket}/${params.Key}`)) throw Object.assign(new Error('NotFound'), { code: 'NotFound' })
          return { ETag: '"e1"', ContentLength: stored.get(`${params.Bucket}/${params.Key}`)!.length }
        },
      }))
      sdk.getObject = getObject
      sdk.headObject = headObject
      const adapter = new StorageServiceAdapter(provider)

      const placeholder: any = {
        _id: 'doc-1',
        documentName: 'zephyr',
        documentPath: `${ORG}/PipesHub/KnowledgeBase/private/u1`,
        isVersionedFile: true,
        save: sinon.stub().resolves(),
      }
      sinon.stub(DocumentModel, 'create').resolves(placeholder)
      sinon.stub(DocumentModel, 'findOne').resolves(placeholder)

      const bytes = Buffer.from('# Zephyr\n')
      const service = new UploadDocumentService(
        adapter,
        { buffer: bytes, originalname: 'zephyr.md', size: bytes.length, mimetype: 'text/markdown' } as any,
        StorageVendor.S3,
        { get: sinon.stub(), set: sinon.stub() } as any,
        { storageType: 's3', endpoint: 'http://localhost:3000' } as any,
      )
      const req = {
        user: { orgId: ORG, userId: '507f1f77bcf86cd799439012' },
        body: { documentName: 'zephyr', documentPath: 'KnowledgeBase/private/u1', isVersionedFile: 'true' },
      } as any
      const res = { status: sinon.stub().returnsThis(), json: sinon.stub(), setHeader: sinon.stub() } as any
      const next = sinon.stub()

      await withTokenOrg(service).uploadDocument(req, res, next)

      // A small file still goes straight to the store: storage answers with the signed URL.
      expect(res.status.calledWith(HTTP_STATUS.PERMANENT_REDIRECT)).to.equal(true)
      const signed = String(res.setHeader.getCalls().find((c: sinon.SinonSpyCall) => c.args[0] === 'Location')!.args[1])
      expect(signed.startsWith(origin)).to.equal(true)
      const key = `${ORG}/PipesHub/KnowledgeBase/private/u1/doc-1/current/zephyr.md`
      const savedUrl: string = placeholder.s3.url
      expect(savedUrl).to.equal(signed.split('?')[0])

      // The client PUTs the bytes to the signed URL; the store now holds them under the signed key.
      stored.set(`pipeshub/${key}`, bytes)

      const read = await adapter.getBufferFromStorageService(placeholder)
      expect(read.data).to.deep.equal(bytes)
      expect(getObject.firstCall.args[0]).to.deep.equal({ Bucket: 'pipeshub', Key: key })
      expect(await adapter.objectExists(placeholder)).to.equal(true)
      expect(await adapter.statObject(placeholder)).to.include({ size: bytes.length, etag: 'e1' })

      // One form for every write: the upload saved what the provider's own writes save for the key.
      expect(savedUrl).to.equal(provider.getObjectUrl(key))
    })
  }
})
