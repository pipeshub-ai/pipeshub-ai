import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import {
  parseBoolean,
  getArtifactSetFolder,
  getArtifactSetRoot,
  isValidStorageVendor,
  getExtension,
  hasExtension,
  getBaseUrl,
  getStorageVendor,
  encodeRFC5987,
  extractOrgId,
  extractUserId,
  requireId,
  validateFileAndDocumentName,
  getDocumentInfo,
  generatePresignedUrlForDirectUpload,
  createPlaceholderDocument,
  serveFileFromLocalStorage,
  normalizeExtension,
  getFullDocumentPath,
  getVersionFilePath,
  getCurrentFilePath,
  getDocumentRootPath,
} from '../../../../src/modules/storage/utils/utils'
import { StorageVendor } from '../../../../src/modules/storage/types/storage.service.types'
import { BadRequestError, NotFoundError, InternalServerError } from '../../../../src/libs/errors/http.errors'
import { DocumentModel } from '../../../../src/modules/storage/schema/document.schema'
import mongoose from 'mongoose'
import fs from 'fs'
import os from 'os'
import path from 'path'
import { PassThrough } from 'stream'
import { captureLogRecords } from '../../../helpers/log-capture'

describe('storage/utils/utils', () => {
  afterEach(() => {
    sinon.restore()
  })

  // -------------------------------------------------------------------------
  // parseBoolean
  // -------------------------------------------------------------------------
  describe('parseBoolean', () => {
    it('should return true for boolean true', () => {
      expect(parseBoolean(true)).to.be.true
    })

    it('should return false for boolean false', () => {
      expect(parseBoolean(false)).to.be.false
    })

    it('should return true for string "true"', () => {
      expect(parseBoolean('true')).to.be.true
    })

    it('should return true for string "TRUE"', () => {
      expect(parseBoolean('TRUE')).to.be.true
    })

    it('should return true for string "True"', () => {
      expect(parseBoolean('True')).to.be.true
    })

    it('should return false for string "false"', () => {
      expect(parseBoolean('false')).to.be.false
    })

    it('should return false for undefined', () => {
      expect(parseBoolean(undefined)).to.be.false
    })

    it('should return false for null', () => {
      expect(parseBoolean(null)).to.be.false
    })

    it('should return false for random string', () => {
      expect(parseBoolean('yes')).to.be.false
    })

    it('should return false for empty string', () => {
      expect(parseBoolean('')).to.be.false
    })
  })

  // -------------------------------------------------------------------------
  // isValidStorageVendor
  // -------------------------------------------------------------------------
  describe('isValidStorageVendor', () => {
    it('should return true for s3', () => {
      expect(isValidStorageVendor('s3')).to.be.true
    })

    it('should return true for azureBlob', () => {
      expect(isValidStorageVendor('azureBlob')).to.be.true
    })

    it('should return true for local', () => {
      expect(isValidStorageVendor('local')).to.be.true
    })

    it('should return false for unknown vendor', () => {
      expect(isValidStorageVendor('gcs')).to.be.false
    })

    it('should return false for empty string', () => {
      expect(isValidStorageVendor('')).to.be.false
    })

    it('should return false for capitalized vendor', () => {
      expect(isValidStorageVendor('S3')).to.be.false
    })
  })

  // -------------------------------------------------------------------------
  // getExtension
  // -------------------------------------------------------------------------
  describe('getExtension', () => {
    it('should return file extension', () => {
      expect(getExtension('file.pdf')).to.equal('pdf')
    })

    it('should return last extension for multiple dots', () => {
      expect(getExtension('file.name.pdf')).to.equal('pdf')
    })

    it('should return empty string for no extension', () => {
      expect(getExtension('file')).to.equal('')
    })

    it('should return empty string for empty input', () => {
      expect(getExtension('')).to.equal('')
    })

    it('should return empty string for undefined/null', () => {
      expect(getExtension(undefined as any)).to.equal('')
      expect(getExtension(null as any)).to.equal('')
    })

    it('should return empty string for file ending with dot', () => {
      expect(getExtension('file.')).to.equal('')
    })

    it('should handle long extensions', () => {
      expect(getExtension('document.docx')).to.equal('docx')
    })
  })

  // -------------------------------------------------------------------------
  // hasExtension
  // -------------------------------------------------------------------------
  describe('hasExtension', () => {
    it('should return false for undefined', () => {
      expect(hasExtension(undefined)).to.be.false
    })

    it('should return true for name with valid extension', () => {
      expect(hasExtension('file.pdf')).to.be.true
    })

    it('should return false for name without extension', () => {
      expect(hasExtension('filename')).to.be.false
    })

    it('should return false for name with unknown extension', () => {
      expect(hasExtension('file.xyz123unknown')).to.be.false
    })
  })

  // -------------------------------------------------------------------------
  // getBaseUrl
  // -------------------------------------------------------------------------
  describe('getBaseUrl', () => {
    it('should return URL without query string', () => {
      expect(getBaseUrl('https://example.com/file?token=abc')).to.equal('https://example.com/file')
    })

    it('should return full URL if no query string', () => {
      expect(getBaseUrl('https://example.com/file')).to.equal('https://example.com/file')
    })

    it('should handle URL with multiple query params', () => {
      expect(getBaseUrl('https://example.com/file?a=1&b=2')).to.equal('https://example.com/file')
    })

    it('should return empty string for empty input', () => {
      expect(getBaseUrl('')).to.equal('')
    })
  })

  // -------------------------------------------------------------------------
  // getStorageVendor
  // -------------------------------------------------------------------------
  describe('getStorageVendor', () => {
    it('should return S3 for "s3"', () => {
      expect(getStorageVendor('s3')).to.equal(StorageVendor.S3)
    })

    it('should return AzureBlob for "azureBlob"', () => {
      expect(getStorageVendor('azureBlob')).to.equal(StorageVendor.AzureBlob)
    })

    it('should return Local for "local"', () => {
      expect(getStorageVendor('local')).to.equal(StorageVendor.Local)
    })

    it('should throw for invalid storage type', () => {
      expect(() => getStorageVendor('unknown')).to.throw('Invalid storage type')
    })

    it('should throw for empty string', () => {
      expect(() => getStorageVendor('')).to.throw('Invalid storage type')
    })
  })

  // -------------------------------------------------------------------------
  // encodeRFC5987
  // -------------------------------------------------------------------------
  describe('encodeRFC5987', () => {
    it('should encode special characters', () => {
      const result = encodeRFC5987("file'name.pdf")
      expect(result).to.include('%27')
    })

    it('should encode parentheses', () => {
      const result = encodeRFC5987('file(1).pdf')
      expect(result).to.include('%28')
      expect(result).to.include('%29')
    })

    it('should encode asterisks', () => {
      const result = encodeRFC5987('file*.pdf')
      expect(result).to.include('%2A')
    })

    it('should handle simple filename', () => {
      const result = encodeRFC5987('simple.pdf')
      expect(result).to.equal('simple.pdf')
    })

    it('should encode spaces', () => {
      const result = encodeRFC5987('file name.pdf')
      expect(result).to.include('file%20name.pdf')
    })

    it('should encode unicode characters', () => {
      const result = encodeRFC5987('dokument-ä.pdf')
      expect(result).to.include('%C3%A4')
    })
  })

  // -------------------------------------------------------------------------
  // extractOrgId
  // -------------------------------------------------------------------------
  describe('extractOrgId', () => {
    it('should extract orgId from user request', () => {
      const req: any = { user: { orgId: 'org-123' } }
      expect(extractOrgId(req)).to.equal('org-123')
    })

    it('should extract orgId from service request', () => {
      const req: any = { tokenPayload: { orgId: 'org-456' } }
      expect(extractOrgId(req)).to.equal('org-456')
    })

    it('should throw BadRequestError when orgId missing', () => {
      const req: any = {}
      expect(() => extractOrgId(req)).to.throw(BadRequestError)
    })

    it('should prefer user orgId over tokenPayload', () => {
      const req: any = { user: { orgId: 'org-user' }, tokenPayload: { orgId: 'org-token' } }
      expect(extractOrgId(req)).to.equal('org-user')
    })
  })

  // -------------------------------------------------------------------------
  // requireId
  // -------------------------------------------------------------------------
  describe('requireId', () => {
    it('should return the id for a valid one', () => {
      expect(requireId('64d000000000000000000a01', 'organization')).to.equal('64d000000000000000000a01')
    })

    // new ObjectId('user-123') throws a BSONError, which the error middleware answers with 500.
    // A number and a 12-character string are not ids a token should carry; new ObjectId(6)
    // would build an unrelated timestamp id instead of failing.
    const malformed: ReadonlyArray<readonly [unknown, 'organization' | 'user']> = [
      ['user-123', 'user'],
      ['org-1', 'organization'],
      ['', 'user'],
      [6, 'organization'],
      [1234567890123, 'user'],
      ['0123456789ab', 'organization'],
      [{ id: '64d000000000000000000a01' }, 'user'],
    ]
    for (const [id, kind] of malformed) {
      it(`should throw BadRequestError naming the ${kind} id for ${JSON.stringify(id)}`, () => {
        expect(() => requireId(id, kind))
          .to.throw(BadRequestError)
          .with.property('message')
          .that.contains(`The ${kind} id in the storage token isn't valid`)
      })
    }
  })

  // -------------------------------------------------------------------------
  // extractUserId
  // -------------------------------------------------------------------------
  describe('extractUserId', () => {
    it('should extract userId from user request', () => {
      const req: any = { user: { userId: 'user-123' } }
      expect(extractUserId(req)).to.equal('user-123')
    })

    it('should return null for service request without user', () => {
      const req: any = { tokenPayload: { orgId: 'org-1' } }
      expect(extractUserId(req)).to.be.null
    })

    it('should return null for empty request', () => {
      const req: any = {}
      expect(extractUserId(req)).to.be.null
    })
  })

  // -------------------------------------------------------------------------
  // validateFileAndDocumentName
  // -------------------------------------------------------------------------
  describe('validateFileAndDocumentName', () => {
    it('should not throw for valid extension and name', () => {
      expect(() => validateFileAndDocumentName('pdf', 'myDocument', 'file.pdf')).to.not.throw()
    })

    it('should throw for unsupported extension', () => {
      expect(() => validateFileAndDocumentName('xyz123', 'myDoc', 'file.xyz123')).to.throw(BadRequestError)
    })

    it('should throw when document name contains forward slash', () => {
      expect(() => validateFileAndDocumentName('pdf', 'my/doc', 'file.pdf')).to.throw(BadRequestError)
    })

    it('should not throw when document name contains an extension-like segment (multi-dot filenames allowed)', () => {
      expect(() => validateFileAndDocumentName('pdf', 'myDoc.pdf', 'file.pdf')).to.not.throw()
    })

    it('should not throw for undefined document name', () => {
      expect(() => validateFileAndDocumentName('pdf', undefined, 'file.pdf')).to.not.throw()
    })
  })

  // -------------------------------------------------------------------------
  // getDocumentInfo
  // -------------------------------------------------------------------------
  describe('getDocumentInfo', () => {
    it('should call next on error when documentId is missing', async () => {
      const next = sinon.stub()
      const req = {
        params: {},
        user: { orgId: '507f1f77bcf86cd799439011' },
      } as any

      try {
        await getDocumentInfo(req, next)
      } catch {
        // expected
      }
      expect(next.calledOnce).to.be.true
    })

    it('should return document when found', async () => {
      const mockDoc = { _id: 'doc-1', documentName: 'test' }
      sinon.stub(DocumentModel, 'findOne').resolves(mockDoc as any)
      const next = sinon.stub()
      const req = {
        params: { documentId: '507f1f77bcf86cd799439011' },
        user: { orgId: '507f1f77bcf86cd799439012' },
      } as any

      const result = await getDocumentInfo(req, next)
      expect(result).to.exist
      expect(result!.document).to.deep.equal(mockDoc)
    })

    it('should call next when document not found', async () => {
      sinon.stub(DocumentModel, 'findOne').resolves(null)
      const next = sinon.stub()
      const req = {
        params: { documentId: '507f1f77bcf86cd799439011' },
        user: { orgId: '507f1f77bcf86cd799439012' },
      } as any

      try {
        await getDocumentInfo(req, next)
      } catch {
        // expected
      }
      expect(next.calledOnce).to.be.true
    })
  })

  describe('getDocumentInfo - a missing document', () => {
    it('is a 404, which the error middleware logs at warn', async () => {
      sinon.stub(DocumentModel, 'findOne').resolves(null)
      const next = sinon.stub()
      const req = {
        params: { documentId: '507f1f77bcf86cd799439011' },
        tokenPayload: { orgId: '507f1f77bcf86cd799439012' },
      } as any

      try {
        await getDocumentInfo(req, next)
      } catch {
        // expected
      }

      const error = next.firstCall.args[0]
      expect(error.statusCode).to.equal(404)
    })

    it('answers a failed lookup with a 500, which is logged at error', async () => {
      sinon.stub(DocumentModel, 'findOne').rejects(new Error('mongo down'))
      const next = sinon.stub()
      const req = {
        params: { documentId: '507f1f77bcf86cd799439011' },
        tokenPayload: { orgId: '507f1f77bcf86cd799439012' },
      } as any

      try {
        await getDocumentInfo(req, next)
      } catch {
        // expected
      }

      const error = next.firstCall.args[0]
      expect(error.statusCode).to.equal(500)
      expect(error.metadata).to.equal(undefined)
    })
  })

  // -------------------------------------------------------------------------
  // generatePresignedUrlForDirectUpload
  // -------------------------------------------------------------------------
  describe('generatePresignedUrlForDirectUpload', () => {
    it('should throw BadRequestError when documentPath is undefined', async () => {
      const mockAdapter = { generatePresignedUrlForDirectUpload: sinon.stub() }
      try {
        await generatePresignedUrlForDirectUpload(mockAdapter as any, undefined)
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(BadRequestError)
      }
    })

    it('should return URL on success', async () => {
      const mockAdapter = {
        generatePresignedUrlForDirectUpload: sinon.stub().resolves({
          statusCode: 200,
          data: { url: 'https://presigned.url' },
        }),
      }
      const result = await generatePresignedUrlForDirectUpload(mockAdapter as any, 'path/file.pdf')
      expect(result).to.equal('https://presigned.url')
    })

    it('should throw InternalServerError when response status is not 200', async () => {
      const mockAdapter = {
        generatePresignedUrlForDirectUpload: sinon.stub().resolves({
          statusCode: 500,
          data: { url: null },
          msg: 'error',
        }),
      }
      try {
        await generatePresignedUrlForDirectUpload(mockAdapter as any, 'path/file.pdf')
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(InternalServerError)
      }
    })
  })

  // -------------------------------------------------------------------------
  // serveFileFromLocalStorage
  // -------------------------------------------------------------------------
  describe('serveFileFromLocalStorage', () => {
    it('should throw NotFoundError when local path is missing', () => {
      const doc = { local: {} } as any
      const res = {} as any

      try {
        serveFileFromLocalStorage(doc, res)
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(NotFoundError)
      }
    })

    it('should throw NotFoundError when local is undefined', () => {
      const doc = { local: undefined } as any
      const res = {} as any

      try {
        serveFileFromLocalStorage(doc, res)
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(NotFoundError)
      }
    })

    // Only a path that is not there is a missing file (404, which the reader takes as "the document is gone").
    // Any other failure to open it is the disk failing us: a 500, never a 404.
    const openFailure = (code: string): unknown => {
      sinon.stub(fs, 'openSync').throws(Object.assign(new Error(`${code}: /srv/secret/path`), { code }))
      const doc = { local: { localPath: 'file:///srv/secret/path.pdf' }, documentName: 'doc', extension: '.pdf' } as any
      try {
        serveFileFromLocalStorage(doc, {} as any)
      } catch (error) {
        return error
      }
      return expect.fail('Should have thrown')
    }

    for (const code of ['ENOENT', 'ENOTDIR']) {
      it(`a file open that fails with ${code} is a 404 whose cause is the OS code`, () => {
        const error = openFailure(code) as NotFoundError
        expect(error).to.be.instanceOf(NotFoundError)
        expect(error.statusCode).to.equal(404)
        expect((error as { cause?: unknown }).cause).to.deep.equal({ code })
      })
    }

    for (const code of ['EACCES', 'EPERM', 'EMFILE', 'ENFILE', 'EIO', 'ELOOP', 'EBUSY']) {
      it(`a file open that fails with ${code} is a 500, not a 404, with no path in its message`, () => {
        const error = openFailure(code) as InternalServerError
        expect(error).to.be.instanceOf(InternalServerError)
        expect(error).to.not.be.instanceOf(NotFoundError)
        expect(error.statusCode).to.equal(500)
        expect((error as { cause?: unknown }).cause).to.deep.equal({ code })
        expect(error.message).to.not.contain('/srv/secret')
      })
    }

    it('a file open that fails with no OS code is a 500', () => {
      sinon.stub(fs, 'openSync').throws(new Error('no code'))
      const doc = { local: { localPath: '/srv/x.pdf' }, documentName: 'doc', extension: '.pdf' } as any
      expect(() => serveFileFromLocalStorage(doc, {} as any)).to.throw(InternalServerError)
    })
  })

  // -------------------------------------------------------------------------
  // createPlaceholderDocument
  // -------------------------------------------------------------------------
  describe('createPlaceholderDocument', () => {
    it('should create document and return it', async () => {
      const savedDoc = { _id: 'doc-1', documentName: 'test' }
      const createStub = sinon.stub(DocumentModel, 'create').resolves(savedDoc as any)
      const next = sinon.stub()

      const req = {
        user: { orgId: '507f1f77bcf86cd799439011', userId: '507f1f77bcf86cd799439012' },
        body: { documentName: 'test' },
      } as any

      const result = await createPlaceholderDocument(req, next, 1000, 'pdf', 'test.pdf')
      expect(result).to.exist
      expect(result!.document).to.deep.equal(savedDoc)
      expect(createStub.calledOnce).to.be.true
      expect(createStub.firstCall.args[0]!.documentPath).to.equal('507f1f77bcf86cd799439011/PipesHub')
    })

    it('should prefix org and PipesHub when documentPath is provided', async () => {
      const savedDoc = { _id: 'doc-2', documentName: 'test' }
      const createStub = sinon.stub(DocumentModel, 'create').resolves(savedDoc as any)
      const next = sinon.stub()

      const req = {
        user: { orgId: '507f1f77bcf86cd799439011', userId: '507f1f77bcf86cd799439012' },
        body: { documentName: 'test', documentPath: 'folderA' },
      } as any

      const result = await createPlaceholderDocument(req, next, 1000, 'pdf', 'test.pdf')
      expect(result).to.exist
      expect(result!.document).to.deep.equal(savedDoc)
      expect(createStub.calledOnce).to.be.true
      expect(createStub.firstCall.args[0]!.documentPath).to.equal('507f1f77bcf86cd799439011/PipesHub/folderA')
    })

    it('should persist the normalized (dot-prefixed) extension', async () => {
      const savedDoc = { _id: 'doc-3', documentName: 'test' }
      const createStub = sinon.stub(DocumentModel, 'create').resolves(savedDoc as any)
      const next = sinon.stub()

      const req = {
        user: { orgId: '507f1f77bcf86cd799439011', userId: '507f1f77bcf86cd799439012' },
        body: { documentName: 'test' },
      } as any

      // Pass the bare extension (no dot) - it must be stored normalized as ".pdf"
      await createPlaceholderDocument(req, next, 1000, 'pdf', 'test.pdf')
      expect(createStub.firstCall.args[0]!.extension).to.equal('.pdf')
    })

    it('should call next on validation error', async () => {
      const next = sinon.stub()
      const req = {
        user: { orgId: '507f1f77bcf86cd799439011', userId: '507f1f77bcf86cd799439012' },
        body: { documentName: 'test' },
      } as any

      try {
        await createPlaceholderDocument(req, next, 1000, 'xyz_invalid_ext', 'test.xyz')
      } catch {
        // expected
      }
      expect(next.calledOnce).to.be.true
    })
  })

  // -------------------------------------------------------------------------
  // normalizeExtension (added in Review Fixes)
  // -------------------------------------------------------------------------
  describe('normalizeExtension', () => {
    it('should prepend a dot if missing', () => {
      expect(normalizeExtension('pdf')).to.equal('.pdf')
    })

    it('should keep the dot if already present', () => {
      expect(normalizeExtension('.pdf')).to.equal('.pdf')
    })

    it('should return empty string for empty input', () => {
      expect(normalizeExtension('')).to.equal('')
    })

    it('should return empty string for undefined-like falsy', () => {
      // Callers often pass (doc.extension ?? '') - that should round-trip to ''
      expect(normalizeExtension(undefined as any)).to.equal('')
      expect(normalizeExtension(null as any)).to.equal('')
    })

    it('should not lowercase the extension', () => {
      // Normalization is purely about the leading dot, not case
      expect(normalizeExtension('PDF')).to.equal('.PDF')
      expect(normalizeExtension('.PDF')).to.equal('.PDF')
    })
  })

  // -------------------------------------------------------------------------
  // getFullDocumentPath (added in Review Fixes)
  // -------------------------------------------------------------------------
  describe('getFullDocumentPath', () => {
    it('should return orgId/PipesHub when no documentPath', () => {
      expect(getFullDocumentPath('org1')).to.equal('org1/PipesHub')
      expect(getFullDocumentPath('org1', undefined)).to.equal('org1/PipesHub')
    })

    it('should return orgId/PipesHub when documentPath is empty string (falsy)', () => {
      // Empty string is falsy, so the helper should fall back to the no-path case
      expect(getFullDocumentPath('org1', '')).to.equal('org1/PipesHub')
    })

    it('should prefix documentPath with orgId/PipesHub when provided', () => {
      expect(getFullDocumentPath('org1', 'Finance')).to.equal('org1/PipesHub/Finance')
      expect(getFullDocumentPath('org1', 'a/b/c')).to.equal('org1/PipesHub/a/b/c')
    })
  })

  // -------------------------------------------------------------------------
  // getVersionFilePath (added in Review Fixes)
  // -------------------------------------------------------------------------
  describe('getVersionFilePath', () => {
    it('should return versioned snapshot path with dot-prefixed extension', () => {
      expect(getVersionFilePath('org1/PipesHub/doc1', 3, '.pdf')).to.equal(
        'org1/PipesHub/doc1/versions/v3.pdf',
      )
    })

    it('should normalize extension without leading dot', () => {
      expect(getVersionFilePath('root', 0, 'pdf')).to.equal('root/versions/v0.pdf')
    })

    it('should support version 0', () => {
      expect(getVersionFilePath('root', 0, '.docx')).to.equal('root/versions/v0.docx')
    })

    it('should tolerate empty extension', () => {
      expect(getVersionFilePath('root', 2, '')).to.equal('root/versions/v2')
    })
  })

  // -------------------------------------------------------------------------
  // getCurrentFilePath (added in Review Fixes)
  // -------------------------------------------------------------------------
  describe('getCurrentFilePath', () => {
    it('should include /current/ segment for versioned files', () => {
      expect(getCurrentFilePath('root', 'report', '.pdf', true)).to.equal(
        'root/current/report.pdf',
      )
    })

    it('should omit /current/ for non-versioned files', () => {
      expect(getCurrentFilePath('root', 'report', '.pdf', false)).to.equal(
        'root/report.pdf',
      )
    })

    it('should normalize extension without leading dot', () => {
      expect(getCurrentFilePath('root', 'report', 'pdf', true)).to.equal(
        'root/current/report.pdf',
      )
      expect(getCurrentFilePath('root', 'report', 'pdf', false)).to.equal(
        'root/report.pdf',
      )
    })

    it('should handle empty extension', () => {
      expect(getCurrentFilePath('root', 'README', '', false)).to.equal(
        'root/README',
      )
    })

    it('keeps a long name whole: object stores take it, and old keys must still resolve', () => {
      const name = 'a'.repeat(400)
      expect(getCurrentFilePath('root', name, '.pdf', true)).to.equal(`root/current/${name}.pdf`)
    })
  })

  // -------------------------------------------------------------------------
  // getDocumentRootPath (added in Review Fixes)
  // -------------------------------------------------------------------------
  describe('getDocumentRootPath', () => {
    it('should use fullDocumentPath directly when provided', () => {
      // This is the shape the controller uses on update/rollback paths:
      // the document already carries the stored 'orgId/PipesHub/...' path
      expect(
        getDocumentRootPath('ignoredOrg', 'doc1', '', 'orgA/PipesHub/Finance'),
      ).to.equal('orgA/PipesHub/Finance/doc1')
    })

    it('should build path from orgId and documentPath when no fullDocumentPath', () => {
      expect(getDocumentRootPath('org1', 'doc1', 'Finance')).to.equal(
        'org1/PipesHub/Finance/doc1',
      )
    })

    it('should build path from orgId alone when no documentPath', () => {
      expect(getDocumentRootPath('org1', 'doc1')).to.equal('org1/PipesHub/doc1')
    })

    it('should prefer fullDocumentPath over orgId/documentPath when both are given', () => {
      // fullDocumentPath wins - mirrors how uploadNextVersionDocument passes
      // the already-stored path to avoid re-prefixing
      expect(
        getDocumentRootPath('org1', 'doc1', 'ignored', 'orgA/PipesHub'),
      ).to.equal('orgA/PipesHub/doc1')
    })
  })
})

describe('storage/utils/utils - additional coverage', () => {
  afterEach(() => {
    sinon.restore()
  })

  describe('serveFileFromLocalStorage - file:// URL paths', () => {
    it('should handle direct file path (no file:// prefix)', () => {
      const doc = {
        local: { localPath: '/nonexistent/path/file.pdf' },
        documentName: 'test',
        extension: '.pdf',
      } as any

      const res = {
        setHeader: sinon.stub(),
        status: sinon.stub().returnsThis(),
        json: sinon.stub(),
      } as any

      try {
        serveFileFromLocalStorage(doc, res)
      } catch (error) {
        // Should throw NotFoundError because file doesn't exist
        expect(error).to.be.instanceOf(NotFoundError)
      }
    })

    it('should handle file:// URL on Unix-like systems', () => {
      const doc = {
        local: { localPath: 'file:///nonexistent/path/file.pdf' },
        documentName: 'test',
        extension: '.pdf',
      } as any

      const res = {
        setHeader: sinon.stub(),
        status: sinon.stub().returnsThis(),
        json: sinon.stub(),
      } as any

      try {
        serveFileFromLocalStorage(doc, res)
      } catch (error) {
        expect(error).to.be.instanceOf(NotFoundError)
      }
    })

    it('should handle file:// URL with encoded characters', () => {
      const doc = {
        local: { localPath: 'file:///nonexistent/path/file%20name.pdf' },
        documentName: 'test',
        extension: '.pdf',
      } as any

      const res = {
        setHeader: sinon.stub(),
        status: sinon.stub().returnsThis(),
        json: sinon.stub(),
      } as any

      try {
        serveFileFromLocalStorage(doc, res)
      } catch (error) {
        expect(error).to.be.instanceOf(NotFoundError)
      }
    })

    it('should throw NotFoundError when local property is null', () => {
      const doc = { local: null } as any
      try {
        serveFileFromLocalStorage(doc, {} as any)
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(NotFoundError)
      }
    })

    it('should throw NotFoundError when localPath is empty string', () => {
      const doc = { local: { localPath: '' } } as any
      try {
        serveFileFromLocalStorage(doc, {} as any)
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(NotFoundError)
      }
    })
  })

  describe('getDocumentInfo - additional paths', () => {
    it('should handle invalid ObjectId for documentId', async () => {
      const next = sinon.stub()
      const req = {
        params: { documentId: 'invalid-id' },
        user: { orgId: '507f1f77bcf86cd799439011' },
      } as any

      try {
        await getDocumentInfo(req, next)
      } catch {
        // expected
      }
      expect(next.calledOnce).to.be.true
    })

    it('should extract orgId from tokenPayload when user is not present', async () => {
      const next = sinon.stub()
      const mockDoc = { _id: 'doc-1', documentName: 'test' }
      sinon.stub(DocumentModel, 'findOne').resolves(mockDoc as any)

      const req = {
        params: { documentId: '507f1f77bcf86cd799439011' },
        tokenPayload: { orgId: '507f1f77bcf86cd799439012' },
      } as any

      const result = await getDocumentInfo(req, next)
      expect(result).to.exist
    })
  })

  describe('createPlaceholderDocument - additional paths', () => {
    it('should handle request with no userId (service request)', async () => {
      const savedDoc = { _id: 'doc-1', documentName: 'test' }
      sinon.stub(DocumentModel, 'create').resolves(savedDoc as any)
      const next = sinon.stub()

      const req = {
        tokenPayload: { orgId: '507f1f77bcf86cd799439011' },
        body: { documentName: 'test' },
      } as any

      const result = await createPlaceholderDocument(req, next, 1000, 'pdf', 'test.pdf')
      expect(result).to.exist
    })

    it('should use originalname for error messages when documentName is undefined', async () => {
      const next = sinon.stub()
      const req = {
        user: { orgId: '507f1f77bcf86cd799439011' },
        body: {},
      } as any

      try {
        await createPlaceholderDocument(req, next, 1000, 'xyz_invalid', 'uploaded.xyz_invalid')
      } catch {
        // expected
      }
      expect(next.calledOnce).to.be.true
    })

    it('should use "the file" as fallback when no originalname or documentName', async () => {
      const next = sinon.stub()
      const req = {
        user: { orgId: '507f1f77bcf86cd799439011' },
        body: {},
      } as any

      try {
        await createPlaceholderDocument(req, next, 1000, 'xyz_invalid')
      } catch {
        // expected
      }
      expect(next.calledOnce).to.be.true
    })

    it('should throw when document name contains forward slash', async () => {
      const next = sinon.stub()
      const req = {
        user: { orgId: '507f1f77bcf86cd799439011' },
        body: { documentName: 'path/name' },
      } as any

      try {
        await createPlaceholderDocument(req, next, 1000, 'pdf', 'test.pdf')
      } catch {
        // expected
      }
      expect(next.calledOnce).to.be.true
    })
  })

  describe('generatePresignedUrlForDirectUpload - additional paths', () => {
    it('should throw BadRequestError when documentPath is empty string', async () => {
      const mockAdapter = { generatePresignedUrlForDirectUpload: sinon.stub() }
      try {
        await generatePresignedUrlForDirectUpload(mockAdapter as any, '')
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(BadRequestError)
      }
    })
  })

  describe('artifact set paths', () => {
    it('roots a revision at record-revisions/{vrid}/{rev} in the org', () => {
      expect(getArtifactSetFolder('org1', 'vr-1')).to.equal('org1/PipesHub/record-revisions/vr-1')
      expect(getArtifactSetRoot('org1', 'vr-1', '0123abcd')).to.equal('org1/PipesHub/record-revisions/vr-1/0123abcd')
    })

    it('keeps revisions out of every records/ path, where a flat record move would reach them', () => {
      const root = getArtifactSetRoot('org1', 'vr-1', '0123abcd')
      for (const recordPath of ['records', 'records/vr-1', 'records/vr-1/0123abcd']) {
        expect(root.startsWith(`${getFullDocumentPath('org1', recordPath)}/`), recordPath).to.be.false
        expect(root, recordPath).to.not.equal(getFullDocumentPath('org1', recordPath))
      }
    })
  })

  describe('serveFileFromLocalStorage - a stream that fails', () => {
    /** Streams a temp file, fails its stream with `error`, and returns the records and the temp folder. */
    const failStream = (error: Error): { records: Record<string, any>[]; dir: string } => {
      const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'n5d-stream-'))
      const file = path.join(dir, 'Q3-board-minutes.pdf')
      fs.writeFileSync(file, 'abc')
      const res: any = Object.assign(new PassThrough(), { setHeader: () => undefined, headersSent: true })
      let source: NodeJS.EventEmitter | undefined
      res.on('pipe', (s: NodeJS.EventEmitter) => { source = s })
      const records = captureLogRecords()
      try {
        serveFileFromLocalStorage({ documentName: 'Q3-board-minutes', extension: '.pdf', local: { localPath: `file://${file}` } } as any, res)
        source!.emit('error', error)
        return { records, dir }
      } finally {
        res.destroy()
        fs.rmSync(dir, { recursive: true, force: true })
      }
    }
    const levelsOf = (records: Record<string, any>[]) =>
      records.filter((r) => r.message === 'Streaming a local file failed').map((r) => r.level)

    it('is one line at its class level (our read failed: ERROR), with no path and no document name', () => {
      const { records, dir } = failStream(Object.assign(new Error('EIO: i/o error, read'), { code: 'EIO' }))

      expect(levelsOf(records)).to.deep.equal(['error'])
      expect(JSON.stringify(records)).to.not.contain('Q3-board-minutes')
      expect(JSON.stringify(records)).to.not.contain(dir)
    })

    it('is INFO when the read was cancelled, not ERROR', () => {
      const { records } = failStream(Object.assign(new Error('The operation was aborted'), { name: 'AbortError' }))

      expect(levelsOf(records)).to.deep.equal(['info'])
    })
  })
})

describe('serveFileFromLocalStorage - a stored .json file (QAFIX3 bug 5)', () => {
  // The Python reader (`blob_staging.fetch_blob_bytes`) tells this file stream from the cloud `{signedUrl}`
  // envelope by `Content-Disposition: attachment`: a stored .json file is `application/json` too.
  it('sends the file itself as an attachment, never as a bare JSON body', async () => {
    const os = await import('os')
    const path = await import('path')
    const { PassThrough } = await import('stream')
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'qafix3-'))
    const file = path.join(dir, 'receipt.json')
    fs.writeFileSync(file, '{"state":"started"}')
    const headers: Record<string, string> = {}
    const res = Object.assign(new PassThrough(), {
      setHeader: (name: string, value: string) => {
        headers[name] = value
      },
      headersSent: false,
    }) as any
    const chunks: Buffer[] = []
    res.on('data', (chunk: Buffer) => chunks.push(chunk))
    const ended = new Promise((resolve) => res.on('end', resolve))
    try {
      serveFileFromLocalStorage(
        { local: { localPath: file }, documentName: 'receipt', extension: '.json' } as any,
        res,
      )
      await ended
    } finally {
      fs.rmSync(dir, { recursive: true, force: true })
    }
    expect(headers['Content-Type']).to.equal('application/json')
    expect(headers['Content-Disposition']).to.match(/^attachment;/)
    expect(Buffer.concat(chunks).toString()).to.equal('{"state":"started"}')
  })
})
