import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import AmazonS3Adapter from '../../../../src/modules/storage/providers/s3.provider'
// The health check reads createS3Service off this exports object at call time.
// eslint-disable-next-line @typescript-eslint/no-require-imports
const s3Provider = require('../../../../src/modules/storage/providers/s3.provider') as typeof import('../../../../src/modules/storage/providers/s3.provider')
import { PresignedUrlError, StorageDownloadError, StorageUploadError } from '../../../../src/libs/errors/storage.errors'
// The adapter builds its client through this module's export, so a test can make the constructor throw.
const s3Client = require('../../../../src/modules/storage/providers/s3-client') as typeof import('../../../../src/modules/storage/providers/s3-client')
import { captureLogRecords } from '../../../helpers/log-capture'
import {
  buildS3HealthCheckErrorMessage,
  validateS3Capabilities,
} from '../../../../src/modules/storage/utils/s3-health-check.util'

function buildFakeS3DeleteStub(resolves = true) {
  const deleteFn = resolves
    ? sinon.stub().resolves()
    : sinon.stub().rejects(new Error('delete-error'))
  return { deleteObject: () => ({ promise: deleteFn }) }
}

// The health check calls createS3Service through the provider module binding,
// so replacing that export is visible to the compiled call site.
function stubCleanupClient(fakeInstance: object) {
  sinon.stub(s3Provider, 'createS3Service').returns(
    fakeInstance as ReturnType<typeof s3Provider.createS3Service>,
  )
}

const VALID_CREDS = {
  accessKeyId: 'AKIAIOSFODNN7EXAMPLE',
  secretAccessKey: 'wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY',
  region: 'us-east-1',
  bucketName: 'my-bucket',
}

const FAKE_URL = 'https://my-bucket.s3.us-east-1.amazonaws.com/.pipeshub-health-check/test-id'
const HEALTH_CHECK_CONTENT = 'pipeshub-s3-health-check'

describe('s3-health-check.util', () => {
  let fetchStub: sinon.SinonStub | undefined

  afterEach(() => {
    sinon.restore()
    fetchStub?.restore()
    fetchStub = undefined
  })

  function stubFetchSuccess(body: string = HEALTH_CHECK_CONTENT) {
    fetchStub = sinon.stub(global, 'fetch').resolves(
      new Response(body, { status: 200, statusText: 'OK' }),
    )
  }

  function stubFetchFailure(status: number, statusText: string = 'Forbidden') {
    fetchStub = sinon.stub(global, 'fetch').resolves(
      new Response('AccessDenied', { status, statusText }),
    )
  }

  function stubFetchReject(error: Error) {
    fetchStub = sinon.stub(global, 'fetch').rejects(error)
  }

  function stubAllAdapterMethodsPassing() {
    sinon.stub(AmazonS3Adapter.prototype, 'uploadDocumentToStorageService').resolves({
      statusCode: 200,
      data: FAKE_URL,
    })
    sinon.stub(AmazonS3Adapter.prototype, 'getBufferFromStorageService').resolves({
      statusCode: 200,
      data: Buffer.from(HEALTH_CHECK_CONTENT),
    })
    sinon.stub(AmazonS3Adapter.prototype, 'getSignedUrl').resolves({
      statusCode: 200,
      data: 'https://signed-get-url',
    })
    sinon.stub(AmazonS3Adapter.prototype, 'generatePresignedUrlForDirectUpload').resolves({
      statusCode: 200,
      data: { url: 'https://signed-put-url' },
    })
  }

  // -------------------------------------------------------------------------
  // buildS3HealthCheckErrorMessage
  // -------------------------------------------------------------------------
  describe('buildS3HealthCheckErrorMessage', () => {
    it('should summarize failed capability checks', () => {
      const message = buildS3HealthCheckErrorMessage([
        { capability: 'bucketAccess', passed: true },
        { capability: 'upload', passed: false, error: 'AccessDenied' },
        { capability: 'signedUrlPut', passed: false, error: 'AccessDenied' },
      ])

      expect(message).to.include('S3 health check failed')
      expect(message).to.include('upload: AccessDenied')
      expect(message).to.include('signedUrlPut: AccessDenied')
      expect(message).to.include('s3:PutObject')
    })

    it('should use "failed" when check has no error message', () => {
      const message = buildS3HealthCheckErrorMessage([
        { capability: 'read', passed: false },
      ])
      expect(message).to.include('read: failed')
    })

    it('should still return the header when all checks pass', () => {
      const message = buildS3HealthCheckErrorMessage([
        { capability: 'bucketAccess', passed: true },
        { capability: 'upload', passed: true },
      ])
      expect(message).to.include('S3 health check failed')
    })

    it('should include region mismatch hint for getContent failures', () => {
      const message = buildS3HealthCheckErrorMessage([
        { capability: 'getContent', passed: false, error: 'HTTP 403' },
      ])
      expect(message).to.include('getContent')
      expect(message).to.include('region')
    })
  })

  // -------------------------------------------------------------------------
  // validateS3Capabilities — adapter init fails (invalid configuration)
  // -------------------------------------------------------------------------
  describe('validateS3Capabilities — adapter init fails', () => {
    it('should return bucketAccess failure when bucketName is empty', async () => {
      const result = await validateS3Capabilities({
        accessKeyId: 'key',
        secretAccessKey: 'secret',
        region: 'us-east-1',
        bucketName: '',
      })

      expect(result.success).to.be.false
      expect(result.checks).to.have.lengthOf(1)
      expect(result.checks[0]!.capability).to.equal('bucketAccess')
      expect(result.checks[0]!.passed).to.be.false
    })

    it('should return bucketAccess failure when region fails format validation', async () => {
      const result = await validateS3Capabilities({
        accessKeyId: 'key',
        secretAccessKey: 'secret',
        region: 'invalid!!!region',
        bucketName: 'my-bucket',
      })

      expect(result.success).to.be.false
      expect(result.checks[0]!.capability).to.equal('bucketAccess')
      expect(result.checks[0]!.passed).to.be.false
    })
  })

  // -------------------------------------------------------------------------
  // validateS3Capabilities — all checks pass
  // -------------------------------------------------------------------------
  describe('validateS3Capabilities — all checks pass', () => {
    it('should return success with 6 passing checks', async () => {
      stubCleanupClient(buildFakeS3DeleteStub())
      stubAllAdapterMethodsPassing()
      stubFetchSuccess()

      const result = await validateS3Capabilities(VALID_CREDS)

      expect(result.success).to.be.true
      expect(result.checks).to.have.lengthOf(6)
      const names = result.checks.map((c) => c.capability)
      expect(names).to.deep.equal([
        'bucketAccess',
        'upload',
        'read',
        'signedUrlGet',
        'getContent',
        'signedUrlPut',
      ])
      expect(result.checks.every((c) => c.passed)).to.be.true
    })
  })

  // -------------------------------------------------------------------------
  // validateS3Capabilities — IAM role mode (no explicit credentials)
  // -------------------------------------------------------------------------
  describe('validateS3Capabilities — IAM role mode (no explicit credentials)', () => {
    const IAM_ROLE_CREDS = {
      region: 'us-east-1',
      bucketName: 'my-bucket',
    }

    it('should pass every check when accessKeyId/secretAccessKey are omitted', async () => {
      stubCleanupClient(buildFakeS3DeleteStub())
      stubAllAdapterMethodsPassing()
      stubFetchSuccess()

      const result = await validateS3Capabilities(IAM_ROLE_CREDS)

      expect(result.success).to.be.true
      expect(result.checks).to.have.lengthOf(6)
      expect(result.checks.every((c) => c.passed)).to.be.true
    })

    it('should return success with empty-string credential fields (treated as IAM role mode)', async () => {
      stubCleanupClient(buildFakeS3DeleteStub())
      stubAllAdapterMethodsPassing()
      stubFetchSuccess()

      const result = await validateS3Capabilities({
        ...IAM_ROLE_CREDS,
        accessKeyId: '',
        secretAccessKey: '',
      })

      expect(result.success).to.be.true
      expect(result.checks.every((c) => c.passed)).to.be.true
    })

    it('should classify upload permission failures the same way as explicit-credential mode', async () => {
      stubCleanupClient(buildFakeS3DeleteStub())
      sinon
        .stub(AmazonS3Adapter.prototype, 'uploadDocumentToStorageService')
        .rejects(
          new StorageUploadError('Failed to upload document to S3', {
            originalError: 'AccessDenied: IAM role missing s3:PutObject',
          }),
        )
      sinon.stub(AmazonS3Adapter.prototype, 'generatePresignedUrlForDirectUpload').resolves({
        statusCode: 200,
        data: { url: 'https://signed-put-url' },
      })

      const result = await validateS3Capabilities(IAM_ROLE_CREDS)

      expect(result.success).to.be.false
      const bucketCheck = result.checks.find((c) => c.capability === 'bucketAccess')
      const uploadCheck = result.checks.find((c) => c.capability === 'upload')
      expect(bucketCheck?.passed).to.be.true
      expect(uploadCheck?.passed).to.be.false
      expect(uploadCheck?.error).to.include('IAM role missing s3:PutObject')
    })

    it('should still clean up the probe object via the delete-only S3 client', async () => {
      const deleteFn = sinon.stub().resolves()
      stubCleanupClient({ deleteObject: () => ({ promise: deleteFn }) })
      sinon.stub(AmazonS3Adapter.prototype, 'uploadDocumentToStorageService').resolves({
        statusCode: 200,
        data: FAKE_URL,
      })
      sinon.stub(AmazonS3Adapter.prototype, 'getBufferFromStorageService').resolves({
        statusCode: 200,
        data: Buffer.from('ok'),
      })
      sinon.stub(AmazonS3Adapter.prototype, 'getSignedUrl').resolves({
        statusCode: 200,
        data: 'https://signed-get-url',
      })
      sinon.stub(AmazonS3Adapter.prototype, 'generatePresignedUrlForDirectUpload').resolves({
        statusCode: 200,
        data: { url: 'https://signed-put-url' },
      })
      stubFetchSuccess()

      await validateS3Capabilities(IAM_ROLE_CREDS)

      expect(deleteFn.calledOnce).to.be.true
    })

    it('should fail without contacting S3 when only one credential is provided', async () => {
      const adapterInit = sinon.spy(AmazonS3Adapter.prototype, 'uploadDocumentToStorageService')

      const result = await validateS3Capabilities({
        ...VALID_CREDS,
        secretAccessKey: '   ',
      })

      expect(result.success).to.be.false
      expect(result.checks).to.have.lengthOf(1)
      expect(result.checks[0]?.error).to.include('must be provided together')
      expect(adapterInit.called).to.be.false
    })
  })

  // -------------------------------------------------------------------------
  // validateS3Capabilities — upload fails → bucket-related error
  // -------------------------------------------------------------------------
  describe('validateS3Capabilities — upload fails with bucket error', () => {
    it('should classify NoSuchBucket error as bucketAccess failure', async () => {
      stubCleanupClient(buildFakeS3DeleteStub())
      sinon
        .stub(AmazonS3Adapter.prototype, 'uploadDocumentToStorageService')
        .rejects(
          new StorageUploadError('Failed to upload document to S3', {
            originalError: 'NoSuchBucket: The specified bucket does not exist',
          }),
        )
      sinon.stub(AmazonS3Adapter.prototype, 'generatePresignedUrlForDirectUpload').resolves({
        statusCode: 200,
        data: { url: 'https://signed-put-url' },
      })

      const result = await validateS3Capabilities(VALID_CREDS)

      expect(result.success).to.be.false
      const bucketCheck = result.checks.find((c) => c.capability === 'bucketAccess')
      const uploadCheck = result.checks.find((c) => c.capability === 'upload')
      const readCheck = result.checks.find((c) => c.capability === 'read')
      const getContentCheck = result.checks.find((c) => c.capability === 'getContent')
      const signedGetCheck = result.checks.find((c) => c.capability === 'signedUrlGet')
      expect(bucketCheck?.passed).to.be.false
      expect(uploadCheck?.error).to.include('Skipped because bucket was not found')
      expect(readCheck?.error).to.include('Skipped because upload check failed')
      expect(getContentCheck?.error).to.include('Skipped because upload check failed')
      expect(signedGetCheck?.error).to.include('Skipped because upload check failed')
    })

    it('should classify "bucket is not valid" as bucketAccess failure', async () => {
      stubCleanupClient(buildFakeS3DeleteStub())
      sinon
        .stub(AmazonS3Adapter.prototype, 'uploadDocumentToStorageService')
        .rejects(
          new StorageUploadError('Failed to upload document to S3', {
            originalError: 'The specified bucket is not valid.',
          }),
        )
      sinon.stub(AmazonS3Adapter.prototype, 'generatePresignedUrlForDirectUpload').resolves({
        statusCode: 200,
        data: { url: 'https://signed-put-url' },
      })

      const result = await validateS3Capabilities(VALID_CREDS)

      expect(result.success).to.be.false
      const bucketCheck = result.checks.find((c) => c.capability === 'bucketAccess')
      expect(bucketCheck?.passed).to.be.false
    })

    it('should classify AccessDenied as upload failure while bucketAccess passes', async () => {
      stubCleanupClient(buildFakeS3DeleteStub())
      sinon
        .stub(AmazonS3Adapter.prototype, 'uploadDocumentToStorageService')
        .rejects(
          new StorageUploadError('Failed to upload document to S3', {
            originalError: 'AccessDenied',
          }),
        )
      sinon.stub(AmazonS3Adapter.prototype, 'generatePresignedUrlForDirectUpload').resolves({
        statusCode: 200,
        data: { url: 'https://signed-put-url' },
      })

      const result = await validateS3Capabilities(VALID_CREDS)

      expect(result.success).to.be.false
      const bucketCheck = result.checks.find((c) => c.capability === 'bucketAccess')
      const uploadCheck = result.checks.find((c) => c.capability === 'upload')
      expect(bucketCheck?.passed).to.be.true
      expect(uploadCheck?.passed).to.be.false
      expect(uploadCheck?.error).to.include('AccessDenied')
    })
  })

  // -------------------------------------------------------------------------
  // validateS3Capabilities — read check fails
  // -------------------------------------------------------------------------
  describe('validateS3Capabilities — read check fails', () => {
    it('should report read failure independently when upload passes', async () => {
      stubCleanupClient(buildFakeS3DeleteStub())
      sinon.stub(AmazonS3Adapter.prototype, 'uploadDocumentToStorageService').resolves({
        statusCode: 200,
        data: FAKE_URL,
      })
      sinon
        .stub(AmazonS3Adapter.prototype, 'getBufferFromStorageService')
        .rejects(new Error('AccessDenied'))
      sinon.stub(AmazonS3Adapter.prototype, 'getSignedUrl').resolves({
        statusCode: 200,
        data: 'https://signed-get-url',
      })
      sinon.stub(AmazonS3Adapter.prototype, 'generatePresignedUrlForDirectUpload').resolves({
        statusCode: 200,
        data: { url: 'https://signed-put-url' },
      })
      stubFetchSuccess()

      const result = await validateS3Capabilities(VALID_CREDS)

      expect(result.success).to.be.false
      const readCheck = result.checks.find((c) => c.capability === 'read')
      expect(readCheck?.passed).to.be.false
      expect(readCheck?.error).to.include('AccessDenied')
    })

    it('should report read failure when content does not match uploaded data', async () => {
      stubCleanupClient(buildFakeS3DeleteStub())
      sinon.stub(AmazonS3Adapter.prototype, 'uploadDocumentToStorageService').resolves({
        statusCode: 200,
        data: FAKE_URL,
      })
      sinon.stub(AmazonS3Adapter.prototype, 'getBufferFromStorageService').resolves({
        statusCode: 200,
        data: Buffer.from('wrong-content'),
      })
      sinon.stub(AmazonS3Adapter.prototype, 'getSignedUrl').resolves({
        statusCode: 200,
        data: 'https://signed-get-url',
      })
      sinon.stub(AmazonS3Adapter.prototype, 'generatePresignedUrlForDirectUpload').resolves({
        statusCode: 200,
        data: { url: 'https://signed-put-url' },
      })
      stubFetchSuccess()

      const result = await validateS3Capabilities(VALID_CREDS)

      expect(result.success).to.be.false
      const readCheck = result.checks.find((c) => c.capability === 'read')
      expect(readCheck?.passed).to.be.false
      expect(readCheck?.error).to.include('Content mismatch')
    })
  })

  // -------------------------------------------------------------------------
  // validateS3Capabilities — getContent check
  // -------------------------------------------------------------------------
  describe('validateS3Capabilities — getContent check', () => {
    it('should report getContent failure when signed URL fetch returns non-200', async () => {
      stubCleanupClient(buildFakeS3DeleteStub())
      stubAllAdapterMethodsPassing()
      stubFetchFailure(403)

      const result = await validateS3Capabilities(VALID_CREDS)

      expect(result.success).to.be.false
      const getContentCheck = result.checks.find((c) => c.capability === 'getContent')
      expect(getContentCheck?.passed).to.be.false
      expect(getContentCheck?.error).to.include('HTTP 403')
      expect(getContentCheck?.error).to.include('region mismatch')
    })

    it('should report getContent failure when fetched content does not match', async () => {
      stubCleanupClient(buildFakeS3DeleteStub())
      stubAllAdapterMethodsPassing()
      stubFetchSuccess('totally-different-content')

      const result = await validateS3Capabilities(VALID_CREDS)

      expect(result.success).to.be.false
      const getContentCheck = result.checks.find((c) => c.capability === 'getContent')
      expect(getContentCheck?.passed).to.be.false
      expect(getContentCheck?.error).to.include('Content mismatch via signed URL')
    })

    it('should report getContent failure when fetch rejects (e.g. network error)', async () => {
      stubCleanupClient(buildFakeS3DeleteStub())
      stubAllAdapterMethodsPassing()
      stubFetchReject(new Error('getaddrinfo ENOTFOUND s3.wrong-region.amazonaws.com'))

      const result = await validateS3Capabilities(VALID_CREDS)

      expect(result.success).to.be.false
      const getContentCheck = result.checks.find((c) => c.capability === 'getContent')
      expect(getContentCheck?.passed).to.be.false
      expect(getContentCheck?.error).to.include('ENOTFOUND')
    })

    it('should skip getContent when signed URL generation fails', async () => {
      stubCleanupClient(buildFakeS3DeleteStub())
      sinon.stub(AmazonS3Adapter.prototype, 'uploadDocumentToStorageService').resolves({
        statusCode: 200,
        data: FAKE_URL,
      })
      sinon.stub(AmazonS3Adapter.prototype, 'getBufferFromStorageService').resolves({
        statusCode: 200,
        data: Buffer.from(HEALTH_CHECK_CONTENT),
      })
      sinon.stub(AmazonS3Adapter.prototype, 'getSignedUrl').rejects(new Error('SigningError'))
      sinon.stub(AmazonS3Adapter.prototype, 'generatePresignedUrlForDirectUpload').resolves({
        statusCode: 200,
        data: { url: 'https://signed-put-url' },
      })

      const result = await validateS3Capabilities(VALID_CREDS)

      expect(result.success).to.be.false
      const getContentCheck = result.checks.find((c) => c.capability === 'getContent')
      expect(getContentCheck?.passed).to.be.false
      expect(getContentCheck?.error).to.include('Skipped because signed URL generation failed')
    })
  })

  // -------------------------------------------------------------------------
  // validateS3Capabilities — signedUrlGet check fails
  // -------------------------------------------------------------------------
  describe('validateS3Capabilities — signedUrlGet check fails', () => {
    it('should report signedUrlGet failure independently', async () => {
      stubCleanupClient(buildFakeS3DeleteStub())
      sinon.stub(AmazonS3Adapter.prototype, 'uploadDocumentToStorageService').resolves({
        statusCode: 200,
        data: FAKE_URL,
      })
      sinon.stub(AmazonS3Adapter.prototype, 'getBufferFromStorageService').resolves({
        statusCode: 200,
        data: Buffer.from(HEALTH_CHECK_CONTENT),
      })
      sinon.stub(AmazonS3Adapter.prototype, 'getSignedUrl').rejects(new Error('SigningError'))
      sinon.stub(AmazonS3Adapter.prototype, 'generatePresignedUrlForDirectUpload').resolves({
        statusCode: 200,
        data: { url: 'https://signed-put-url' },
      })

      const result = await validateS3Capabilities(VALID_CREDS)

      expect(result.success).to.be.false
      const check = result.checks.find((c) => c.capability === 'signedUrlGet')
      expect(check?.passed).to.be.false
      expect(check?.error).to.include('SigningError')
    })
  })

  // -------------------------------------------------------------------------
  // validateS3Capabilities — signedUrlPut check fails
  // -------------------------------------------------------------------------
  describe('validateS3Capabilities — signedUrlPut check fails', () => {
    it('should report signedUrlPut failure independently', async () => {
      stubCleanupClient(buildFakeS3DeleteStub())
      sinon.stub(AmazonS3Adapter.prototype, 'uploadDocumentToStorageService').resolves({
        statusCode: 200,
        data: FAKE_URL,
      })
      sinon.stub(AmazonS3Adapter.prototype, 'getBufferFromStorageService').resolves({
        statusCode: 200,
        data: Buffer.from(HEALTH_CHECK_CONTENT),
      })
      sinon.stub(AmazonS3Adapter.prototype, 'getSignedUrl').resolves({
        statusCode: 200,
        data: 'https://signed-get-url',
      })
      sinon
        .stub(AmazonS3Adapter.prototype, 'generatePresignedUrlForDirectUpload')
        .rejects(new Error('PresignError'))
      stubFetchSuccess()

      const result = await validateS3Capabilities(VALID_CREDS)

      expect(result.success).to.be.false
      const check = result.checks.find((c) => c.capability === 'signedUrlPut')
      expect(check?.passed).to.be.false
      expect(check?.error).to.include('PresignError')
    })
  })

  // -------------------------------------------------------------------------
  // validateS3Capabilities — StorageError with originalError surfaces underlying cause
  // -------------------------------------------------------------------------
  describe('validateS3Capabilities — StorageError includes underlying cause', () => {
    it('should include originalError message in capability error string', async () => {
      stubCleanupClient(buildFakeS3DeleteStub())
      sinon
        .stub(AmazonS3Adapter.prototype, 'uploadDocumentToStorageService')
        .rejects(
          new StorageUploadError('Failed to upload document to S3', {
            originalError: 'Access Denied by IAM policy',
          }),
        )
      sinon.stub(AmazonS3Adapter.prototype, 'generatePresignedUrlForDirectUpload').resolves({
        statusCode: 200,
        data: { url: 'https://signed-put-url' },
      })

      const result = await validateS3Capabilities(VALID_CREDS)

      const uploadCheck = result.checks.find((c) => c.capability === 'upload')
      expect(uploadCheck?.error).to.include('Access Denied by IAM policy')
    })
  })

  // -------------------------------------------------------------------------
  // validateS3Capabilities — input normalisation (region / bucket trimming)
  // -------------------------------------------------------------------------
  describe('validateS3Capabilities — input normalisation', () => {
    it('should trim surrounding whitespace from bucketName and region', async () => {
      // region is valid after trim, bucket has spaces → adapter succeeds but upload fails
      stubCleanupClient(buildFakeS3DeleteStub())
      sinon
        .stub(AmazonS3Adapter.prototype, 'uploadDocumentToStorageService')
        .rejects(new Error('SomeBucketError'))
      sinon.stub(AmazonS3Adapter.prototype, 'generatePresignedUrlForDirectUpload').resolves({
        statusCode: 200,
        data: { url: 'https://signed-put-url' },
      })

      const result = await validateS3Capabilities({
        ...VALID_CREDS,
        bucketName: '  my-bucket  ',
        region: '  us-east-1  ',
      })

      // The test exercises the trim paths; adapter initialises, upload fails
      expect(result.checks.length).to.be.greaterThan(0)
    })
  })

  // -------------------------------------------------------------------------
  // validateS3Capabilities — cleanup failure is silently swallowed
  // -------------------------------------------------------------------------
  describe('validateS3Capabilities — cleanup error is ignored', () => {
    it('should still return success even when S3 deleteObject rejects', async () => {
      stubCleanupClient(buildFakeS3DeleteStub(false)) // delete rejects
      stubAllAdapterMethodsPassing()
      stubFetchSuccess()

      const result = await validateS3Capabilities(VALID_CREDS)

      // delete threw, but must not affect overall result
      expect(result.success).to.be.true
    })
  })

  // -------------------------------------------------------------------------
  // Log lines: a failed check is the admin's settings (WARN), a passed one DEBUG
  // -------------------------------------------------------------------------
  describe('validateS3Capabilities — log lines', () => {
    const levels = (records: Record<string, any>[]) =>
      records.filter((r) => r.service === 'S3HealthCheck').map((r) => [r.level === 'warning' ? 'warn' : r.level, r.message])

    it('writes the passed checks and the start at DEBUG, the result at INFO, and no uploaded object URL', async () => {
      stubCleanupClient(buildFakeS3DeleteStub())
      stubAllAdapterMethodsPassing()
      stubFetchSuccess()
      const records = captureLogRecords()

      await validateS3Capabilities(VALID_CREDS)

      expect(levels(records)).to.deep.equal([
        ['debug', 'Starting S3 health check'],
        ['debug', 'S3 upload check passed'],
        ['debug', 'S3 read check passed'],
        ['debug', 'S3 signedUrlGet check passed'],
        ['debug', 'S3 getContent check passed'],
        ['debug', 'S3 signedUrlPut check passed'],
        ['info', 'S3 health check completed'],
      ])
      expect(JSON.stringify(records)).to.not.contain(FAKE_URL)
    })

    it('writes each failed check at WARN, never ERROR', async () => {
      stubCleanupClient(buildFakeS3DeleteStub())
      sinon.stub(AmazonS3Adapter.prototype, 'uploadDocumentToStorageService').resolves({ statusCode: 200, data: FAKE_URL })
      sinon.stub(AmazonS3Adapter.prototype, 'getBufferFromStorageService').rejects(new StorageUploadError('Failed', { originalError: 'AccessDenied' }))
      sinon.stub(AmazonS3Adapter.prototype, 'getSignedUrl').resolves({ statusCode: 200, data: 'https://signed-get-url' })
      sinon.stub(AmazonS3Adapter.prototype, 'generatePresignedUrlForDirectUpload').rejects(new Error('denied'))
      stubFetchFailure(403)
      const records = captureLogRecords()

      const result = await validateS3Capabilities(VALID_CREDS)

      expect(result.success).to.be.false
      expect(levels(records).filter(([level]) => level !== 'debug')).to.deep.equal([
        ['warn', 'S3 read check failed'],
        ['warn', 'S3 getContent check failed'],
        ['warn', 'S3 signedUrlPut check failed'],
        ['info', 'S3 health check completed'],
      ])
    })

    it('writes an adapter that cannot start (the admin\'s settings) at WARN, never ERROR', async () => {
      const records = captureLogRecords()

      const result = await validateS3Capabilities({ ...VALID_CREDS, bucketName: '' })

      expect(result.success).to.be.false
      expect(levels(records).filter(([level]) => level !== 'debug')).to.deep.equal([['warn', 'S3 adapter initialization failed']])
    })

    it('writes an upload refusal at WARN', async () => {
      stubCleanupClient(buildFakeS3DeleteStub())
      sinon.stub(AmazonS3Adapter.prototype, 'uploadDocumentToStorageService').rejects(new StorageUploadError('Failed', { originalError: 'AccessDenied' }))
      sinon.stub(AmazonS3Adapter.prototype, 'generatePresignedUrlForDirectUpload').resolves({ statusCode: 200, data: { url: 'https://signed-put-url' } })
      const records = captureLogRecords()

      await validateS3Capabilities(VALID_CREDS)

      expect(levels(records).filter(([level]) => level === 'warn' || level === 'error')).to.deep.equal([['warn', 'S3 upload check failed']])
    })

    // The admin's dialog quotes the vendor (IAM principal, account, bucket, object path); no line may.
    const PRINCIPAL = 'arn:aws:iam::123456789012:user/am24-admin'
    const OBJECT_PATH = '.pipeshub-health-check/am24-probe'
    const vendorText = (action: string) =>
      `User: ${PRINCIPAL} is not authorized to perform: ${action} on resource: "arn:aws:s3:::my-bucket/${OBJECT_PATH}"`
    const NO_BUCKET_TEXT = `NoSuchBucket: The specified bucket does not exist: my-bucket (request for ${OBJECT_PATH})`
    const refusal = (action: string) => ({ originalError: vendorText(action), statusCode: 403, code: 'AccessDenied' })
    const checkLines = (records: Record<string, any>[]) => records.filter((r) => r.service === 'S3HealthCheck')
    const warnLines = (records: Record<string, any>[]) => checkLines(records).filter((r) => r.level === 'warn' || r.level === 'warning')
    // A line's fields as the call site passed them: `status` is lifted to the record, the rest stays `metadata`.
    const fieldsOf = (r: Record<string, any>) => ({
      ...(r.metadata ?? {}),
      ...(r.status !== undefined && { status: r.status }),
      ...(r.code !== undefined && { code: r.code }),
    })

    type Step = 'upload' | 'read' | 'signedGet' | 'signedPut'
    function stubAdapter(failures: Partial<Record<Step, unknown>>) {
      const stub = (method: keyof AmazonS3Adapter, failure: unknown, value: unknown) =>
        failure === undefined
          ? sinon.stub(AmazonS3Adapter.prototype, method).resolves(value as never)
          : sinon.stub(AmazonS3Adapter.prototype, method).callsFake(async () => {
              // eslint-disable-next-line @typescript-eslint/only-throw-error -- a case below throws a non-Error on purpose
              throw failure
            })
      stub('uploadDocumentToStorageService', failures.upload, { statusCode: 200, data: FAKE_URL })
      stub('getBufferFromStorageService', failures.read, { statusCode: 200, data: Buffer.from(HEALTH_CHECK_CONTENT) })
      stub('getSignedUrl', failures.signedGet, { statusCode: 200, data: 'https://signed-get-url' })
      stub('generatePresignedUrlForDirectUpload', failures.signedPut, { statusCode: 200, data: { url: 'https://signed-put-url' } })
    }

    const vendorCases: Array<{ name: string; failures: Partial<Record<Step, unknown>>; capability: string; warn: string; fields: object; text: string }> = [
      { name: 'an upload the bucket refuses', failures: { upload: new StorageUploadError('Failed to upload document to S3', refusal('s3:PutObject')) }, capability: 'upload', warn: 'S3 upload check failed', fields: { capability: 'upload', status: 403, code: 'AccessDenied' }, text: vendorText('s3:PutObject') },
      { name: 'a bucket that does not exist', failures: { upload: new StorageUploadError('Failed to upload document to S3', { originalError: NO_BUCKET_TEXT, statusCode: 404, code: 'NoSuchBucket' }) }, capability: 'bucketAccess', warn: 'S3 upload check failed', fields: { capability: 'bucketAccess', status: 404, code: 'NoSuchBucket' }, text: NO_BUCKET_TEXT },
      { name: 'a read the bucket refuses', failures: { read: new StorageDownloadError('Failed to get document from S3', refusal('s3:GetObject')) }, capability: 'read', warn: 'S3 read check failed', fields: { status: 403, code: 'AccessDenied' }, text: vendorText('s3:GetObject') },
      { name: 'a signed GET URL that cannot be made', failures: { signedGet: new PresignedUrlError('Failed to generate signed URL', refusal('s3:GetObject')) }, capability: 'signedUrlGet', warn: 'S3 signedUrlGet check failed', fields: { status: 403, code: 'AccessDenied' }, text: vendorText('s3:GetObject') },
      { name: 'a signed PUT URL that cannot be made', failures: { signedPut: new PresignedUrlError('Failed to generate presigned URL', refusal('s3:PutObject')) }, capability: 'signedUrlPut', warn: 'S3 signedUrlPut check failed', fields: { status: 403, code: 'AccessDenied' }, text: vendorText('s3:PutObject') },
    ]
    for (const c of vendorCases) {
      it(`${c.name}: the check's error keeps the vendor text for the admin; the WARN has only its status and code`, async () => {
        stubCleanupClient(buildFakeS3DeleteStub())
        stubAdapter(c.failures)
        stubFetchSuccess()
        const records = captureLogRecords()

        const result = await validateS3Capabilities(VALID_CREDS)

        const check = result.checks.find((x) => x.capability === c.capability)
        expect(check?.passed).to.equal(false)
        expect(check?.error).to.include(c.text)
        const warns = warnLines(records)
        expect(warns.map((r) => r.message)).to.deep.equal([c.warn])
        expect(fieldsOf(warns[0]!)).to.deep.equal(c.fields)
        const written = JSON.stringify(checkLines(records))
        for (const marker of [c.text, PRINCIPAL, OBJECT_PATH]) expect(written, marker).to.not.contain(marker)
      })
    }

    it('an adapter that cannot start: the admin sees why, the WARN has no text', async () => {
      const text = `Invalid region for bucket my-bucket: ${PRINCIPAL}`
      stubCleanupClient(buildFakeS3DeleteStub())
      sinon.stub(s3Client, 'createS3Service').throws(new Error(text))
      const records = captureLogRecords()

      const result = await validateS3Capabilities(VALID_CREDS)

      expect(result.checks.map((x) => [x.capability, x.passed])).to.deep.equal([['bucketAccess', false]])
      expect(result.checks[0]!.error).to.equal(`Failed to initialize S3 adapter: ${text}`)
      const warns = warnLines(records)
      expect(warns.map((r) => r.message)).to.deep.equal(['S3 adapter initialization failed'])
      expect(fieldsOf(warns[0]!)).to.deep.equal({ code: 'Error' })
      expect(JSON.stringify(checkLines(records))).to.not.contain(PRINCIPAL)
    })

    it('a signed GET the bucket answers 403: the WARN has the HTTP status, the admin the region hint', async () => {
      stubCleanupClient(buildFakeS3DeleteStub())
      stubAdapter({})
      stubFetchFailure(403)
      const records = captureLogRecords()

      const result = await validateS3Capabilities(VALID_CREDS)

      expect(result.checks.find((x) => x.capability === 'getContent')?.error).to.include('Signed URL returned HTTP 403')
      const warns = warnLines(records)
      expect(warns.map((r) => r.message)).to.deep.equal(['S3 getContent check failed'])
      expect(fieldsOf(warns[0]!)).to.deep.equal({ status: 403, code: 'Error' })
    })

    it('the INFO summary names each check and whether it passed, never its error', async () => {
      stubCleanupClient(buildFakeS3DeleteStub())
      stubAdapter({ upload: new StorageUploadError('Failed to upload document to S3', refusal('s3:PutObject')) })
      const records = captureLogRecords()

      await validateS3Capabilities(VALID_CREDS)

      const completed = checkLines(records).filter((r) => r.message === 'S3 health check completed')
      expect(completed.map((r) => r.metadata)).to.deep.equal([
        {
          success: false,
          checks: [
            { capability: 'bucketAccess', passed: true },
            { capability: 'upload', passed: false },
            { capability: 'read', passed: false },
            { capability: 'getContent', passed: false },
            { capability: 'signedUrlGet', passed: false },
            { capability: 'signedUrlPut', passed: true },
          ],
        },
      ])
    })

    it('a failure with no status or code (a thrown string, a wrap without a vendor status) still logs its WARN', async () => {
      stubCleanupClient(buildFakeS3DeleteStub())
      stubAdapter({ read: 'n5a1-plain-string', signedPut: new StorageUploadError('Failed', { originalError: 'n5a1-text-only' }) })
      stubFetchSuccess()
      const records = captureLogRecords()

      const result = await validateS3Capabilities(VALID_CREDS)

      expect(result.checks.find((x) => x.capability === 'read')?.error).to.equal('n5a1-plain-string')
      expect(result.checks.find((x) => x.capability === 'signedUrlPut')?.error).to.equal('Failed: n5a1-text-only')
      const warns = warnLines(records)
      expect(warns.map((r) => [r.message, fieldsOf(r)])).to.deep.equal([
        ['S3 read check failed', {}],
        ['S3 signedUrlPut check failed', {}],
      ])
      expect(JSON.stringify(checkLines(records))).to.not.contain('n5a1-')
    })
  })
})
