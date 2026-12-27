import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import {
  FileUploadMetadata,
  PlaceholderResult,
  PlaceholderResultWithMetadata,
  StorageResponseMetadata,
  ProcessedFile,
} from '../../../../src/modules/knowledge_base/utils/utils'
import { processUploadsInBackground, uploadErrorMessage, uploadFileToSignedUrl, UPLOAD_STORAGE_CONCURRENCY } from '../../../../src/modules/knowledge_base/utils/utils';
import { ConnectorServiceCommand } from '../../../../src/libs/commands/connector_service/connector.service.command'

const TEST_GRANT_SCOPE = { secret: 'test-scoped-secret', userId: 'user-1' }

describe('Knowledge Base Utils', () => {
  afterEach(() => {
    sinon.restore()
  })

  describe('Type definitions', () => {
    it('should have correct shape for StorageResponseMetadata', () => {
      const metadata: StorageResponseMetadata = {
        documentId: 'doc-1',
        documentName: 'test.pdf',
      }
      expect(metadata.documentId).to.equal('doc-1')
      expect(metadata.documentName).to.equal('test.pdf')
    })

    it('should have correct shape for PlaceholderResult', () => {
      const result: PlaceholderResult = {
        documentId: 'doc-1',
        documentName: 'test.pdf',
        redirectUrl: 'http://storage/upload',
      }
      expect(result.documentId).to.equal('doc-1')
      expect(result.documentName).to.equal('test.pdf')
      expect(result.redirectUrl).to.equal('http://storage/upload')
    })

    it('should allow optional fields in PlaceholderResult', () => {
      const result: PlaceholderResult = {
        documentId: 'doc-1',
        documentName: 'test.pdf',
      }
      expect(result.upload).to.be.undefined
      expect(result.redirectUrl).to.be.undefined
    })

    it('should have correct shape for FileUploadMetadata', () => {
      const metadata: FileUploadMetadata = {
        file: {
          buffer: Buffer.from('test'),
          originalname: 'test.pdf',
          mimetype: 'application/pdf',
          size: 100,
          fieldname: 'file',
        } as any,
        filePath: '/uploads/test.pdf',
        fileName: 'test.pdf',
        extension: '.pdf',
        correctMimeType: 'application/pdf',
        key: 'doc-1',
        webUrl: 'http://storage/doc-1',
        validLastModified: Date.now(),
        size: 100,
      }
      expect(metadata.fileName).to.equal('test.pdf')
      expect(metadata.extension).to.equal('.pdf')
      expect(metadata.correctMimeType).to.equal('application/pdf')
    })

    it('should have correct shape for PlaceholderResultWithMetadata', () => {
      const combined: PlaceholderResultWithMetadata = {
        placeholderResult: {
          documentId: 'doc-1',
          documentName: 'test.pdf',
        },
        metadata: {
          file: {} as any,
          filePath: '/uploads/test.pdf',
          fileName: 'test.pdf',
          extension: '.pdf',
          correctMimeType: 'application/pdf',
          key: 'doc-1',
          webUrl: 'http://storage/doc-1',
          validLastModified: Date.now(),
          size: 100,
        },
      }
      expect(combined.placeholderResult.documentId).to.equal('doc-1')
      expect(combined.metadata.fileName).to.equal('test.pdf')
    })

    it('should have correct shape for ProcessedFile', () => {
      const processed: ProcessedFile = {
        record: {
          _key: 'r-1',
          orgId: 'org-1',
          recordName: 'test.pdf',
          externalRecordId: 'ext-1',
          recordType: 'FILE',
          origin: 'UPLOAD',
          connectorId: 'knowledgeBase_org-1',
          createdAtTimestamp: Date.now(),
          updatedAtTimestamp: Date.now(),
          sourceCreatedAtTimestamp: Date.now(),
          sourceLastModifiedTimestamp: Date.now(),
          isDeleted: false,
          isArchived: false,
          indexingStatus: 'QUEUED',
          version: 1,
          webUrl: '/record/r-1',
          mimeType: 'application/pdf',
        } as any,
        fileRecord: {
          _key: 'r-1',
          orgId: 'org-1',
          name: 'test.pdf',
          isFile: true,
          extension: '.pdf',
          mimeType: 'application/pdf',
          sizeInBytes: 100,
          webUrl: '/record/r-1',
        } as any,
        filePath: '/uploads/test.pdf',
        lastModified: Date.now(),
      }
      expect(processed.record._key).to.equal('r-1')
      expect(processed.fileRecord.name).to.equal('test.pdf')
      expect(processed.filePath).to.equal('/uploads/test.pdf')
    })

    it('should allow PlaceholderResult with a lazy upload starter', () => {
      const result: PlaceholderResult = {
        documentId: 'doc-1',
        documentName: 'test.pdf',
        upload: () => Promise.resolve(),
        redirectUrl: 'http://storage.example.com/upload?sig=abc',
      }
      expect(result.upload).to.be.a('function')
      expect(result.redirectUrl).to.include('storage.example.com')
    })

    it('should handle null extension in FileUploadMetadata', () => {
      const metadata: FileUploadMetadata = {
        file: {} as any,
        filePath: '/uploads/README',
        fileName: 'README',
        extension: null,
        correctMimeType: 'text/plain',
        key: 'doc-2',
        webUrl: '/record/doc-2',
        validLastModified: Date.now(),
        size: 50,
      }
      expect(metadata.extension).to.be.null
      expect(metadata.fileName).to.equal('README')
    })

    it('should handle zero-size file in FileUploadMetadata', () => {
      const metadata: FileUploadMetadata = {
        file: {} as any,
        filePath: '/uploads/empty.txt',
        fileName: 'empty.txt',
        extension: 'txt',
        correctMimeType: 'text/plain',
        key: 'doc-3',
        webUrl: '/record/doc-3',
        validLastModified: Date.now(),
        size: 0,
      }
      expect(metadata.size).to.equal(0)
    })

    it('should handle multiple PlaceholderResultWithMetadata', () => {
      const results: PlaceholderResultWithMetadata[] = [
        {
          placeholderResult: { documentId: 'doc-1', documentName: 'a.pdf' },
          metadata: {
            file: {} as any,
            filePath: '/a.pdf',
            fileName: 'a.pdf',
            extension: '.pdf',
            correctMimeType: 'application/pdf',
            key: 'k-1',
            webUrl: '/record/k-1',
            validLastModified: Date.now(),
            size: 100,
          },
        },
        {
          placeholderResult: { documentId: 'doc-2', documentName: 'b.txt' },
          metadata: {
            file: {} as any,
            filePath: '/b.txt',
            fileName: 'b.txt',
            extension: '.txt',
            correctMimeType: 'text/plain',
            key: 'k-2',
            webUrl: '/record/k-2',
            validLastModified: Date.now(),
            size: 50,
          },
        },
      ]
      expect(results).to.have.length(2)
      expect(results[0]!.placeholderResult.documentName).to.equal('a.pdf')
      expect(results[1]!.placeholderResult.documentName).to.equal('b.txt')
    })
  })

  // =========================================================================
  // uploadFileToSignedUrl
  // =========================================================================
  describe('uploadFileToSignedUrl', () => {
    const nock = require('nock')

    afterEach(() => {
      nock.cleanAll()
      sinon.restore()
    })

    it('should resolve on successful upload (status 200)', async () => {
      const { uploadFileToSignedUrl } = require('../../../../src/modules/knowledge_base/utils/utils')
      nock('https://storage.example.com')
        .put('/upload')
        .query({ sig: 'abc' })
        .reply(200)

      await uploadFileToSignedUrl(
        Buffer.from('test content'),
        'application/pdf',
        'https://storage.example.com/upload?sig=abc',
        'doc-1',
      )
    })

    it('should send the blob type and content type to an Azure SAS URL', async () => {
      const { uploadFileToSignedUrl } = require('../../../../src/modules/knowledge_base/utils/utils')
      const scope = nock('https://acct.blob.core.windows.net', {
        reqheaders: { 'x-ms-blob-type': 'BlockBlob', 'content-type': 'application/pdf' },
      })
        .put('/c/doc.pdf')
        .query(true)
        .reply(201)

      await uploadFileToSignedUrl(
        Buffer.from('test'),
        'application/pdf',
        'https://acct.blob.core.windows.net/c/doc.pdf?sv=2024-01-01&sig=x',
        'doc-az',
        'doc.pdf',
      )
      expect(scope.isDone()).to.equal(true)
    })

    it('should not send Azure or content-type headers to an S3 presigned URL', async () => {
      const { uploadFileToSignedUrl } = require('../../../../src/modules/knowledge_base/utils/utils')
      const scope = nock('https://bucket.s3.amazonaws.com', {
        badheaders: ['x-ms-blob-type', 'content-type'],
      })
        .put('/doc.pdf')
        .query(true)
        .reply(200)

      await uploadFileToSignedUrl(
        Buffer.from('test'),
        'application/pdf',
        'https://bucket.s3.amazonaws.com/doc.pdf?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Signature=x',
        'doc-s3',
        'doc.pdf',
      )
      expect(scope.isDone()).to.equal(true)
    })

    it('should resolve on successful upload (status 201)', async () => {
      const { uploadFileToSignedUrl } = require('../../../../src/modules/knowledge_base/utils/utils')
      nock('https://storage.example.com')
        .put('/upload')
        .reply(201)

      await uploadFileToSignedUrl(
        Buffer.from('test'),
        'text/plain',
        'https://storage.example.com/upload',
        'doc-2',
      )
    })

    it('should throw on unexpected status code', async () => {
      const { uploadFileToSignedUrl } = require('../../../../src/modules/knowledge_base/utils/utils')
      nock('https://storage.example.com')
        .put('/upload')
        .reply(403, 'Forbidden')

      try {
        await uploadFileToSignedUrl(
          Buffer.from('test'),
          'text/plain',
          'https://storage.example.com/upload',
          'doc-3',
        )
        expect.fail('Should have thrown')
      } catch (error: any) {
        expect(error.message).to.equal('Upload to the signed URL was refused')
        expect(error.cause).to.deep.equal({ status: 403 })
      }
    })

    it('should handle different content types', async () => {
      const { uploadFileToSignedUrl } = require('../../../../src/modules/knowledge_base/utils/utils')
      nock('https://storage.example.com')
        .put('/upload-img')
        .reply(200)

      await uploadFileToSignedUrl(
        Buffer.from('image data'),
        'image/png',
        'https://storage.example.com/upload-img',
        'doc-5',
      )
    })
  })

  // =========================================================================
  // processUploadsInBackground
  // =========================================================================
  describe('processUploadsInBackground', () => {
    const makePlaceholder = (over: any = {}): PlaceholderResultWithMetadata => ({
      placeholderResult: {
        documentId: over.documentId || `doc-${over.key || 'key-1'}`,
        documentName: over.documentName || 'test.pdf',
        upload: over.upload,
      },
      metadata: {
        file: {} as any,
        filePath: over.filePath || '/uploads/test.pdf',
        fileName: over.fileName || 'test.pdf',
        extension: '.pdf',
        correctMimeType: 'application/pdf',
        key: over.key || 'key-1',
        webUrl: '/record/key-1',
        validLastModified: Date.now(),
        size: 100,
      },
    })

    const PY = 'http://python:8088/api/v1/kb/kb-1/upload'
    const failed = (publish: sinon.SinonStub) =>
      publish.getCalls().filter((c) => c.args[0] === 'file:failed').map((c) => c.args[1])
    const succeeded = (publish: sinon.SinonStub) =>
      publish.getCalls().filter((c) => c.args[0] === 'file:succeeded').map((c) => c.args[1])

    it('streams file:succeeded for direct uploads (no upload starter) and returns counts', async () => {
      const { processUploadsInBackground } = require('../../../../src/modules/knowledge_base/utils/utils')
      const { ConnectorServiceCommand } = require('../../../../src/libs/commands/connector_service/connector.service.command')
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({ statusCode: 200, data: { success: true } })
      const { Logger } = require('../../../../src/libs/services/logger.service')
      const loggerInstance = Logger.getInstance({ service: 'test' })
      const publish = sinon.stub()

      const counts = await processUploadsInBackground(
        [makePlaceholder()], 'org-1', 'kb-1', Date.now(), PY, { authorization: 'Bearer token' }, loggerInstance, publish, TEST_GRANT_SCOPE,
      )

      expect(ConnectorServiceCommand.prototype.execute.calledOnce).to.be.true
      expect(succeeded(publish)).to.have.length(1)
      expect(counts).to.deep.equal({ succeeded: 1, failed: 0 })
    })

    it('handles upload promise failures gracefully (no throw)', async () => {
      const { processUploadsInBackground } = require('../../../../src/modules/knowledge_base/utils/utils')
      const { ConnectorServiceCommand } = require('../../../../src/libs/commands/connector_service/connector.service.command')
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({ statusCode: 200, data: { success: true } })
      const { Logger } = require('../../../../src/libs/services/logger.service')
      const loggerInstance = Logger.getInstance({ service: 'test' })
      const publish = sinon.stub()

      const counts = await processUploadsInBackground(
        [
          makePlaceholder({ key: 'key-fail', filePath: '/uploads/fail.pdf', upload: () => Promise.reject(new Error('Upload timeout')) }),
          makePlaceholder({ key: 'key-ok', filePath: '/uploads/ok.pdf' }),
        ],
        'org-1', 'kb-1', Date.now(), PY, { authorization: 'Bearer token' }, loggerInstance, publish, TEST_GRANT_SCOPE,
      )

      expect(failed(publish).some((e: any) => e.stage === 'upload')).to.be.true
      expect(counts.succeeded).to.equal(1)
      expect(counts.failed).to.equal(1)
    })

    it('streams a file:failed (stage upload) when all uploads fail', async () => {
      const { processUploadsInBackground } = require('../../../../src/modules/knowledge_base/utils/utils')
      const { Logger } = require('../../../../src/libs/services/logger.service')
      const loggerInstance = Logger.getInstance({ service: 'test' })
      const publish = sinon.stub()

      const counts = await processUploadsInBackground(
        [makePlaceholder({ filePath: '/uploads/fail.pdf', upload: () => Promise.reject(new Error('Upload failed')) })],
        'org-1', 'kb-1', Date.now(), PY, { authorization: 'Bearer token' }, loggerInstance, publish, TEST_GRANT_SCOPE,
      )

      expect(failed(publish)).to.have.length(1)
      expect(failed(publish)[0].stage).to.equal('upload')
      expect(counts).to.deep.equal({ succeeded: 0, failed: 1 })
    })

    it('handles empty placeholder results', async () => {
      const { processUploadsInBackground } = require('../../../../src/modules/knowledge_base/utils/utils')
      const { Logger } = require('../../../../src/libs/services/logger.service')
      const loggerInstance = Logger.getInstance({ service: 'test' })
      const publish = sinon.stub()

      const counts = await processUploadsInBackground(
        [], 'org-1', 'kb-1', Date.now(), PY, { authorization: 'Bearer token' }, loggerInstance, publish, TEST_GRANT_SCOPE,
      )

      expect(counts).to.deep.equal({ succeeded: 0, failed: 0 })
      expect(publish.called).to.be.false
    })

    it('streams file:failed (stage index) on a Python API non-200', async () => {
      const { processUploadsInBackground } = require('../../../../src/modules/knowledge_base/utils/utils')
      const { ConnectorServiceCommand } = require('../../../../src/libs/commands/connector_service/connector.service.command')
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({ statusCode: 500, msg: 'Internal server error' })
      const { Logger } = require('../../../../src/libs/services/logger.service')
      const loggerInstance = Logger.getInstance({ service: 'test' })
      const publish = sinon.stub()

      const counts = await processUploadsInBackground(
        [makePlaceholder()], 'org-1', 'kb-1', Date.now(), PY, { authorization: 'Bearer token' }, loggerInstance, publish, TEST_GRANT_SCOPE,
      )

      expect(failed(publish)).to.have.length(1)
      expect(failed(publish)[0].stage).to.equal('index')
      expect(counts).to.deep.equal({ succeeded: 0, failed: 1, failure: { status: 500, error_class: 'upstream_5xx' } })
    })

    it('streams file:succeeded on success', async () => {
      const { processUploadsInBackground } = require('../../../../src/modules/knowledge_base/utils/utils')
      const { ConnectorServiceCommand } = require('../../../../src/libs/commands/connector_service/connector.service.command')
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({ statusCode: 200, data: { success: true } })
      const { Logger } = require('../../../../src/libs/services/logger.service')
      const loggerInstance = Logger.getInstance({ service: 'test' })
      const publish = sinon.stub()

      const counts = await processUploadsInBackground(
        [makePlaceholder()], 'org-1', 'kb-1', Date.now(), PY, { authorization: 'Bearer token' }, loggerInstance, publish, TEST_GRANT_SCOPE,
      )

      expect(failed(publish)).to.have.length(0)
      expect(succeeded(publish)).to.have.length(1)
      expect(counts).to.deep.equal({ succeeded: 1, failed: 0 })
    })
  })
})

describe('Knowledge Base Utils - coverage', () => {
  afterEach(() => {
    sinon.restore()
  })

  describe('UPLOAD_STORAGE_CONCURRENCY constant', () => {
    it('should be a positive integer', () => {
      expect(UPLOAD_STORAGE_CONCURRENCY).to.be.a('number')
      expect(UPLOAD_STORAGE_CONCURRENCY).to.be.greaterThan(0)
      expect(Number.isInteger(UPLOAD_STORAGE_CONCURRENCY)).to.be.true
    })
  })

  describe('uploadFileToSignedUrl', () => {
    let originalFetch: typeof globalThis.fetch

    beforeEach(() => {
      originalFetch = globalThis.fetch
    })

    afterEach(() => {
      globalThis.fetch = originalFetch
    })

    it('should resolve on a successful upload (2xx response)', async () => {
      globalThis.fetch = sinon.stub().resolves({
        ok: true,
        status: 200,
      } as any)

      await uploadFileToSignedUrl(
        Buffer.from('test'),
        'application/pdf',
        'https://storage.example.com/upload',
        'doc-1',
      )

      expect((globalThis.fetch as sinon.SinonStub).calledOnce).to.be.true
      const [url, opts] = (globalThis.fetch as sinon.SinonStub).firstCall.args
      expect(url).to.equal('https://storage.example.com/upload')
      expect(opts.method).to.equal('PUT')
    })

    it('should throw when the storage server returns a non-ok status', async () => {
      globalThis.fetch = sinon.stub().resolves({
        ok: false,
        status: 403,
        headers: new Headers(),
        text: sinon.stub().resolves('Forbidden'),
        body: { cancel: sinon.stub().resolves() },
      } as any)

      let err: Error | undefined
      try {
        await uploadFileToSignedUrl(
          Buffer.from('test'),
          'application/pdf',
          'https://storage.example.com/upload',
          'doc-1',
        )
      } catch (e) {
        err = e as Error
      }
      expect(err).to.be.instanceOf(Error)
      expect((err as { cause?: unknown })?.cause).to.deep.equal({ status: 403 })
    })

    it('should throw when fetch itself rejects (network error)', async () => {
      globalThis.fetch = sinon.stub().rejects(new Error('ECONNREFUSED'))

      let err: Error | undefined
      try {
        await uploadFileToSignedUrl(
          Buffer.from('test'),
          'application/pdf',
          'https://storage.example.com/upload',
          'doc-1',
        )
      } catch (e) {
        err = e as Error
      }
      expect(err).to.be.instanceOf(Error)
      expect(err?.message).to.equal('ECONNREFUSED')
    })
  })

  describe('processUploadsInBackground', () => {
    let mockLogger: any
    let publish: sinon.SinonStub

    const failedEvents = () =>
      publish.getCalls().filter((c) => c.args[0] === 'file:failed').map((c) => c.args[1])
    const successEvents = () =>
      publish.getCalls().filter((c) => c.args[0] === 'file:succeeded').map((c) => c.args[1])

    function createPlaceholderResult(options: {
      upload?: () => Promise<void>
      documentId?: string
      documentName?: string
      fileName?: string
      key?: string
      filePath?: string
    } = {}): PlaceholderResultWithMetadata {
      return {
        placeholderResult: {
          documentId: options.documentId || `doc-${options.key || 'key-1'}`,
          documentName: options.documentName || 'test.pdf',
          upload: options.upload,
        },
        metadata: {
          file: { buffer: Buffer.from('test'), mimetype: 'application/pdf', originalname: 'test.pdf', size: 4 } as any,
          filePath: options.filePath || '/path/to/test.pdf',
          fileName: options.fileName || 'test.pdf',
          extension: '.pdf',
          correctMimeType: 'application/pdf',
          key: options.key || 'key-1',
          webUrl: 'http://example.com/test.pdf',
          validLastModified: Date.now(),
          size: 4,
        },
      }
    }

    const PY_URL = 'http://python/api/v1/kb/kb1/upload'

    beforeEach(() => {
      mockLogger = {
        info: sinon.stub(),
        debug: sinon.stub(),
        warn: sinon.stub(),
        error: sinon.stub(),
      }
      publish = sinon.stub()
    })

    it('streams a file:failed (stage upload) for each storage-upload failure and returns counts', async () => {
      const results = [
        createPlaceholderResult({
          upload: () => Promise.reject(new Error('Upload failed')),
          key: 'failed-key',
        }),
      ]

      const counts = await processUploadsInBackground(
        results,
        'org-1', 'kb-1', Date.now(),
        PY_URL,
        { Authorization: 'Bearer test' },
        mockLogger,
        publish, TEST_GRANT_SCOPE,
      )

      const fe = failedEvents()
      expect(fe).to.have.length(1)
      expect(fe[0].stage).to.equal('upload')
      expect(counts).to.deep.equal({ succeeded: 0, failed: 1 })
    })

    it('returns failed counts and no indexing failure, and writes no line above DEBUG, when zero uploads succeed', async () => {
      const results = [
        createPlaceholderResult({ upload: () => Promise.reject(new Error('fail')) }),
      ]

      const counts = await processUploadsInBackground(
        results,
        'org-1', 'kb-1', Date.now(),
        PY_URL,
        {},
        mockLogger,
        publish, TEST_GRANT_SCOPE,
      )

      // The caller writes the batch line, from the same totals as its `done` summary.
      expect(mockLogger.info.called).to.be.false
      expect(mockLogger.warn.called).to.be.false
      expect(mockLogger.error.called).to.be.false
      expect(counts).to.deep.equal({ succeeded: 0, failed: 1 })
    })

    describe('with the indexing service mocked', () => {
      it('streams file:succeeded for each indexed file on a clean 200', async () => {
        sinon
          .stub(ConnectorServiceCommand.prototype, 'execute')
          .resolves({ statusCode: 200, data: {} } as any)

        const results = [
          createPlaceholderResult({ upload: () => Promise.resolve(), key: 'ok-1' }),
        ]

        const counts = await processUploadsInBackground(
          results,
          'org-1', 'kb-1', Date.now(),
          PY_URL,
          {},
          mockLogger,
          publish, TEST_GRANT_SCOPE,
        )

        expect(failedEvents()).to.have.length(0)
        expect(successEvents()).to.have.length(1)
        expect(successEvents()[0].filePath).to.equal('/path/to/test.pdf')
        expect(counts).to.deep.equal({ succeeded: 1, failed: 0 })
      })

      it('streams file:failed (stage index) for python-reported failedFiles', async () => {
        sinon
          .stub(ConnectorServiceCommand.prototype, 'execute')
          .resolves({ statusCode: 200, data: { failedFiles: ['/path/to/test.pdf'] } } as any)

        const results = [
          createPlaceholderResult({ upload: () => Promise.resolve(), key: 'ok-1' }),
        ]

        const counts = await processUploadsInBackground(
          results,
          'org-1', 'kb-1', Date.now(),
          PY_URL,
          {},
          mockLogger,
          publish, TEST_GRANT_SCOPE,
        )

        expect(failedEvents()).to.have.length(1)
        expect(failedEvents()[0].stage).to.equal('index')
        expect(counts).to.deep.equal({ succeeded: 0, failed: 1 })
      })

      it('marks all uploaded files failed (stage index) on a non-200', async () => {
        sinon
          .stub(ConnectorServiceCommand.prototype, 'execute')
          .resolves({ statusCode: 500, msg: 'boom' } as any)

        const results = [
          createPlaceholderResult({ upload: () => Promise.resolve(), key: 'ok-1' }),
        ]

        const counts = await processUploadsInBackground(
          results,
          'org-1', 'kb-1', Date.now(),
          PY_URL,
          {},
          mockLogger,
          publish, TEST_GRANT_SCOPE,
        )

        expect(failedEvents()).to.have.length(1)
        expect(failedEvents()[0].stage).to.equal('index')
        expect(counts).to.deep.equal({ succeeded: 0, failed: 1, failure: { status: 500, error_class: 'upstream_5xx' } })
      })

      it('returns failed counts even when the indexing call throws', async () => {
        sinon
          .stub(ConnectorServiceCommand.prototype, 'execute')
          .rejects(new Error('network down'))

        const results = [
          createPlaceholderResult({ upload: () => Promise.resolve(), key: 'ok-1' }),
        ]

        const counts = await processUploadsInBackground(
          results,
          'org-1', 'kb-1', Date.now(),
          PY_URL,
          {},
          mockLogger,
          publish, TEST_GRANT_SCOPE,
        )

        expect(counts.failed).to.be.greaterThan(0)
        // Returned for the caller's batch line, not logged here.
        expect(counts.failure).to.include({ error_class: 'internal' })
        expect((counts.failure?.error as Error).message).to.equal('network down')
        expect(mockLogger.error.called).to.be.false
      })

      it('handles a mix of upload-failed, indexed, and python-failed files', async () => {
        sinon
          .stub(ConnectorServiceCommand.prototype, 'execute')
          .resolves({ statusCode: 200, data: { failedFiles: ['/path/py-failed.pdf'] } } as any)

        const results = [
          createPlaceholderResult({ upload: () => Promise.resolve(), key: 'ok-1', filePath: '/path/ok.pdf' }),
          createPlaceholderResult({ upload: () => Promise.reject(new Error('fail')), key: 'fail-1', filePath: '/path/upload-failed.pdf' }),
          createPlaceholderResult({ key: 'direct-1', filePath: '/path/py-failed.pdf' }), // direct upload, python fails it
        ]

        const counts = await processUploadsInBackground(
          results,
          'org-1', 'kb-1', Date.now(),
          PY_URL,
          {},
          mockLogger,
          publish, TEST_GRANT_SCOPE,
        )

        const stages = failedEvents().map((e: any) => e.stage)
        expect(stages).to.include('upload')
        expect(stages).to.include('index')
        expect(successEvents()).to.have.length(1) // ok-1
        expect(counts).to.deep.equal({ succeeded: 1, failed: 2 })
      })

      // Regression: the indexing service may return a 200 that still reports
      // files it SKIPPED because a record with that name already exists in the
      // target location. These must surface as file:failed with a stable
      // DUPLICATE_NAME reason (not silently counted as succeeded).
      it('streams file:failed with reason DUPLICATE_NAME for python-reported skippedFiles', async () => {
        sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
          statusCode: 200,
          data: {
            skippedFiles: [
              { filePath: '/path/dup.pdf', name: 'dup.pdf', reason: 'DUPLICATE_NAME' },
            ],
          },
        } as any)

        const results = [
          createPlaceholderResult({ upload: () => Promise.resolve(), key: 'dup-1', filePath: '/path/dup.pdf' }),
        ]

        const counts = await processUploadsInBackground(
          results,
          'org-1', 'kb-1', Date.now(),
          PY_URL,
          {},
          mockLogger,
          publish, TEST_GRANT_SCOPE,
        )

        const fe = failedEvents()
        expect(fe).to.have.length(1)
        expect(fe[0].stage).to.equal('index')
        expect(fe[0].reason).to.equal('DUPLICATE_NAME')
        expect(successEvents()).to.have.length(0)
        expect(counts).to.deep.equal({ succeeded: 0, failed: 1 })
      })

      it('handles skippedFiles and failedFiles nested under data wrapper', async () => {
        sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
          statusCode: 200,
          data: {
            data: {
              failedFiles: ['/path/py-failed.pdf'],
              skippedFiles: [
                { filePath: '/path/dup.pdf', name: 'dup.pdf', reason: 'DUPLICATE_NAME' },
              ],
            },
          },
        } as any)

        const results = [
          createPlaceholderResult({ upload: () => Promise.resolve(), key: 'ok-1', filePath: '/path/ok.pdf' }),
          createPlaceholderResult({ upload: () => Promise.resolve(), key: 'pyfail-1', filePath: '/path/py-failed.pdf' }),
          createPlaceholderResult({ upload: () => Promise.resolve(), key: 'dup-1', filePath: '/path/dup.pdf' }),
        ]

        const counts = await processUploadsInBackground(
          results,
          'org-1', 'kb-1', Date.now(),
          PY_URL,
          {},
          mockLogger,
          publish, TEST_GRANT_SCOPE,
        )

        expect(successEvents()).to.have.length(1)
        expect(successEvents()[0].filePath).to.equal('/path/ok.pdf')
        expect(counts).to.deep.equal({ succeeded: 1, failed: 2 })
      })

      it('includes file extension in succeeded and failed events', async () => {
        sinon
          .stub(ConnectorServiceCommand.prototype, 'execute')
          .resolves({ statusCode: 200, data: {} } as any)

        const results = [
          createPlaceholderResult({
            upload: () => Promise.resolve(),
            key: 'ok-1',
            filePath: '/docs/report.pdf',
            fileName: 'report.pdf',
          }),
        ]

        const counts = await processUploadsInBackground(
          results,
          'org-1', 'kb-1', Date.now(),
          PY_URL,
          {},
          mockLogger,
          publish, TEST_GRANT_SCOPE,
        )

        const se = successEvents()
        expect(se).to.have.length(1)
        expect(se[0].extension).to.equal('pdf')
        expect(counts.succeeded).to.equal(1)
      })

      it('derives extension from documentName when filePath has no extension', async () => {
        sinon
          .stub(ConnectorServiceCommand.prototype, 'execute')
          .resolves({ statusCode: 200, data: {} } as any)

        const results = [
          createPlaceholderResult({
            upload: () => Promise.resolve(),
            key: 'ok-1',
            filePath: '/docs/noext',
            documentName: 'report.docx',
          }),
        ]

        const counts = await processUploadsInBackground(
          results,
          'org-1', 'kb-1', Date.now(),
          PY_URL,
          {},
          mockLogger,
          publish, TEST_GRANT_SCOPE,
        )

        const se = successEvents()
        expect(se).to.have.length(1)
        expect(se[0].extension).to.equal('docx')
        expect(counts.succeeded).to.equal(1)
      })

      it('includes extension in file:failed events for upload failures', async () => {
        const results = [
          createPlaceholderResult({
            upload: () => Promise.reject(new Error('Upload failed')),
            key: 'fail-1',
            filePath: '/docs/bad.xlsx',
            fileName: 'bad.xlsx',
          }),
        ]

        const counts = await processUploadsInBackground(
          results,
          'org-1', 'kb-1', Date.now(),
          PY_URL,
          {},
          mockLogger,
          publish, TEST_GRANT_SCOPE,
        )

        const fe = failedEvents()
        expect(fe).to.have.length(1)
        expect(fe[0].extension).to.equal('xlsx')
        expect(counts.failed).to.equal(1)
      })

      it('handles files with no upload function (direct upload path)', async () => {
        sinon
          .stub(ConnectorServiceCommand.prototype, 'execute')
          .resolves({ statusCode: 200, data: {} } as any)

        const results = [
          createPlaceholderResult({ key: 'direct-1', filePath: '/path/direct.pdf' }),
        ]

        const counts = await processUploadsInBackground(
          results,
          'org-1', 'kb-1', Date.now(),
          PY_URL,
          {},
          mockLogger,
          publish, TEST_GRANT_SCOPE,
        )

        expect(successEvents()).to.have.length(1)
        expect(counts).to.deep.equal({ succeeded: 1, failed: 0 })
      })

      it('handles empty placeholderResults array', async () => {
        const counts = await processUploadsInBackground(
          [],
          'org-1', 'kb-1', Date.now(),
          PY_URL,
          {},
          mockLogger,
          publish, TEST_GRANT_SCOPE,
        )

        expect(counts).to.deep.equal({ succeeded: 0, failed: 0 })
      })

      it('separates succeeded, python-failed, and skipped(duplicate) files in one batch', async () => {
        sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
          statusCode: 200,
          data: {
            failedFiles: ['/path/py-failed.pdf'],
            skippedFiles: [
              { filePath: '/path/dup.pdf', name: 'dup.pdf', reason: 'DUPLICATE_NAME' },
            ],
          },
        } as any)

        const results = [
          createPlaceholderResult({ upload: () => Promise.resolve(), key: 'ok-1', filePath: '/path/ok.pdf' }),
          createPlaceholderResult({ upload: () => Promise.resolve(), key: 'pyfail-1', filePath: '/path/py-failed.pdf' }),
          createPlaceholderResult({ upload: () => Promise.resolve(), key: 'dup-1', filePath: '/path/dup.pdf' }),
        ]

        const counts = await processUploadsInBackground(
          results,
          'org-1', 'kb-1', Date.now(),
          PY_URL,
          {},
          mockLogger,
          publish, TEST_GRANT_SCOPE,
        )

        const reasons = failedEvents().map((e: any) => e.reason)
        expect(reasons).to.include('DUPLICATE_NAME')
        expect(successEvents()).to.have.length(1)
        expect(successEvents()[0].filePath).to.equal('/path/ok.pdf')
        expect(counts).to.deep.equal({ succeeded: 1, failed: 2 })
      })
    })
  })
})

describe('uploadErrorMessage', () => {
  const withBody = (data: unknown, message = 'Request failed') => Object.assign(new Error(message), { response: { data } })

  it("takes the server's error.message, then its message, then the error's own", () => {
    expect(uploadErrorMessage(withBody({ error: { message: 'Quota exceeded' }, message: 'other' }), 'fallback')).to.equal('Quota exceeded')
    expect(uploadErrorMessage(withBody({ message: 'File too large' }), 'fallback')).to.equal('File too large')
    expect(uploadErrorMessage(withBody({}), 'fallback')).to.equal('Request failed')
    expect(uploadErrorMessage(new Error('Storage full'), 'fallback')).to.equal('Storage full')
  })

  it('passes on only a non-empty string: never an object, a page or a stack', () => {
    expect(uploadErrorMessage(withBody({ error: { message: { stack: 'at x' } } }, ''), 'fallback')).to.equal('fallback')
    expect(uploadErrorMessage(withBody('<html>proxy</html>', ''), 'fallback')).to.equal('fallback')
    expect(uploadErrorMessage(withBody({ message: '   ' }), 'fallback')).to.equal('Request failed')
    expect(uploadErrorMessage('a string thrown', 'fallback')).to.equal('fallback')
    expect(uploadErrorMessage(undefined, 'fallback')).to.equal('fallback')
    const stacked = uploadErrorMessage(withBody({ message: 'line one\n    at internal (/srv/app.js:1:1)' }), 'fallback')
    expect(stacked).to.equal('line one at internal (/srv/app.js:1:1)')
    expect(stacked).to.not.include('\n')
  })

  it('caps a long message', () => {
    const long = uploadErrorMessage(withBody({ message: 'x'.repeat(1000) }), 'fallback')
    expect(long).to.have.lengthOf(300)
    expect(long.endsWith('…')).to.equal(true)
  })
})
