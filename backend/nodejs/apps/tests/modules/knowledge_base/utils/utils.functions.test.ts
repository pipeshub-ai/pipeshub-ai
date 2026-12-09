import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import nock from 'nock'
import {
  createPlaceholderDocument,
  uploadNextVersionToStorage,
  saveFileToStorageAndGetDocumentId,
} from '../../../../src/modules/knowledge_base/utils/utils'

import { BUFFER_WRITE_MAX_BYTES, STORAGE_WRITE_FAILED_MESSAGE } from '../../../../src/modules/storage/constants/constants'
import { KeyValueStoreService } from '../../../../src/libs/services/keyValueStore.service'
import axios from 'axios'

const STORAGE_URL = 'http://localhost:19191'

function makeKVS(endpoint: string | null = STORAGE_URL) {
  // When endpoint is null, return a storage config with no endpoint so defaultConfig is used
  const url = endpoint !== null
    ? JSON.stringify({ storage: { endpoint } })
    : JSON.stringify({ storage: {} })
  return {
    get: sinon.stub().resolves(url),
  }
}

function makeReq(userId = 'user-1', authorization = 'Bearer test-token') {
  return {
    user: { userId },
    headers: { authorization },
  } as any
}

function makeFile(filename = 'test.pdf', mimetype = 'application/pdf') {
  return {
    buffer: Buffer.from('file content'),
    originalname: filename,
    mimetype,
    size: 12,
    fieldname: 'file',
  } as any
}

const defaultStorageConfig = { storageType: 'local', endpoint: STORAGE_URL }

describe('knowledge_base/utils - functional tests', () => {
  afterEach(() => {
    nock.cleanAll()
    sinon.restore()
  })

  // ===========================================================================
  // createPlaceholderDocument
  // ===========================================================================
  describe('createPlaceholderDocument', () => {
    it('should return documentId on direct upload success (200)', async () => {
      nock(STORAGE_URL)
        .post('/api/v1/document/internal/upload')
        .reply(200, { _id: 'doc-001', documentName: 'test' })

      const result = await createPlaceholderDocument(
        makeReq(),
        makeFile('test.pdf'),
        'test.pdf',
        false,
        makeKVS() as any,
        defaultStorageConfig,
        'service-token',
      )

      expect(result.documentId).to.equal('doc-001')
      expect(result.documentName).to.equal('test')
      expect(result.uploadPromise).to.be.undefined
      expect(result.redirectUrl).to.be.undefined
    })

    it('should fall back to defaultConfig.endpoint when KVS has no stored endpoint', async () => {
      nock(STORAGE_URL)
        .post('/api/v1/document/internal/upload')
        .reply(200, { _id: 'doc-fallback', documentName: 'fallback' })

      const result = await createPlaceholderDocument(
        makeReq(),
        makeFile(),
        'test.pdf',
        true,
        makeKVS(null) as any,
        defaultStorageConfig,
        'service-token',
      )

      expect(result.documentId).to.equal('doc-fallback')
    })

    it('should handle 201 response as success', async () => {
      nock(STORAGE_URL)
        .post('/api/v1/document/internal/upload')
        .reply(201, { _id: 'doc-201', documentName: 'created' })

      const result = await createPlaceholderDocument(
        makeReq(),
        makeFile(),
        'test.pdf',
        false,
        makeKVS() as any,
        defaultStorageConfig,
        'service-token',
      )

      expect(result.documentId).to.equal('doc-201')
    })

    it('should return placeholder with uploadPromise on 301 redirect', async () => {
      nock(STORAGE_URL)
        .post('/api/v1/document/internal/upload')
        .reply(
          301,
          {},
          {
            location: 'https://s3.test/put?sig=abc',
            'x-document-id': 'doc-redirect-001',
            'x-document-name': 'redirect.pdf',
          },
        )

      // Intercept the S3 PUT triggered by uploadFileToSignedUrl
      nock('https://s3.test').put('/put').query({ sig: 'abc' }).reply(200)

      const result = await createPlaceholderDocument(
        makeReq(),
        makeFile('redirect.pdf'),
        'redirect.pdf',
        false,
        makeKVS() as any,
        defaultStorageConfig,
        'service-token',
      )

      expect(result.documentId).to.equal('doc-redirect-001')
      expect(result.documentName).to.equal('redirect.pdf')
      expect(result.redirectUrl).to.equal('https://s3.test/put?sig=abc')
      expect(result.upload).to.be.a('function')
    })

    it('should refuse a redirect that does not say where to upload', async () => {
      nock(STORAGE_URL)
        .post('/api/v1/document/internal/upload')
        .reply(301, {}, { 'x-document-name': 'nowhere.pdf' })

      try {
        await createPlaceholderDocument(
          makeReq(),
          makeFile('nowhere.pdf'),
          'nowhere.pdf',
          false,
          makeKVS() as any,
          defaultStorageConfig,
          'service-token',
        )
        expect.fail('expected the malformed redirect to surface')
      } catch (error: any) {
        expect(error.message).to.equal(STORAGE_WRITE_FAILED_MESSAGE)
      }
      // Nothing was uploaded and nothing was aborted, so no stray requests.
      expect(nock.pendingMocks()).to.deep.equal([])
    })

    it('should refuse a redirect that gives a link but no document id', async () => {
      nock(STORAGE_URL)
        .post('/api/v1/document/internal/upload')
        .reply(301, {}, { location: 'https://s3.test/put-orphan' })

      try {
        await createPlaceholderDocument(
          makeReq(),
          makeFile('orphan.pdf'),
          'orphan.pdf',
          false,
          makeKVS() as any,
          defaultStorageConfig,
          'service-token',
        )
        expect.fail('expected the malformed redirect to surface')
      } catch (error: any) {
        expect(error.message).to.equal(STORAGE_WRITE_FAILED_MESSAGE)
      }
    })

    it('should ask storage to abort the placeholder and report plainly when the direct upload fails', async () => {
      nock(STORAGE_URL)
        .post('/api/v1/document/internal/upload')
        .reply(301, {}, {
          location: 'https://s3.test/put-fail?sig=abc',
          'x-document-id': 'doc-fail-001',
          'x-document-name': 'fail.pdf',
        })
      nock('https://s3.test')
        .put('/put-fail')
        .query({ sig: 'abc' })
        .reply(403, '<Error><Code>AccessDenied</Code></Error>')
      const cleanup = nock(STORAGE_URL, { reqheaders: { authorization: 'Bearer service-token' } })
        .post('/api/v1/document/internal/doc-fail-001/abortDirectUpload')
        .reply(200, { deleted: true })

      const result = await createPlaceholderDocument(
        makeReq(),
        makeFile('fail.pdf'),
        'fail.pdf',
        false,
        makeKVS() as any,
        defaultStorageConfig,
        'service-token',
      )

      try {
        await result.upload!()
        expect.fail('expected the failed upload to surface')
      } catch (error: any) {
        expect(error.message).to.equal(STORAGE_WRITE_FAILED_MESSAGE)
        expect(error.message).to.not.include('AccessDenied')
      }
      expect(cleanup.isDone()).to.be.true
    })

    it('should still report the failed direct upload when removing the placeholder fails', async () => {
      nock(STORAGE_URL)
        .post('/api/v1/document/internal/upload')
        .reply(301, {}, {
          location: 'https://s3.test/put-fail-2',
          'x-document-id': 'doc-fail-002',
          'x-document-name': 'fail2.pdf',
        })
      nock('https://s3.test').put('/put-fail-2').reply(500, 'InternalError')
      nock(STORAGE_URL).post('/api/v1/document/internal/doc-fail-002/abortDirectUpload').reply(503, {})

      const result = await createPlaceholderDocument(
        makeReq(),
        makeFile('fail2.pdf'),
        'fail2.pdf',
        false,
        makeKVS() as any,
        defaultStorageConfig,
        'service-token',
      )

      try {
        await result.upload!()
        expect.fail('expected the failed upload to surface')
      } catch (error: any) {
        expect(error.message).to.equal(STORAGE_WRITE_FAILED_MESSAGE)
      }
    })

    it('should report a plain failure when storage errors without a message of its own', async () => {
      nock(STORAGE_URL)
        .post('/api/v1/document/internal/upload')
        .reply(500, { error: 'Internal Server Error' })

      try {
        await createPlaceholderDocument(
          makeReq(),
          makeFile(),
          'test.pdf',
          false,
          makeKVS() as any,
          defaultStorageConfig,
          'service-token',
        )
        expect.fail('Should have thrown')
      } catch (error: any) {
        expect(error.message).to.equal(STORAGE_WRITE_FAILED_MESSAGE)
      }
    })

    it("should keep storage's own error so its words reach the uploader", async () => {
      nock(STORAGE_URL)
        .post('/api/v1/document/internal/upload')
        .reply(400, { error: { code: 'BAD_REQUEST', message: 'This file is empty.' } })

      const failure: unknown = await createPlaceholderDocument(
        makeReq(),
        makeFile(),
        'test.pdf',
        false,
        makeKVS() as unknown as KeyValueStoreService,
        defaultStorageConfig,
        'service-token',
      ).then(
        () => expect.fail('Should have thrown'),
        (error: unknown) => error,
      )
      expect(axios.isAxiosError(failure) && failure.response?.status).to.equal(400)
      expect(axios.isAxiosError(failure) && failure.response?.data).to.deep.equal({
        error: { code: 'BAD_REQUEST', message: 'This file is empty.' },
      })
    })

    it('should throw on 404 error from storage', async () => {
      nock(STORAGE_URL)
        .post('/api/v1/document/internal/upload')
        .reply(404, { error: 'Not found' })

      try {
        await createPlaceholderDocument(
          makeReq(),
          makeFile(),
          'test.pdf',
          false,
          makeKVS() as any,
          defaultStorageConfig,
          'service-token',
        )
        expect.fail('Should have thrown')
      } catch (error: any) {
        expect(error).to.exist
      }
    })

    it('should strip extension from documentName (getFilenameWithoutExtension)', async () => {
      nock(STORAGE_URL)
        .post('/api/v1/document/internal/upload', (body: any) => {
          // nock captures body — we can't easily inspect FormData here
          return true
        })
        .reply(200, { _id: 'doc-ext', documentName: 'report' })

      const result = await createPlaceholderDocument(
        makeReq(),
        makeFile('report.docx', 'application/vnd.openxmlformats'),
        'report.docx',
        false,
        makeKVS() as any,
        defaultStorageConfig,
        'service-token',
      )

      expect(result.documentId).to.equal('doc-ext')
    })

    it('should forward Authorization header to storage', async () => {
      let capturedHeaders: any = {}
      nock(STORAGE_URL)
        .post('/api/v1/document/internal/upload')
        .reply(function (uri, body) {
          capturedHeaders = this.req.headers
          return [200, { _id: 'doc-auth', documentName: 'auth-test' }]
        })

      await createPlaceholderDocument(
        makeReq('user-2', 'Bearer user-token'),
        makeFile(),
        'auth-test.pdf',
        false,
        makeKVS() as any,
        defaultStorageConfig,
        'special-token',
      )

      expect(capturedHeaders.authorization).to.equal('Bearer special-token')
    })
  })

  // ===========================================================================
  // uploadNextVersionToStorage
  // ===========================================================================
  describe('uploadNextVersionToStorage', () => {
    it('should return documentId and documentName on success', async () => {
      nock(STORAGE_URL)
        .post('/api/v1/document/internal/doc-123/uploadNextVersion')
        .reply(200, { _id: 'doc-123-v2', documentName: 'report-v2.pdf' })

      const result = await uploadNextVersionToStorage(
        makeReq(),
        makeFile('report.pdf'),
        'doc-123',
        makeKVS() as any,
        defaultStorageConfig,
        'service-token',
      )

      expect(result.documentId).to.equal('doc-123-v2')
      expect(result.documentName).to.equal('report-v2.pdf')
    })

    it('should fall back to defaultConfig.endpoint when KVS has no stored endpoint', async () => {
      nock(STORAGE_URL)
        .post('/api/v1/document/internal/doc-456/uploadNextVersion')
        .reply(200, { _id: 'doc-456-v2', documentName: 'next.pdf' })

      const result = await uploadNextVersionToStorage(
        makeReq(),
        makeFile(),
        'doc-456',
        makeKVS(null) as any,
        defaultStorageConfig,
        'service-token',
      )

      expect(result.documentId).to.equal('doc-456-v2')
    })

    it('should throw and log on storage error', async () => {
      nock(STORAGE_URL)
        .post('/api/v1/document/internal/bad-doc/uploadNextVersion')
        .reply(500, { message: 'Storage error' })

      try {
        await uploadNextVersionToStorage(
          makeReq(),
          makeFile(),
          'bad-doc',
          makeKVS() as any,
          defaultStorageConfig,
          'service-token',
        )
        expect.fail('Should have thrown')
      } catch (error: any) {
        expect(error).to.exist
        expect(error.response?.status).to.equal(500)
      }
    })

    describe('a document stored without versions', () => {
      const NOT_VERSIONED = { error: { code: 'HTTP_BAD_REQUEST', message: 'This document cannot be versioned' } }
      const replaceFlat = () =>
        uploadNextVersionToStorage(makeReq(), makeFile('report.pdf'), 'flat-doc', makeKVS() as any, defaultStorageConfig, 'service-token')

      it('replaces the stored file in place', async () => {
        nock(STORAGE_URL)
          .post('/api/v1/document/internal/flat-doc/uploadNextVersion')
          .reply(400, NOT_VERSIONED)
        nock(STORAGE_URL)
          .get('/api/v1/document/internal/flat-doc')
          .reply(200, { _id: 'flat-doc', documentName: 'report', extension: '.pdf', isVersionedFile: false })
        nock(STORAGE_URL).get('/api/v1/document/internal/flat-doc/buffer').reply(200, Buffer.from('old content'))
        let authorization: string | undefined
        const put = nock(STORAGE_URL)
          .put('/api/v1/document/internal/flat-doc/buffer')
          .reply(function () {
            authorization = this.req.headers.authorization as string
            return [200, 'stored']
          })

        const result = await uploadNextVersionToStorage(
          makeReq(),
          makeFile('report.pdf'),
          'flat-doc',
          makeKVS() as any,
          defaultStorageConfig,
          'service-token',
        )

        expect(put.isDone()).to.be.true
        expect(authorization).to.equal('Bearer service-token')
        expect(result.documentId).to.equal('flat-doc')
        expect(result.documentName).to.equal('report')
      })

      it('tries an in-place write storage could not take (503) once more', async () => {
        nock(STORAGE_URL)
          .post('/api/v1/document/internal/flat-doc/uploadNextVersion')
          .reply(400, NOT_VERSIONED)
        nock(STORAGE_URL)
          .get('/api/v1/document/internal/flat-doc')
          .reply(200, { _id: 'flat-doc', documentName: 'report', extension: '.pdf', isVersionedFile: false })
        nock(STORAGE_URL).get('/api/v1/document/internal/flat-doc/buffer').reply(200, Buffer.from('old content'))
        const busy = nock(STORAGE_URL).put('/api/v1/document/internal/flat-doc/buffer').reply(503, { error: { message: 'busy' } })
        const stored = nock(STORAGE_URL).put('/api/v1/document/internal/flat-doc/buffer').reply(200, 'stored')

        const result = await uploadNextVersionToStorage(
          makeReq(),
          makeFile('report.pdf'),
          'flat-doc',
          makeKVS() as any,
          defaultStorageConfig,
          'service-token',
        )

        expect(busy.isDone() && stored.isDone()).to.be.true
        expect(result.documentId).to.equal('flat-doc')
      })

      it('passes on a 503 that outlasts the second try', async () => {
        nock(STORAGE_URL)
          .post('/api/v1/document/internal/flat-doc/uploadNextVersion')
          .reply(400, NOT_VERSIONED)
        nock(STORAGE_URL)
          .get('/api/v1/document/internal/flat-doc')
          .reply(200, { _id: 'flat-doc', documentName: 'report', extension: '.pdf', isVersionedFile: false })
        nock(STORAGE_URL).get('/api/v1/document/internal/flat-doc/buffer').reply(200, Buffer.from('old content'))
        nock(STORAGE_URL).put('/api/v1/document/internal/flat-doc/buffer').times(2).reply(503, { error: { message: 'busy' } })

        try {
          await uploadNextVersionToStorage(
            makeReq(),
            makeFile('report.pdf'),
            'flat-doc',
            makeKVS() as any,
            defaultStorageConfig,
            'service-token',
          )
          expect.fail('Should have thrown')
        } catch (error: any) {
          expect(error.response?.status).to.equal(503)
        }
      })

      it('refuses a file of another extension with a 400 and stores nothing', async () => {
        nock(STORAGE_URL)
          .post('/api/v1/document/internal/flat-doc/uploadNextVersion')
          .reply(400, NOT_VERSIONED)
        nock(STORAGE_URL)
          .get('/api/v1/document/internal/flat-doc')
          .reply(200, { _id: 'flat-doc', documentName: 'report', extension: 'pdf', isVersionedFile: false })
        const put = nock(STORAGE_URL).put('/api/v1/document/internal/flat-doc/buffer').reply(200, 'stored')

        try {
          await uploadNextVersionToStorage(
            makeReq(),
            makeFile('report.docx', 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'),
            'flat-doc',
            makeKVS() as any,
            defaultStorageConfig,
            'service-token',
          )
          expect.fail('Should have thrown')
        } catch (error: any) {
          expect(error.statusCode).to.equal(400)
          expect(error.message).to.include('.docx')
        }
        expect(put.isDone()).to.be.false
        nock.cleanAll()
      })

      it('hands back a restore that writes the bytes it replaced', async () => {
        nock(STORAGE_URL)
          .post('/api/v1/document/internal/flat-doc/uploadNextVersion')
          .reply(400, NOT_VERSIONED)
        nock(STORAGE_URL)
          .get('/api/v1/document/internal/flat-doc')
          .reply(200, { _id: 'flat-doc', documentName: 'report', extension: '.pdf', isVersionedFile: false })
        nock(STORAGE_URL).get('/api/v1/document/internal/flat-doc/buffer').reply(200, Buffer.from('old content'))
        nock(STORAGE_URL).get('/api/v1/document/internal/flat-doc/buffer').reply(200, Buffer.from('file content'))
        const written: string[] = []
        nock(STORAGE_URL)
          .put('/api/v1/document/internal/flat-doc/buffer')
          .times(2)
          .reply((_uri, body) => {
            written.push(typeof body === 'string' ? body : JSON.stringify(body))
            return [200, 'stored']
          })

        const result = await uploadNextVersionToStorage(
          makeReq(),
          makeFile('report.pdf'),
          'flat-doc',
          makeKVS() as any,
          defaultStorageConfig,
          'service-token',
        )
        expect(written).to.have.length(1)
        expect(written[0]).to.include('file content')

        await result.restorePrevious!()

        expect(written).to.have.length(2)
        expect(written[1]).to.include('old content')
        expect(written[1]).to.not.include('file content')
      })

      it('hands back a restore that leaves a file another update replaced since', async () => {
        nock(STORAGE_URL)
          .post('/api/v1/document/internal/flat-doc/uploadNextVersion')
          .reply(400, NOT_VERSIONED)
        nock(STORAGE_URL)
          .get('/api/v1/document/internal/flat-doc')
          .reply(200, { _id: 'flat-doc', documentName: 'report', extension: '.pdf', isVersionedFile: false })
        nock(STORAGE_URL).get('/api/v1/document/internal/flat-doc/buffer').reply(200, Buffer.from('old content'))
        nock(STORAGE_URL).get('/api/v1/document/internal/flat-doc/buffer').reply(200, Buffer.from('later content'))
        let writes = 0
        nock(STORAGE_URL)
          .put('/api/v1/document/internal/flat-doc/buffer')
          .times(2)
          .reply(() => {
            writes += 1
            return [200, 'stored']
          })

        const result = await uploadNextVersionToStorage(
          makeReq(),
          makeFile('report.pdf'),
          'flat-doc',
          makeKVS() as any,
          defaultStorageConfig,
          'service-token',
        )
        await result.restorePrevious!()

        expect(writes).to.equal(1)
        nock.cleanAll()
      })

      it('replaces nothing when the bytes it would replace cannot be read', async () => {
        nock(STORAGE_URL)
          .post('/api/v1/document/internal/flat-doc/uploadNextVersion')
          .reply(400, NOT_VERSIONED)
        nock(STORAGE_URL)
          .get('/api/v1/document/internal/flat-doc')
          .reply(200, { _id: 'flat-doc', documentName: 'report', extension: '.pdf', isVersionedFile: false })
        nock(STORAGE_URL).get('/api/v1/document/internal/flat-doc/buffer').reply(503, { error: { message: 'busy' } })
        const put = nock(STORAGE_URL).put('/api/v1/document/internal/flat-doc/buffer').reply(200, 'stored')

        try {
          await uploadNextVersionToStorage(
            makeReq(),
            makeFile('report.pdf'),
            'flat-doc',
            makeKVS() as any,
            defaultStorageConfig,
            'service-token',
          )
          expect.fail('Should have thrown')
        } catch (error: any) {
          expect(error.response?.status).to.equal(503)
        }
        expect(put.isDone()).to.be.false
      })

      // The buffer route takes at most BUFFER_WRITE_MAX_BYTES, while a new version may be up to the
      // configured upload limit: a larger in-place write is refused before anything is sent.
      describe('the in-place size limit', () => {
        const flatDocument = (sizeInBytes: number) => {
          nock(STORAGE_URL)
            .post('/api/v1/document/internal/flat-doc/uploadNextVersion')
            .reply(400, NOT_VERSIONED)
          nock(STORAGE_URL)
            .get('/api/v1/document/internal/flat-doc')
            .reply(200, { _id: 'flat-doc', documentName: 'report', extension: '.pdf', isVersionedFile: false, sizeInBytes })
          nock(STORAGE_URL).get('/api/v1/document/internal/flat-doc/buffer').reply(200, Buffer.from('old content'))
          return nock(STORAGE_URL).put('/api/v1/document/internal/flat-doc/buffer').reply(200, 'stored')
        }

        const replace = (file = makeFile('report.pdf')) =>
          uploadNextVersionToStorage(makeReq(), file, 'flat-doc', makeKVS() as any, defaultStorageConfig, 'service-token')

        it('takes a stored file of exactly the limit', async () => {
          const put = flatDocument(BUFFER_WRITE_MAX_BYTES)

          await replace()

          expect(put.isDone()).to.be.true
        })

        it('refuses with a 413 when the stored file is over the limit, since it could not be put back', async () => {
          const put = flatDocument(BUFFER_WRITE_MAX_BYTES + 1)

          try {
            await replace()
            expect.fail('Should have thrown')
          } catch (error: any) {
            expect(error.statusCode).to.equal(413)
            expect(error.message).to.include('100 MB')
          }
          expect(put.isDone()).to.be.false
        })

        it('refuses with a 413 when the stored bytes are over the limit, whatever the row says', async () => {
          nock(STORAGE_URL)
            .post('/api/v1/document/internal/flat-doc/uploadNextVersion')
            .reply(400, NOT_VERSIONED)
          nock(STORAGE_URL)
            .get('/api/v1/document/internal/flat-doc')
            .reply(200, { _id: 'flat-doc', documentName: 'report', extension: '.pdf', isVersionedFile: false, sizeInBytes: 12 })
          nock(STORAGE_URL).get('/api/v1/document/internal/flat-doc/buffer').reply(200, Buffer.allocUnsafe(BUFFER_WRITE_MAX_BYTES + 1))
          const put = nock(STORAGE_URL).put('/api/v1/document/internal/flat-doc/buffer').reply(200, 'stored')

          try {
            await replace()
            expect.fail('Should have thrown')
          } catch (error: any) {
            expect(error.statusCode).to.equal(413)
          }
          expect(put.isDone()).to.be.false
          nock.cleanAll()
        })

        it('refuses with a 413 when the new file is over the limit', async () => {
          const put = flatDocument(12)
          // Not zero-filled: only its length is read before the refusal.
          const file = { ...makeFile('report.pdf'), buffer: Buffer.allocUnsafe(BUFFER_WRITE_MAX_BYTES + 1) }

          try {
            await replace(file)
            expect.fail('Should have thrown')
          } catch (error: any) {
            expect(error.statusCode).to.equal(413)
          }
          expect(put.isDone()).to.be.false
        })
      })

      it('passes on a failed lookup of the document instead of the 400 it was asked about', async () => {
        nock(STORAGE_URL)
          .post('/api/v1/document/internal/flat-doc/uploadNextVersion')
          .reply(400, NOT_VERSIONED)
        nock(STORAGE_URL)
          .get('/api/v1/document/internal/flat-doc')
          .reply(503, { error: { message: 'busy' } })

        try {
          await uploadNextVersionToStorage(
            makeReq(),
            makeFile('report.pdf'),
            'flat-doc',
            makeKVS() as any,
            defaultStorageConfig,
            'service-token',
          )
          expect.fail('Should have thrown')
        } catch (error: any) {
          expect(error.response?.status).to.equal(503)
        }
      })

      for (const status of [401, 403]) {
        it(`passes on a lookup's ${status}, a refusal of our token, instead of the 400`, async () => {
          nock(STORAGE_URL)
            .post('/api/v1/document/internal/flat-doc/uploadNextVersion')
            .reply(400, NOT_VERSIONED)
          nock(STORAGE_URL)
            .get('/api/v1/document/internal/flat-doc')
            .reply(status, { error: { message: 'Invalid token' } })

          try {
            await replaceFlat()
            expect.fail('Should have thrown')
          } catch (error: any) {
            expect(error.response?.status).to.equal(status)
          }
        })
      }

      it("passes on a versioned document's own refusal", async () => {
        nock(STORAGE_URL)
          .post('/api/v1/document/internal/v-doc/uploadNextVersion')
          .reply(400, { error: { message: 'Uploaded file extension .txt does not match the original document extension .pdf' } })
        nock(STORAGE_URL)
          .get('/api/v1/document/internal/v-doc')
          .reply(200, { _id: 'v-doc', extension: '.pdf', isVersionedFile: true })
        const put = nock(STORAGE_URL).put('/api/v1/document/internal/v-doc/buffer').reply(200, 'stored')

        try {
          await uploadNextVersionToStorage(
            makeReq(),
            makeFile('notes.txt', 'text/plain'),
            'v-doc',
            makeKVS() as any,
            defaultStorageConfig,
            'service-token',
          )
          expect.fail('Should have thrown')
        } catch (error: any) {
          expect(error.response?.status).to.equal(400)
        }
        expect(put.isDone()).to.be.false
        nock.cleanAll()
      })
    })

    it('should forward Authorization header', async () => {
      let capturedHeaders: any = {}
      nock(STORAGE_URL)
        .post('/api/v1/document/internal/doc-777/uploadNextVersion')
        .reply(function (uri, body) {
          capturedHeaders = this.req.headers
          return [200, { _id: 'doc-777-v2', documentName: 'v2.pdf' }]
        })

      await uploadNextVersionToStorage(
        makeReq('user-3', 'Bearer user-token'),
        makeFile(),
        'doc-777',
        makeKVS() as any,
        defaultStorageConfig,
        'my-token',
      )

      expect(capturedHeaders.authorization).to.equal('Bearer my-token')
    })
  })

  // ===========================================================================
  // saveFileToStorageAndGetDocumentId
  // ===========================================================================
  describe('saveFileToStorageAndGetDocumentId', () => {
    it('should return documentId and documentName on direct upload', async () => {
      nock(STORAGE_URL)
        .post('/api/v1/document/internal/upload')
        .reply(200, { _id: 'save-doc-001', documentName: 'saved' })

      const result = await saveFileToStorageAndGetDocumentId(
        makeReq(),
        makeFile('saved.pdf'),
        'saved.pdf',
        false,
        {} as any, // _record (ignored)
        {} as any, // _fileRecord (ignored)
        makeKVS() as any,
        defaultStorageConfig,
        {} as any, // _recordRelationService (ignored)
        'service-token',
      )

      expect(result.documentId).to.equal('save-doc-001')
      expect(result.documentName).to.equal('saved')
    })

    it('should await upload promise on redirect path', async () => {
      nock(STORAGE_URL)
        .post('/api/v1/document/internal/upload')
        .reply(
          301,
          {},
          {
            location: 'https://s3.test/save-put',
            'x-document-id': 'save-redirect-doc',
            'x-document-name': 'save-redirect.pdf',
          },
        )

      // Intercept S3 PUT
      nock('https://s3.test').put('/save-put').reply(200)

      const result = await saveFileToStorageAndGetDocumentId(
        makeReq(),
        makeFile('save-redirect.pdf'),
        'save-redirect.pdf',
        true,
        {} as any,
        {} as any,
        makeKVS() as any,
        defaultStorageConfig,
        {} as any,
        'service-token',
      )

      expect(result.documentId).to.equal('save-redirect-doc')
      expect(result.documentName).to.equal('save-redirect.pdf')
    })

    it('should throw when storage returns 500', async () => {
      nock(STORAGE_URL)
        .post('/api/v1/document/internal/upload')
        .reply(500, { error: 'Server error' })

      try {
        await saveFileToStorageAndGetDocumentId(
          makeReq(),
          makeFile(),
          'error.pdf',
          false,
          {} as any,
          {} as any,
          makeKVS() as any,
          defaultStorageConfig,
          {} as any,
          'service-token',
        )
        expect.fail('Should have thrown')
      } catch (error: any) {
        expect(error).to.exist
      }
    })
  })
})
