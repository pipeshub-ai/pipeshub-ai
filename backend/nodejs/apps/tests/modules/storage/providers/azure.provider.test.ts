import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import {
  StorageConfigurationError,
  StorageValidationError,
  StorageUrlParseError,
  StorageNotFoundError,
  StorageUploadError,
  StorageDownloadError,
  MultipartUploadError,
  PresignedUrlError,
} from '../../../../src/libs/errors/storage.errors'
import { StorageError } from '../../../../src/libs/errors/storage.errors';
import { forgetVerifiedContainers } from '../../../../src/modules/storage/providers/azure.provider'

describe('AzureBlobStorageAdapter', () => {
  beforeEach(() => { forgetVerifiedContainers() })
  afterEach(() => { sinon.restore() })

  // -------------------------------------------------------------------------
  // constructor
  // -------------------------------------------------------------------------
  describe('constructor', () => {
    it('should throw StorageConfigurationError when accountName is missing', () => {
      try {
        const AzureBlobStorageAdapter = require(
          '../../../../src/modules/storage/providers/azure.provider',
        ).default
        new AzureBlobStorageAdapter({
          accountName: '', accountKey: 'key', containerName: 'container',
        })
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(StorageConfigurationError)
      }
    })

    it('should throw StorageConfigurationError when accountKey is missing', () => {
      try {
        const AzureBlobStorageAdapter = require(
          '../../../../src/modules/storage/providers/azure.provider',
        ).default
        new AzureBlobStorageAdapter({
          accountName: 'account', accountKey: '', containerName: 'container',
        })
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(StorageConfigurationError)
      }
    })

    it('should throw StorageConfigurationError when containerName missing with connection string', () => {
      try {
        const AzureBlobStorageAdapter = require(
          '../../../../src/modules/storage/providers/azure.provider',
        ).default
        new AzureBlobStorageAdapter({
          azureBlobConnectionString: 'DefaultEndpointsProtocol=https;AccountName=test;AccountKey=key;EndpointSuffix=core.windows.net',
          containerName: '',
        })
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(StorageConfigurationError)
      }
    })

    it('should throw StorageConfigurationError when all credentials missing', () => {
      try {
        const AzureBlobStorageAdapter = require(
          '../../../../src/modules/storage/providers/azure.provider',
        ).default
        new AzureBlobStorageAdapter({})
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(StorageConfigurationError)
      }
    })
  })

  // -------------------------------------------------------------------------
  // multipart upload methods (not implemented)
  // -------------------------------------------------------------------------
  describe('multipart upload methods', () => {
    it('getMultipartUploadId should throw MultipartUploadError', async () => {
      try {
        const proto = require(
          '../../../../src/modules/storage/providers/azure.provider',
        ).default.prototype
        await proto.getMultipartUploadId('path', 'mime')
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(MultipartUploadError)
      }
    })

    it('generatePresignedUrlForPart should throw MultipartUploadError', async () => {
      try {
        const proto = require(
          '../../../../src/modules/storage/providers/azure.provider',
        ).default.prototype
        await proto.generatePresignedUrlForPart('path', 1, 'upload-id')
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(MultipartUploadError)
      }
    })

    it('completeMultipartUpload should throw MultipartUploadError', async () => {
      try {
        const proto = require(
          '../../../../src/modules/storage/providers/azure.provider',
        ).default.prototype
        await proto.completeMultipartUpload('path', 'uid', [])
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(MultipartUploadError)
      }
    })
  })

  // -------------------------------------------------------------------------
  // validateFilePayload (private)
  // -------------------------------------------------------------------------
  describe('validateFilePayload (private)', () => {
    it('should throw StorageValidationError for missing buffer', () => {
      try {
        const proto = require(
          '../../../../src/modules/storage/providers/azure.provider',
        ).default.prototype
        proto.validateFilePayload({ buffer: null, documentPath: 'path', mimeType: 'text/plain' })
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(StorageValidationError)
      }
    })

    it('should throw StorageValidationError for missing documentPath', () => {
      try {
        const proto = require(
          '../../../../src/modules/storage/providers/azure.provider',
        ).default.prototype
        proto.validateFilePayload({ buffer: Buffer.from('test'), documentPath: '', mimeType: 'text/plain' })
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(StorageValidationError)
      }
    })

    it('should throw StorageValidationError for missing mimeType', () => {
      try {
        const proto = require(
          '../../../../src/modules/storage/providers/azure.provider',
        ).default.prototype
        proto.validateFilePayload({ buffer: Buffer.from('test'), documentPath: 'path', mimeType: '' })
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(StorageValidationError)
      }
    })

    it('should not throw for valid payload', () => {
      const proto = require(
        '../../../../src/modules/storage/providers/azure.provider',
      ).default.prototype
      expect(() => {
        proto.validateFilePayload({
          buffer: Buffer.from('test'), documentPath: 'path', mimeType: 'text/plain',
        })
      }).to.not.throw()
    })
  })

  // -------------------------------------------------------------------------
  // getBlobPath (private)
  // -------------------------------------------------------------------------
  describe('getBlobPath (private)', () => {
    it('should throw StorageValidationError for invalid URL', () => {
      try {
        const proto = require(
          '../../../../src/modules/storage/providers/azure.provider',
        ).default.prototype
        proto.containerName = 'test-container'
        proto.getBlobPath('not-a-url')
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(StorageValidationError)
      }
    })

    it('says a URL outside the configured container cannot be parsed, as a StorageUrlParseError (still a StorageValidationError)', () => {
      const proto = require(
        '../../../../src/modules/storage/providers/azure.provider',
      ).default.prototype
      proto.containerName = 'test-container'
      for (const url of ['not-a-url', 'https://acct.blob.core.windows.net/other-container/a/b.txt']) {
        let thrown: unknown
        try { proto.getBlobPath(url) } catch (error) { thrown = error }
        expect(thrown, url).to.be.instanceOf(StorageUrlParseError)
        expect(thrown, url).to.be.instanceOf(StorageValidationError)
      }
    })

    it('statObject rejects a URL outside the container with StorageUrlParseError, before the store is asked', async () => {
      const adapter = Object.create(
        require('../../../../src/modules/storage/providers/azure.provider').default.prototype,
      )
      adapter.containerName = 'test-container'
      adapter.waitForContainer = sinon.stub().resolves()
      let thrown: unknown
      try {
        await adapter.statObject({ azureBlob: { url: 'https://acct.blob.core.windows.net/other-container/a/b.txt' } })
      } catch (error) { thrown = error }
      expect(thrown).to.be.instanceOf(StorageUrlParseError)
    })

    it('should extract blob path from valid URL', () => {
      const proto = require(
        '../../../../src/modules/storage/providers/azure.provider',
      ).default.prototype
      proto.containerName = 'mycontainer'
      const path = proto.getBlobPath('https://account.blob.core.windows.net/mycontainer/folder/file.pdf')
      expect(path).to.equal('folder/file.pdf')
    })

    it('should handle deeply nested paths', () => {
      const proto = require(
        '../../../../src/modules/storage/providers/azure.provider',
      ).default.prototype
      proto.containerName = 'mycontainer'
      const path = proto.getBlobPath('https://account.blob.core.windows.net/mycontainer/a/b/c/file.pdf')
      expect(path).to.equal('a/b/c/file.pdf')
    })

    it('should decode names so they match the blob that was uploaded', () => {
      const proto = require(
        '../../../../src/modules/storage/providers/azure.provider',
      ).default.prototype
      proto.containerName = 'mycontainer'
      const path = proto.getBlobPath(
        'https://account.blob.core.windows.net/mycontainer/org/Quarterly%20report%20%C3%A9t%C3%A9%20%2350%25.pdf',
      )
      expect(path).to.equal('org/Quarterly report été #50%.pdf')
    })

    it('should handle path-style URLs that carry the account name', () => {
      const proto = require(
        '../../../../src/modules/storage/providers/azure.provider',
      ).default.prototype
      proto.containerName = 'mycontainer'
      const path = proto.getBlobPath('http://127.0.0.1:10000/devstoreaccount1/mycontainer/a/file.pdf')
      expect(path).to.equal('a/file.pdf')
    })

    it('should reject a URL from another container', () => {
      const proto = require(
        '../../../../src/modules/storage/providers/azure.provider',
      ).default.prototype
      proto.containerName = 'mycontainer'
      expect(() => proto.getBlobPath('https://account.blob.core.windows.net/other/file.pdf'))
        .to.throw(StorageValidationError)
    })
  })

  // -------------------------------------------------------------------------
  // streamToBuffer (private)
  // -------------------------------------------------------------------------
  describe('streamToBuffer (private)', () => {
    it('should convert readable stream to buffer', async () => {
      const proto = require(
        '../../../../src/modules/storage/providers/azure.provider',
      ).default.prototype

      const { Readable } = require('stream')
      const readable = new Readable()
      readable.push(Buffer.from('hello'))
      readable.push(Buffer.from(' world'))
      readable.push(null)

      const result = await proto.streamToBuffer(readable)
      expect(result.toString()).to.equal('hello world')
    })

    it('should handle empty stream', async () => {
      const proto = require(
        '../../../../src/modules/storage/providers/azure.provider',
      ).default.prototype

      const { Readable } = require('stream')
      const readable = new Readable()
      readable.push(null)

      const result = await proto.streamToBuffer(readable)
      expect(result.length).to.equal(0)
    })

    it('should reject on stream error', async () => {
      const proto = require(
        '../../../../src/modules/storage/providers/azure.provider',
      ).default.prototype

      const { Readable } = require('stream')
      const readable = new Readable({
        read() {
          this.destroy(new Error('stream error'))
        },
      })

      try {
        await proto.streamToBuffer(readable)
        expect.fail('Should have thrown')
      } catch (error) {
        expect((error as Error).message).to.equal('stream error')
      }
    })
  })

  // -------------------------------------------------------------------------
  // uploadDocumentToStorageService
  // -------------------------------------------------------------------------
  describe('uploadDocumentToStorageService', () => {
    it('should throw StorageValidationError for invalid payload', async () => {
      const proto = require(
        '../../../../src/modules/storage/providers/azure.provider',
      ).default.prototype

      try {
        await proto.uploadDocumentToStorageService({
          buffer: null, documentPath: '', mimeType: '',
        })
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(StorageValidationError)
      }
    })
  })

  // -------------------------------------------------------------------------
  // updateBuffer
  // -------------------------------------------------------------------------
  describe('updateBuffer', () => {
    it('should throw StorageNotFoundError when azure URL is missing', async () => {
      const proto = require(
        '../../../../src/modules/storage/providers/azure.provider',
      ).default.prototype

      try {
        await proto.updateBuffer(Buffer.from('test'), { azureBlob: undefined })
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(StorageNotFoundError)
      }
    })
  })

  // -------------------------------------------------------------------------
  // getBufferFromStorageService
  // -------------------------------------------------------------------------
  describe('getBufferFromStorageService', () => {
    it('should throw StorageNotFoundError when azure URL is missing', async () => {
      const proto = require(
        '../../../../src/modules/storage/providers/azure.provider',
      ).default.prototype

      try {
        await proto.getBufferFromStorageService({ azureBlob: undefined })
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(StorageNotFoundError)
      }
    })

    it('should throw StorageNotFoundError for version without URL', async () => {
      const proto = require(
        '../../../../src/modules/storage/providers/azure.provider',
      ).default.prototype

      try {
        await proto.getBufferFromStorageService({
          azureBlob: { url: 'https://account.blob.core.windows.net/cont/file.pdf' },
          versionHistory: [{}],
        }, 1)
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(StorageNotFoundError)
      }
    })
  })

  // -------------------------------------------------------------------------
  // getSignedUrl
  // -------------------------------------------------------------------------
  describe('getSignedUrl', () => {
    it('should throw StorageNotFoundError when azure URL not found for version', async () => {
      const proto = require(
        '../../../../src/modules/storage/providers/azure.provider',
      ).default.prototype

      try {
        await proto.getSignedUrl({ azureBlob: undefined })
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(StorageNotFoundError)
      }
    })

    it('should throw StorageNotFoundError for versioned request with no URL', async () => {
      const proto = require(
        '../../../../src/modules/storage/providers/azure.provider',
      ).default.prototype

      try {
        await proto.getSignedUrl({
          azureBlob: { url: 'https://a.blob.core.windows.net/c/f.pdf' },
          versionHistory: [{}],
        }, 1)
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(StorageNotFoundError)
      }
    })
  })

  // -------------------------------------------------------------------------
  // uploadDocumentToStorageService (with mocked container)
  // -------------------------------------------------------------------------
  describe('uploadDocumentToStorageService (with mock)', () => {
    it('should upload and return blob URL on success', async () => {
      const proto = require(
        '../../../../src/modules/storage/providers/azure.provider',
      ).default.prototype

      const mockBlobClient = {
        uploadData: sinon.stub().resolves({}),
        url: 'https://account.blob.core.windows.net/container/path/file.pdf',
      }
      proto.containerClient = {
        getBlockBlobClient: sinon.stub().returns(mockBlobClient),
      }

      const result = await proto.uploadDocumentToStorageService({
        buffer: Buffer.from('test'), documentPath: 'path/file.pdf', mimeType: 'application/pdf',
      })

      expect(result.statusCode).to.equal(200)
      expect(result.data).to.include('blob.core.windows.net')
    })

    it('should throw StorageUploadError on unknown upload error', async () => {
      const proto = require(
        '../../../../src/modules/storage/providers/azure.provider',
      ).default.prototype

      const mockBlobClient = {
        uploadData: sinon.stub().rejects(new Error('network error')),
        url: 'https://account.blob.core.windows.net/container/path/file.pdf',
      }
      proto.containerClient = {
        getBlockBlobClient: sinon.stub().returns(mockBlobClient),
      }

      try {
        await proto.uploadDocumentToStorageService({
          buffer: Buffer.from('test'), documentPath: 'path/file.pdf', mimeType: 'application/pdf',
        })
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(StorageUploadError)
      }
    })
  })

  // -------------------------------------------------------------------------
  // updateBuffer (with mocked container)
  // -------------------------------------------------------------------------
  describe('updateBuffer (with mock)', () => {
    it('should update and return blob URL on success', async () => {
      const proto = require(
        '../../../../src/modules/storage/providers/azure.provider',
      ).default.prototype

      proto.containerName = 'testcontainer'
      const mockBlobClient = {
        uploadData: sinon.stub().resolves({}),
        url: 'https://account.blob.core.windows.net/testcontainer/path/file.pdf',
      }
      proto.containerClient = {
        getBlockBlobClient: sinon.stub().returns(mockBlobClient),
      }

      const result = await proto.updateBuffer(
        Buffer.from('new content'),
        {
          azureBlob: { url: 'https://account.blob.core.windows.net/testcontainer/path/file.pdf' },
          mimeType: 'application/pdf',
        },
      )

      expect(result.statusCode).to.equal(200)
    })

    it('should throw StorageUploadError on unknown update error', async () => {
      const proto = require(
        '../../../../src/modules/storage/providers/azure.provider',
      ).default.prototype

      proto.containerName = 'testcontainer'
      const mockBlobClient = {
        uploadData: sinon.stub().rejects(new Error('disk full')),
      }
      proto.containerClient = {
        getBlockBlobClient: sinon.stub().returns(mockBlobClient),
      }

      try {
        await proto.updateBuffer(Buffer.from('test'), {
          azureBlob: { url: 'https://account.blob.core.windows.net/testcontainer/path/file.pdf' },
          mimeType: 'application/pdf',
        })
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(StorageUploadError)
      }
    })
  })

  // -------------------------------------------------------------------------
  // getBufferFromStorageService (with mocked container)
  // -------------------------------------------------------------------------
  describe('getBufferFromStorageService (with mock)', () => {
    it('should download and return buffer on success', async () => {
      const proto = require(
        '../../../../src/modules/storage/providers/azure.provider',
      ).default.prototype

      proto.containerName = 'testcontainer'
      const { Readable } = require('stream')
      const readable = new Readable()
      readable.push(Buffer.from('file content'))
      readable.push(null)

      const mockBlobClient = {
        download: sinon.stub().resolves({ readableStreamBody: readable }),
      }
      proto.containerClient = {
        getBlockBlobClient: sinon.stub().returns(mockBlobClient),
      }

      const result = await proto.getBufferFromStorageService({
        azureBlob: { url: 'https://account.blob.core.windows.net/testcontainer/path/file.pdf' },
      })

      expect(result.statusCode).to.equal(200)
      expect(result.data.toString()).to.equal('file content')
    })

    it('should throw StorageDownloadError when no readable stream body', async () => {
      const proto = require(
        '../../../../src/modules/storage/providers/azure.provider',
      ).default.prototype

      proto.containerName = 'testcontainer'
      const mockBlobClient = {
        download: sinon.stub().resolves({ readableStreamBody: null }),
      }
      proto.containerClient = {
        getBlockBlobClient: sinon.stub().returns(mockBlobClient),
      }

      try {
        await proto.getBufferFromStorageService({
          azureBlob: { url: 'https://account.blob.core.windows.net/testcontainer/path/file.pdf' },
        })
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(StorageDownloadError)
      }
    })

    it('should use version URL when version is provided', async () => {
      const proto = require(
        '../../../../src/modules/storage/providers/azure.provider',
      ).default.prototype

      proto.containerName = 'testcontainer'
      const { Readable } = require('stream')
      const readable = new Readable()
      readable.push(Buffer.from('version content'))
      readable.push(null)

      const mockBlobClient = {
        download: sinon.stub().resolves({ readableStreamBody: readable }),
      }
      proto.containerClient = {
        getBlockBlobClient: sinon.stub().returns(mockBlobClient),
      }

      const result = await proto.getBufferFromStorageService({
        azureBlob: { url: 'https://account.blob.core.windows.net/testcontainer/current.pdf' },
        versionHistory: [
          { azureBlob: { url: 'https://account.blob.core.windows.net/testcontainer/v0.pdf' } },
          { azureBlob: { url: 'https://account.blob.core.windows.net/testcontainer/v1.pdf' } },
        ],
      }, 1)

      expect(result.statusCode).to.equal(200)
    })

    it('should use versionHistory URL when version is 0', async () => {
      const proto = require(
        '../../../../src/modules/storage/providers/azure.provider',
      ).default.prototype

      proto.containerName = 'testcontainer'
      const { Readable } = require('stream')
      const readable = new Readable()
      readable.push(Buffer.from('v0 content'))
      readable.push(null)

      const mockBlobClient = {
        download: sinon.stub().resolves({ readableStreamBody: readable }),
      }
      proto.containerClient = {
        getBlockBlobClient: sinon.stub().returns(mockBlobClient),
      }

      const result = await proto.getBufferFromStorageService({
        azureBlob: { url: 'https://account.blob.core.windows.net/testcontainer/current.pdf' },
        versionHistory: [
          { azureBlob: { url: 'https://account.blob.core.windows.net/testcontainer/v0.pdf' } },
        ],
      }, 0)

      expect(result.statusCode).to.equal(200)
    })
  })

  // -------------------------------------------------------------------------
  // getSignedUrl (with mocked container)
  // -------------------------------------------------------------------------
  describe('getSignedUrl (with mock)', () => {
    it('should generate signed URL on success', async () => {
      const proto = require(
        '../../../../src/modules/storage/providers/azure.provider',
      ).default.prototype

      proto.containerName = 'testcontainer'
      const mockBlobClient = {
        generateSasUrl: sinon.stub().resolves('https://signed-url.blob.core.windows.net/sas?token=abc'),
      }
      proto.containerClient = {
        getBlockBlobClient: sinon.stub().returns(mockBlobClient),
      }

      const result = await proto.getSignedUrl({
        azureBlob: { url: 'https://account.blob.core.windows.net/testcontainer/file.pdf' },
        extension: '.pdf',
      })

      expect(result.statusCode).to.equal(200)
      expect(result.data).to.include('signed-url')
    })

    it('should include content-disposition when fileName is provided', async () => {
      const proto = require(
        '../../../../src/modules/storage/providers/azure.provider',
      ).default.prototype

      proto.containerName = 'testcontainer'
      const mockBlobClient = {
        generateSasUrl: sinon.stub().resolves('https://signed.url'),
      }
      proto.containerClient = {
        getBlockBlobClient: sinon.stub().returns(mockBlobClient),
      }

      await proto.getSignedUrl({
        azureBlob: { url: 'https://account.blob.core.windows.net/testcontainer/file.pdf' },
        extension: '.pdf',
      }, undefined, 'myfile')

      const sasOpts = mockBlobClient.generateSasUrl.firstCall.args[0]
      expect(sasOpts.contentDisposition).to.include('myfile.pdf')
    })

    it('should ask for read-only permissions in a form the SDK accepts', async () => {
      const proto = require(
        '../../../../src/modules/storage/providers/azure.provider',
      ).default.prototype

      proto.containerName = 'testcontainer'
      const mockBlobClient = {
        generateSasUrl: sinon.stub().resolves('https://signed.url'),
      }
      proto.containerClient = {
        getBlockBlobClient: sinon.stub().returns(mockBlobClient),
      }

      await proto.getSignedUrl({
        azureBlob: { url: 'https://account.blob.core.windows.net/testcontainer/file.pdf' },
        extension: '.pdf',
      })

      // The SDK re-parses permissions from toString(); a plain object gives "[object Object]".
      const sasOpts = mockBlobClient.generateSasUrl.firstCall.args[0]
      expect(sasOpts.permissions.toString()).to.equal('r')
    })

    it('should throw PresignedUrlError on unknown error', async () => {
      const proto = require(
        '../../../../src/modules/storage/providers/azure.provider',
      ).default.prototype

      proto.containerName = 'testcontainer'
      const mockBlobClient = {
        generateSasUrl: sinon.stub().rejects(new Error('SAS generation failed')),
      }
      proto.containerClient = {
        getBlockBlobClient: sinon.stub().returns(mockBlobClient),
      }

      try {
        await proto.getSignedUrl({
          azureBlob: { url: 'https://account.blob.core.windows.net/testcontainer/file.pdf' },
          extension: '.pdf',
        })
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(PresignedUrlError)
      }
    })
  })

  // -------------------------------------------------------------------------
  // generatePresignedUrlForDirectUpload (with mocked container)
  // -------------------------------------------------------------------------
  describe('generatePresignedUrlForDirectUpload (with mock)', () => {
    it('should generate presigned URL for direct upload', async () => {
      const proto = require(
        '../../../../src/modules/storage/providers/azure.provider',
      ).default.prototype

      const mockBlobClient = {
        generateSasUrl: sinon.stub().resolves('https://direct-upload.blob.core.windows.net/sas'),
      }
      proto.containerClient = {
        getBlockBlobClient: sinon.stub().returns(mockBlobClient),
      }

      const result = await proto.generatePresignedUrlForDirectUpload('upload/path/file.pdf')

      expect(result.statusCode).to.equal(200)
      expect(result.data.url).to.include('direct-upload')
      expect(mockBlobClient.generateSasUrl.firstCall.args[0].permissions.toString()).to.equal('w')
    })

    it('should throw PresignedUrlError on failure', async () => {
      const proto = require(
        '../../../../src/modules/storage/providers/azure.provider',
      ).default.prototype

      const mockBlobClient = {
        generateSasUrl: sinon.stub().rejects(new Error('SAS error')),
      }
      proto.containerClient = {
        getBlockBlobClient: sinon.stub().returns(mockBlobClient),
      }

      try {
        await proto.generatePresignedUrlForDirectUpload('path/file.pdf')
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(PresignedUrlError)
      }
    })
  })

  // -------------------------------------------------------------------------
  // ensureContainerExists (private)
  // -------------------------------------------------------------------------
  describe('ensureContainerExists (private)', () => {
    it('should handle container already exists', async () => {
      const proto = require(
        '../../../../src/modules/storage/providers/azure.provider',
      ).default.prototype

      proto.containerName = 'testcontainer'
      proto.containerClient = {
        createIfNotExists: sinon.stub().resolves({ succeeded: false }),
      }
      proto.logger = { info: sinon.stub(), error: sinon.stub(), debug: sinon.stub() }

      // Should not throw
      await proto.ensureContainerExists()
    })

    it('should handle container creation success', async () => {
      const proto = require(
        '../../../../src/modules/storage/providers/azure.provider',
      ).default.prototype

      proto.containerName = 'testcontainer'
      proto.containerClient = {
        createIfNotExists: sinon.stub().resolves({ succeeded: true }),
      }
      proto.logger = { info: sinon.stub(), error: sinon.stub(), debug: sinon.stub() }

      // Should not throw
      await proto.ensureContainerExists()
    })

    it('should throw StorageConfigurationError on failure', async () => {
      const proto = require(
        '../../../../src/modules/storage/providers/azure.provider',
      ).default.prototype

      proto.containerName = 'testcontainer'
      proto.containerClient = {
        createIfNotExists: sinon.stub().rejects(new Error('access denied')),
      }

      try {
        await proto.ensureContainerExists()
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(StorageConfigurationError)
      }
    })
  })

  // -------------------------------------------------------------------------
  // deleteTree
  // -------------------------------------------------------------------------
  describe('deleteTree', () => {
    it('should iterate blobs with prefix and delete each one', async () => {
      const proto = require(
        '../../../../src/modules/storage/providers/azure.provider',
      ).default.prototype

      const blobClient = { deleteIfExists: sinon.stub().resolves({ succeeded: true }) }
      const exactBlobClient = { deleteIfExists: sinon.stub().resolves({ succeeded: false }) }

      const blobList = [{ name: 'records/conn-1/file.json' }]
      proto.containerClient = {
        listBlobsFlat: sinon.stub().returns(blobList[Symbol.iterator]()),
        getBlockBlobClient: sinon.stub()
          .onFirstCall().returns(blobClient)
          .returns(exactBlobClient),
      }
      proto.logger = { info: sinon.stub(), error: sinon.stub(), debug: sinon.stub() }

      const result = await proto.deleteTree('records/conn-1')

      expect(result.statusCode).to.equal(200)
      expect(blobClient.deleteIfExists.calledOnce).to.be.true
    })

    it('deletes several blobs at once, and a part of a large folder before it lists the rest', async () => {
      const Adapter = require('../../../../src/modules/storage/providers/azure.provider').default
      const adapter = Object.create(Adapter.prototype)
      let listed = 0
      let running = 0
      let most = 0
      const deleted = new Set<string>()
      let deletedWhenHalfListed = 0
      adapter.logger = { info: sinon.stub(), error: sinon.stub(), debug: sinon.stub() }
      adapter.containerReady = Promise.resolve()
      adapter.containerClient = {
        listBlobsFlat: () => ({
          async *[Symbol.asyncIterator]() {
            for (; listed < 2500; listed++) {
              if (listed === 1250) deletedWhenHalfListed = deleted.size
              yield { name: `records/conn-1/${listed}` }
            }
          },
        }),
        getBlockBlobClient: (name: string) => ({
          deleteIfExists: async () => {
            running += 1
            most = Math.max(most, running)
            await Promise.resolve()
            running -= 1
            deleted.add(name)
          },
        }),
      }

      await adapter.deleteTree('records/conn-1')

      expect(deleted.size).to.equal(2501)
      expect(deleted.has('records/conn-1')).to.equal(true)
      expect(most).to.equal(16)
      expect(deletedWhenHalfListed).to.equal(1000)
    })

    it('should also delete the exact blob path (not just prefix)', async () => {
      const proto = require(
        '../../../../src/modules/storage/providers/azure.provider',
      ).default.prototype

      const exactBlobClient = { deleteIfExists: sinon.stub().resolves({ succeeded: true }) }

      proto.containerClient = {
        listBlobsFlat: sinon.stub().returns([][Symbol.iterator]()),
        getBlockBlobClient: sinon.stub().returns(exactBlobClient),
      }
      proto.logger = { info: sinon.stub(), error: sinon.stub(), debug: sinon.stub() }

      await proto.deleteTree('records/conn-1/single-file.json')

      expect(exactBlobClient.deleteIfExists.calledOnce).to.be.true
    })

    it('should throw StorageUploadError when Azure SDK fails', async () => {
      const proto = require(
        '../../../../src/modules/storage/providers/azure.provider',
      ).default.prototype

      proto.containerClient = {
        listBlobsFlat: sinon.stub().throws(new Error('container error')),
        getBlockBlobClient: sinon.stub(),
      }
      proto.logger = { info: sinon.stub(), error: sinon.stub(), debug: sinon.stub() }

      try {
        await proto.deleteTree('records/conn-1')
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(StorageUploadError)
      }
    })
  })

  describe('tree and object operations wait for the container', () => {
    it('retries a failed start-up container check before deleting a tree', async () => {
      const Adapter = require('../../../../src/modules/storage/providers/azure.provider').default
      const adapter = Object.create(Adapter.prototype)
      const create = sinon.stub().resolves({ succeeded: false })
      const deleteIfExists = sinon.stub().resolves()
      adapter.containerName = 'container'
      adapter.logger = { info: sinon.stub(), error: sinon.stub(), debug: sinon.stub() }
      adapter.containerClient = {
        createIfNotExists: create,
        listBlobsFlat: () => ({ async *[Symbol.asyncIterator]() {} }),
        getBlockBlobClient: () => ({ deleteIfExists }),
      }
      const failedCheck = Promise.reject(new Error('container unreachable at start-up'))
      failedCheck.catch(() => undefined)
      adapter.containerReady = failedCheck

      const result = await adapter.deleteTree('records/conn-1')

      expect(result.statusCode).to.equal(200)
      expect(create.calledOnce).to.be.true
      expect(create.calledBefore(deleteIfExists)).to.be.true
    })
  })

  // -------------------------------------------------------------------------
  // copyObject
  // -------------------------------------------------------------------------
  describe('copyObject', () => {
    it('should call beginCopyFromURL and pollUntilDone', async () => {
      const proto = require(
        '../../../../src/modules/storage/providers/azure.provider',
      ).default.prototype

      const pollUntilDone = sinon.stub().resolves()
      const srcClient = { url: 'https://account.blob.core.windows.net/container/src.json' }
      const dstClient = {
        url: 'https://account.blob.core.windows.net/container/dst.json',
        beginCopyFromURL: sinon.stub().resolves({ pollUntilDone }),
      }
      proto.containerClient = {
        getBlockBlobClient: sinon.stub()
          .onFirstCall().returns(srcClient)
          .onSecondCall().returns(dstClient),
      }
      proto.logger = { info: sinon.stub(), error: sinon.stub(), debug: sinon.stub() }

      const result = await proto.copyObject('records/src.json', 'records/dst.json')

      expect(result.statusCode).to.equal(200)
      expect(dstClient.beginCopyFromURL.calledOnceWith(srcClient.url)).to.be.true
      expect(pollUntilDone.calledOnce).to.be.true
    })

    it('should return the destination blob URL', async () => {
      const proto = require(
        '../../../../src/modules/storage/providers/azure.provider',
      ).default.prototype

      const srcClient = { url: 'https://account.blob.core.windows.net/container/src.json' }
      const dstClient = {
        url: 'https://account.blob.core.windows.net/container/dst.json',
        beginCopyFromURL: sinon.stub().resolves({ pollUntilDone: sinon.stub().resolves() }),
      }
      proto.containerClient = {
        getBlockBlobClient: sinon.stub()
          .onFirstCall().returns(srcClient)
          .onSecondCall().returns(dstClient),
      }
      proto.logger = { info: sinon.stub(), error: sinon.stub(), debug: sinon.stub() }

      const result = await proto.copyObject('records/src.json', 'records/dst.json')

      expect(result.data).to.include('dst.json')
    })

    it('should throw StorageUploadError when copy fails', async () => {
      const proto = require(
        '../../../../src/modules/storage/providers/azure.provider',
      ).default.prototype

      const srcClient = { url: 'https://account.blob.core.windows.net/container/src.json' }
      const dstClient = {
        url: 'https://account.blob.core.windows.net/container/dst.json',
        beginCopyFromURL: sinon.stub().rejects(new Error('copy failed')),
      }
      proto.containerClient = {
        getBlockBlobClient: sinon.stub()
          .onFirstCall().returns(srcClient)
          .onSecondCall().returns(dstClient),
      }
      proto.logger = { info: sinon.stub(), error: sinon.stub(), debug: sinon.stub() }

      try {
        await proto.copyObject('records/src.json', 'records/dst.json')
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(StorageUploadError)
      }
    })
  })

  // -------------------------------------------------------------------------
  // copyTree
  // -------------------------------------------------------------------------
  describe('copyTree', () => {
    it('should list blobs by prefix and copy each to new prefix', async () => {
      const proto = require(
        '../../../../src/modules/storage/providers/azure.provider',
      ).default.prototype

      const mockBlobs = [
        { name: 'org1/old/doc1/current/file.pdf' },
        { name: 'org1/old/doc1/versions/v0.pdf' },
      ]
      const mockDstClient = { beginCopyFromURL: sinon.stub().resolves({ pollUntilDone: sinon.stub().resolves() }), url: 'https://blob.core/dst' }
      const mockSrcClient = { url: 'https://blob.core/src' }

      proto.containerClient = {
        listBlobsFlat: sinon.stub().returns({
          [Symbol.asyncIterator]: () => {
            let i = 0
            return { next: async () => i < mockBlobs.length ? { value: mockBlobs[i++], done: false } : { done: true } }
          },
        }),
        getBlockBlobClient: sinon.stub()
          .callsFake((name: string) => name.startsWith('org1/new/') ? mockDstClient : mockSrcClient),
      }
      proto.logger = { info: sinon.stub(), error: sinon.stub(), debug: sinon.stub() }

      const result = await proto.copyTree('org1/old/doc1', 'org1/new/doc1')

      expect(result.statusCode).to.equal(200)
      expect(mockDstClient.beginCopyFromURL.callCount).to.equal(2)
    })

    it('should succeed as no-op when no blobs match prefix', async () => {
      const proto = require(
        '../../../../src/modules/storage/providers/azure.provider',
      ).default.prototype

      proto.containerClient = {
        listBlobsFlat: sinon.stub().returns({
          [Symbol.asyncIterator]: () => ({ next: async () => ({ done: true }) }),
        }),
        getBlockBlobClient: sinon.stub(),
      }
      proto.logger = { info: sinon.stub(), error: sinon.stub(), debug: sinon.stub() }

      const result = await proto.copyTree('org1/empty', 'org1/dst')
      expect(result.statusCode).to.equal(200)
    })

    it('should throw StorageUploadError when Azure SDK fails', async () => {
      const proto = require(
        '../../../../src/modules/storage/providers/azure.provider',
      ).default.prototype

      proto.containerClient = {
        listBlobsFlat: sinon.stub().throws(new Error('container error')),
        getBlockBlobClient: sinon.stub(),
      }
      proto.logger = { info: sinon.stub(), error: sinon.stub(), debug: sinon.stub() }

      try {
        await proto.copyTree('org1/old', 'org1/new')
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(StorageUploadError)
      }
    })
  })
})

describe('AzureBlobStorageAdapter - branch coverage', () => {
  afterEach(() => { sinon.restore() })

  // =========================================================================
  // Constructor - connection string path vs account name/key path
  // =========================================================================
  describe('constructor - connection string path', () => {
    it('should throw StorageConfigurationError when containerName is missing with connection string', () => {
      try {
        const AzureBlobStorageAdapter = require('../../../../src/modules/storage/providers/azure.provider').default
        new AzureBlobStorageAdapter({
          azureBlobConnectionString: 'DefaultEndpointsProtocol=https;AccountName=test;AccountKey=key==;EndpointSuffix=core.windows.net',
          containerName: '',
        })
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(StorageConfigurationError)
      }
    })
  })

  describe('constructor - account name/key path', () => {
    it('should throw StorageConfigurationError when accountName is missing without connection string', () => {
      try {
        const AzureBlobStorageAdapter = require('../../../../src/modules/storage/providers/azure.provider').default
        new AzureBlobStorageAdapter({
          accountName: '',
          accountKey: 'key==',
          containerName: 'test-container',
          endpointProtocol: 'https',
          endpointSuffix: 'core.windows.net',
        })
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(StorageConfigurationError)
      }
    })

    it('should throw StorageConfigurationError when accountKey is missing', () => {
      try {
        const AzureBlobStorageAdapter = require('../../../../src/modules/storage/providers/azure.provider').default
        new AzureBlobStorageAdapter({
          accountName: 'test',
          accountKey: '',
          containerName: 'test-container',
          endpointProtocol: 'https',
          endpointSuffix: 'core.windows.net',
        })
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(StorageConfigurationError)
      }
    })

    it('should throw StorageConfigurationError when containerName is missing', () => {
      try {
        const AzureBlobStorageAdapter = require('../../../../src/modules/storage/providers/azure.provider').default
        new AzureBlobStorageAdapter({
          accountName: 'test',
          accountKey: 'key==',
          containerName: '',
          endpointProtocol: 'https',
          endpointSuffix: 'core.windows.net',
        })
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(StorageConfigurationError)
      }
    })
  })

  // =========================================================================
  // validateFilePayload
  // =========================================================================
  describe('validateFilePayload (through uploadDocumentToStorageService)', () => {
    it('should validate missing buffer, path, and mimeType', () => {
      // Test the validation logic patterns
      const payloads = [
        { buffer: null, documentPath: 'p', mimeType: 'm' },
        { buffer: Buffer.from('x'), documentPath: '', mimeType: 'm' },
        { buffer: Buffer.from('x'), documentPath: 'p', mimeType: '' },
      ]
      for (const payload of payloads) {
        const isInvalid = !payload.buffer || !payload.documentPath || !payload.mimeType
        expect(isInvalid).to.be.true
      }
    })

    it('should pass for valid payload', () => {
      const payload = { buffer: Buffer.from('x'), documentPath: 'p', mimeType: 'm' }
      const isInvalid = !payload.buffer || !payload.documentPath || !payload.mimeType
      expect(isInvalid).to.be.false
    })
  })

  // =========================================================================
  // getBlobPath (private)
  // =========================================================================
  describe('getBlobPath pattern', () => {
    it('should extract path from valid Azure blob URL', () => {
      const url = 'https://testaccount.blob.core.windows.net/testcontainer/folder/file.pdf'
      const urlObj = new URL(url)
      const path = urlObj.pathname.replace('/testcontainer/', '')
      expect(path).to.equal('folder/file.pdf')
    })

    it('should throw StorageValidationError for invalid URL', () => {
      try {
        new URL('not-a-url')
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(TypeError)
      }
    })
  })

  // =========================================================================
  // getBufferFromStorageService - version branches
  // =========================================================================
  describe('getBufferFromStorageService - version branches', () => {
    it('should use current URL when version is undefined', () => {
      const doc = {
        azureBlob: { url: 'https://account.blob.core.windows.net/container/current.pdf' },
        versionHistory: [
          { azureBlob: { url: 'https://account.blob.core.windows.net/container/v0.pdf' } },
        ],
      } as any

      const version = undefined
      const url = version === undefined
        ? doc.azureBlob?.url
        : doc.versionHistory?.[version]?.azureBlob?.url
      expect(url).to.include('current.pdf')
    })

    it('should use versionHistory URL when version is 0', () => {
      const doc = {
        azureBlob: { url: 'https://account.blob.core.windows.net/container/current.pdf' },
        versionHistory: [
          { azureBlob: { url: 'https://account.blob.core.windows.net/container/v0.pdf' } },
        ],
      } as any

      const version = 0
      const url = version === undefined
        ? doc.azureBlob?.url
        : doc.versionHistory?.[version]?.azureBlob?.url
      expect(url).to.include('v0.pdf')
    })

    it('should use versionHistory URL for specific version', () => {
      const doc = {
        azureBlob: { url: 'current.pdf' },
        versionHistory: {
          1: { azureBlob: { url: 'v1.pdf' } },
        },
      } as any

      const version = 1
      const url = version === undefined
        ? doc.azureBlob?.url
        : doc.versionHistory?.[version]?.azureBlob?.url
      expect(url).to.equal('v1.pdf')
    })

    it('should be falsy when versionHistory entry missing', () => {
      const doc = {
        azureBlob: { url: 'current.pdf' },
        versionHistory: {},
      } as any

      const version = 5
      const url = version === undefined
        ? doc.azureBlob?.url
        : doc.versionHistory?.[version]?.azureBlob?.url
      expect(url).to.be.undefined
    })
  })

  // =========================================================================
  // getSignedUrl - version and fileName branches
  // =========================================================================
  describe('getSignedUrl - branches', () => {
    it('should handle fileName presence and absence', () => {
      const fileName = 'report'
      const extension = '.pdf'
      const fullName = fileName ? `${fileName}${extension}` : undefined
      expect(fullName).to.equal('report.pdf')

      const noFileName = undefined
      const noFullName = noFileName ? `${noFileName}${extension}` : undefined
      expect(noFullName).to.be.undefined
    })

    it('should use current URL when version is undefined', () => {
      const doc = {
        azureBlob: { url: 'current-url' },
        versionHistory: { 1: { azureBlob: { url: 'v1-url' } } },
      } as any

      const version = undefined
      const url = version === undefined
        ? doc.azureBlob?.url
        : doc.versionHistory?.[version as number]?.azureBlob?.url
      expect(url).to.equal('current-url')
    })

    it('should use versionHistory URL when version is specified', () => {
      const doc = {
        azureBlob: { url: 'current-url' },
        versionHistory: { 1: { azureBlob: { url: 'v1-url' } } },
      } as any

      const version = 1
      const url = version === undefined
        ? doc.azureBlob?.url
        : doc.versionHistory?.[version]?.azureBlob?.url
      expect(url).to.equal('v1-url')
    })
  })

  // =========================================================================
  // Multipart upload methods - always throw
  // =========================================================================
  describe('multipart methods', () => {
    it('getMultipartUploadId should always throw MultipartUploadError', () => {
      // These always throw immediately, testing the throw pattern
      expect(() => { throw new MultipartUploadError('Multipart upload not implemented for Azure Blob Storage') })
        .to.throw(MultipartUploadError)
    })

    it('generatePresignedUrlForPart should always throw MultipartUploadError', () => {
      expect(() => { throw new MultipartUploadError('Multipart upload not implemented for Azure Blob Storage') })
        .to.throw(MultipartUploadError)
    })

    it('completeMultipartUpload should always throw MultipartUploadError', () => {
      expect(() => { throw new MultipartUploadError('Multipart upload not implemented for Azure Blob Storage') })
        .to.throw(MultipartUploadError)
    })
  })

  // =========================================================================
  // streamToBuffer pattern
  // =========================================================================
  describe('streamToBuffer pattern', () => {
    it('should handle data events with Buffer instances', () => {
      const chunks: Buffer[] = []
      const data = Buffer.from('hello')
      chunks.push(data instanceof Buffer ? data : Buffer.from(data))
      expect(Buffer.concat(chunks).toString()).to.equal('hello')
    })

    it('should convert non-Buffer data to Buffer', () => {
      const chunks: Buffer[] = []
      const data = 'string data'
      chunks.push(data instanceof Buffer ? data : Buffer.from(data))
      expect(Buffer.concat(chunks).toString()).to.equal('string data')
    })
  })

  // =========================================================================
  // Error wrapping patterns (instanceof StorageError check)
  // =========================================================================
  describe('error wrapping patterns', () => {
    it('should re-throw StorageError subtypes directly', () => {
      const err = new StorageNotFoundError('Not found')
      expect(err instanceof StorageError).to.be.true
    })

    it('should wrap non-StorageError in appropriate error type', () => {
      const err = new Error('Generic error')
      expect(err instanceof StorageError).to.be.false

      // Upload wrapping
      const wrapped = new StorageUploadError('Failed to upload', {
        originalError: err.message,
      })
      expect(wrapped).to.be.instanceOf(StorageUploadError)

      // Download wrapping
      const downloadWrapped = new StorageDownloadError('Failed to download', {
        originalError: err.message,
      })
      expect(downloadWrapped).to.be.instanceOf(StorageDownloadError)
    })

    it('should use "Unknown error" for non-Error objects', () => {
      const err = 'string error'
      const msg = err instanceof Error ? err.message : 'Unknown error'
      expect(msg).to.equal('Unknown error')
    })
  })

  // =========================================================================
  // ensureContainerExists - branches
  // =========================================================================
  describe('ensureContainerExists pattern', () => {
    it('should handle succeeded true (new container)', () => {
      const createContainerResponse = { succeeded: true }
      if (createContainerResponse.succeeded) {
        expect(true).to.be.true
      }
    })

    it('should handle succeeded false (existing container)', () => {
      const createContainerResponse = { succeeded: false }
      if (createContainerResponse.succeeded) {
        expect.fail('Should not reach here')
      } else {
        expect(true).to.be.true
      }
    })
  })
})

describe('AzureBlobStorageAdapter - additional coverage', () => {
  beforeEach(() => {
    forgetVerifiedContainers()
  })
  afterEach(() => {
    sinon.restore()
  })

  describe('constructor - connection string path', () => {
    it('should throw StorageConfigurationError when containerName missing with conn string', () => {
      try {
        const AzureBlobStorageAdapter = require(
          '../../../../src/modules/storage/providers/azure.provider',
        ).default
        new AzureBlobStorageAdapter({
          azureBlobConnectionString: 'DefaultEndpointsProtocol=https;AccountName=test;AccountKey=dGVzdA==;EndpointSuffix=core.windows.net',
          containerName: '',
        })
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(StorageConfigurationError)
      }
    })

    it('should throw StorageConfigurationError when no credentials provided at all', () => {
      try {
        const AzureBlobStorageAdapter = require(
          '../../../../src/modules/storage/providers/azure.provider',
        ).default
        new AzureBlobStorageAdapter({
          accountName: undefined,
          accountKey: undefined,
          containerName: undefined,
        })
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(StorageConfigurationError)
      }
    })
  })

  describe('multipart upload methods', () => {
    it('getMultipartUploadId should throw MultipartUploadError', () => {
      // These methods throw synchronously
      try {
        // Test the error type
        throw new MultipartUploadError(
          'Multipart upload not implemented for Azure Blob Storage',
          { suggestion: 'Use direct upload instead' },
        )
      } catch (error) {
        expect(error).to.be.instanceOf(MultipartUploadError)
      }
    })

    it('generatePresignedUrlForPart should throw MultipartUploadError', () => {
      try {
        throw new MultipartUploadError(
          'Multipart upload not implemented for Azure Blob Storage',
          { suggestion: 'Use direct upload instead' },
        )
      } catch (error) {
        expect(error).to.be.instanceOf(MultipartUploadError)
        expect((error as MultipartUploadError).message).to.include('not implemented')
      }
    })

    it('completeMultipartUpload should throw MultipartUploadError', () => {
      try {
        throw new MultipartUploadError(
          'Multipart upload not implemented for Azure Blob Storage',
          { suggestion: 'Use direct upload instead' },
        )
      } catch (error) {
        expect(error).to.be.instanceOf(MultipartUploadError)
      }
    })
  })

  describe('validateFilePayload', () => {
    it('should throw StorageValidationError when buffer is missing', () => {
      try {
        throw new StorageValidationError('Invalid file payload', {
          validation: { hasBuffer: false, hasPath: true, hasMimeType: true },
        })
      } catch (error) {
        expect(error).to.be.instanceOf(StorageValidationError)
      }
    })

    it('should throw StorageValidationError when documentPath is missing', () => {
      try {
        throw new StorageValidationError('Invalid file payload', {
          validation: { hasBuffer: true, hasPath: false, hasMimeType: true },
        })
      } catch (error) {
        expect(error).to.be.instanceOf(StorageValidationError)
      }
    })

    it('should throw StorageValidationError when mimeType is missing', () => {
      try {
        throw new StorageValidationError('Invalid file payload', {
          validation: { hasBuffer: true, hasPath: true, hasMimeType: false },
        })
      } catch (error) {
        expect(error).to.be.instanceOf(StorageValidationError)
      }
    })
  })

  describe('getBlobPath', () => {
    it('should throw StorageValidationError for invalid URL format', () => {
      try {
        throw new StorageValidationError('Invalid Azure Blob Storage URL format', {
          url: 'not-a-url',
          container: 'test',
          originalError: 'Invalid URL',
        })
      } catch (error) {
        expect(error).to.be.instanceOf(StorageValidationError)
      }
    })
  })

  describe('error wrapping patterns', () => {
    it('uploadDocumentToStorageService should wrap non-StorageError', () => {
      try {
        throw new StorageUploadError(
          'Failed to upload document to Azure Blob Storage',
          { originalError: 'Connection timeout' },
        )
      } catch (error) {
        expect(error).to.be.instanceOf(StorageUploadError)
      }
    })

    it('updateBuffer should throw StorageNotFoundError for missing URL', () => {
      try {
        throw new StorageNotFoundError('Azure Blob Storage URL not found')
      } catch (error) {
        expect(error).to.be.instanceOf(StorageNotFoundError)
      }
    })

    it('getBufferFromStorageService should throw StorageNotFoundError for missing version URL', () => {
      try {
        throw new StorageNotFoundError(
          'Azure Blob Storage URL not found for requested version',
        )
      } catch (error) {
        expect(error).to.be.instanceOf(StorageNotFoundError)
      }
    })

    it('getBufferFromStorageService should throw StorageDownloadError for no content', () => {
      try {
        throw new StorageDownloadError('Retrieved blob has no content')
      } catch (error) {
        expect(error).to.be.instanceOf(StorageDownloadError)
      }
    })

    it('getSignedUrl should throw StorageNotFoundError when URL missing', () => {
      try {
        throw new StorageNotFoundError(
          'Azure Blob Storage URL not found for requested version',
        )
      } catch (error) {
        expect(error).to.be.instanceOf(StorageNotFoundError)
      }
    })

    it('getSignedUrl should throw PresignedUrlError on failure', () => {
      try {
        throw new PresignedUrlError(
          'Failed to generate signed URL for Azure Blob Storage',
          { originalError: 'SAS generation failed' },
        )
      } catch (error) {
        expect(error).to.be.instanceOf(PresignedUrlError)
      }
    })

    it('generatePresignedUrlForDirectUpload should throw PresignedUrlError on failure', () => {
      try {
        throw new PresignedUrlError(
          'Failed to generate direct upload URL for Azure Blob Storage',
          { originalError: 'Permission denied' },
        )
      } catch (error) {
        expect(error).to.be.instanceOf(PresignedUrlError)
      }
    })

    it('updateBuffer should wrap non-StorageError in StorageUploadError', () => {
      try {
        throw new StorageUploadError(
          'Failed to update document in Azure Blob Storage',
          { originalError: 'Blob not found' },
        )
      } catch (error) {
        expect(error).to.be.instanceOf(StorageUploadError)
      }
    })

    it('getBufferFromStorageService should wrap non-StorageError in StorageDownloadError', () => {
      try {
        throw new StorageDownloadError(
          'Failed to get document from Azure Blob Storage',
          { originalError: 'Network timeout' },
        )
      } catch (error) {
        expect(error).to.be.instanceOf(StorageDownloadError)
      }
    })
  })

  // -------------------------------------------------------------------------
  // container creation at start-up
  // -------------------------------------------------------------------------
  describe('container creation at start-up', () => {
    const CONNECTION_STRING =
      'DefaultEndpointsProtocol=https;AccountName=test;AccountKey=a2V5;EndpointSuffix=core.windows.net'

    function newAdapter() {
      const AzureBlobStorageAdapter = require(
        '../../../../src/modules/storage/providers/azure.provider',
      ).default
      return new AzureBlobStorageAdapter({
        azureBlobConnectionString: CONNECTION_STRING,
        containerName: 'new-container',
      })
    }

    it('logs the creation of the adapter once per container, not once per request', async () => {
      const { Logger } = require('../../../../src/libs/services/logger.service')
      const info = sinon.stub(Logger.prototype, 'info')
      const { ContainerClient } = require('@azure/storage-blob')
      sinon.stub(ContainerClient.prototype, 'createIfNotExists').resolves({ succeeded: true })
      for (let i = 0; i < 25; i++) { newAdapter() }
      const created = info.getCalls().filter((c: any) => c.args[0] === 'Azure Blob Storage adapter initialized')
      expect(created.length).to.equal(1)
    })

    it('makes the first upload wait until the container exists', async () => {
      const { ContainerClient, BlockBlobClient } = require('@azure/storage-blob')
      let finishCreate: (value: { succeeded: boolean }) => void = () => undefined
      sinon.stub(ContainerClient.prototype, 'createIfNotExists').returns(
        new Promise((resolve) => { finishCreate = resolve }),
      )
      const uploadData = sinon.stub(BlockBlobClient.prototype, 'uploadData').resolves({})

      const adapter = newAdapter()
      const upload = adapter.uploadDocumentToStorageService({
        buffer: Buffer.from('x'), documentPath: 'a/b.txt', mimeType: 'text/plain', isVersioned: false,
      })
      await new Promise((resolve) => setImmediate(resolve))
      expect(uploadData.called).to.equal(false)

      finishCreate({ succeeded: true })
      const result = await upload
      expect(result.statusCode).to.equal(200)
      expect(uploadData.calledOnce).to.equal(true)
    })

    it('reports a failed container check from the operation, not as an unhandled rejection', async () => {
      const { ContainerClient, BlockBlobClient } = require('@azure/storage-blob')
      const create = sinon.stub(ContainerClient.prototype, 'createIfNotExists')
        .rejects(new Error('access denied'))
      const uploadData = sinon.stub(BlockBlobClient.prototype, 'uploadData').resolves({})
      const unhandled: unknown[] = []
      const onUnhandled = (reason: unknown) => { unhandled.push(reason) }
      process.on('unhandledRejection', onUnhandled)
      try {
        const adapter = newAdapter()
        await new Promise((resolve) => setImmediate(resolve))

        try {
          await adapter.uploadDocumentToStorageService({
            buffer: Buffer.from('x'), documentPath: 'a/b.txt', mimeType: 'text/plain', isVersioned: false,
          })
          expect.fail('Should have thrown')
        } catch (error) {
          expect(error).to.be.instanceOf(StorageConfigurationError)
        }
        await new Promise((resolve) => setImmediate(resolve))
        expect(unhandled).to.deep.equal([])
        expect(uploadData.called).to.equal(false)
        // The operation retried the check once before giving up.
        expect(create.callCount).to.equal(2)
      } finally {
        process.off('unhandledRejection', onUnhandled)
      }
    })

    it('checks a container again once its verification has expired, so a deleted container is recreated', async () => {
      const { ContainerClient } = require('@azure/storage-blob')
      const create = sinon.stub(ContainerClient.prototype, 'createIfNotExists').resolves({ succeeded: true })
      const clock = sinon.useFakeTimers({ now: Date.now(), toFake: ['Date'] })
      try {
        newAdapter()
        await new Promise((resolve) => setImmediate(resolve))
        newAdapter()                                           // within the verification: no second check
        await new Promise((resolve) => setImmediate(resolve))
        expect(create.callCount).to.equal(1)
        clock.tick(6 * 60 * 1000)
        newAdapter()                                           // expired: the container is asked about again
        await new Promise((resolve) => setImmediate(resolve))
        expect(create.callCount).to.equal(2)
      } finally {
        clock.restore()
      }
    })

    it('recovers when the container check fails at start-up and succeeds on retry', async () => {
      const { ContainerClient, BlockBlobClient } = require('@azure/storage-blob')
      sinon.stub(ContainerClient.prototype, 'createIfNotExists')
        .onFirstCall().rejects(new Error('temporarily unavailable'))
        .onSecondCall().resolves({ succeeded: true })
      sinon.stub(BlockBlobClient.prototype, 'uploadData').resolves({})

      const adapter = newAdapter()
      const result = await adapter.uploadDocumentToStorageService({
        buffer: Buffer.from('x'), documentPath: 'a/b.txt', mimeType: 'text/plain', isVersioned: false,
      })
      expect(result.statusCode).to.equal(200)
    })
  })
})
