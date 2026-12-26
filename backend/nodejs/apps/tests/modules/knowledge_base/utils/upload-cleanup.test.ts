import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import nock from 'nock'
import { Logger } from '../../../../src/libs/services/logger.service'
import { ConnectorServiceCommand } from '../../../../src/libs/commands/connector_service/connector.service.command'
import {
  PlaceholderResultWithMetadata,
  createPlaceholderDocument,
  processUploadsInBackground,
} from '../../../../src/modules/knowledge_base/utils/utils'
import {
  UploadCleanup,
  createUploadCleanup,
  withinCleanupBudget,
} from '../../../../src/modules/knowledge_base/utils/upload-cleanup'
import { STORAGE_WRITE_FAILED_MESSAGE } from '../../../../src/modules/storage/constants/constants'

const STORAGE_SERVICE = 'http://127.0.0.1:19294'
const CONNECTORS = 'http://connectors.test:8088'
const PY = `${CONNECTORS}/api/v1/kb/kb-1/upload`

const logger = Logger.getInstance({ service: 'kb-upload-cleanup-test' })

const placeholder = (key: string, upload?: () => Promise<void>): PlaceholderResultWithMetadata => ({
  placeholderResult: { documentId: `doc-${key}`, documentName: `${key}.pdf`, upload },
  metadata: {
    file: {} as any,
    filePath: `/uploads/${key}.pdf`,
    fileName: `${key}.pdf`,
    extension: 'pdf',
    correctMimeType: 'application/pdf',
    key,
    webUrl: `/record/${key}`,
    validLastModified: Date.now(),
    size: 1,
  },
})

const fakeCleanup = () => ({
  purgeUnreferenced: sinon.stub().resolves(),
  abandon: sinon.stub().resolves(),
  abort: sinon.stub().resolves(),
})

describe('knowledge base upload cleanup', () => {
  afterEach(() => {
    nock.cleanAll()
    sinon.restore()
  })

  describe('createUploadCleanup', () => {
    const cleanup = (headers: Record<string, string> = {}): UploadCleanup =>
      createUploadCleanup({
        storageUrl: async () => STORAGE_SERVICE,
        storageToken: 'storage-token',
        connectorBackend: CONNECTORS,
        kbId: 'kb-1',
        headers,
        logger,
      })

    it('purges each id with the storage token and treats 404 as done', async () => {
      const a = nock(STORAGE_SERVICE, { reqheaders: { authorization: 'Bearer storage-token' } })
        .delete('/api/v1/document/internal/doc-a/purge')
        .reply(200, {})
      const b = nock(STORAGE_SERVICE).delete('/api/v1/document/internal/doc-b/purge').reply(404, {})
      const warn = sinon.spy(logger, 'warn')

      await cleanup().purgeUnreferenced(['doc-a', 'doc-b', 'doc-a', ''])

      expect(a.isDone() && b.isDone()).to.equal(true)
      expect(warn.called).to.equal(false)
    })

    it('never throws on storage errors', async () => {
      nock(STORAGE_SERVICE).delete('/api/v1/document/internal/doc-a/purge').reply(500, {})
      nock(STORAGE_SERVICE).delete('/api/v1/document/internal/doc-b/purge').replyWithError('connection reset')
      const warn = sinon.spy(logger, 'warn')

      await cleanup().purgeUnreferenced(['doc-a', 'doc-b'])

      expect(warn.callCount).to.equal(2)
    })

    it('never throws when the storage endpoint cannot be read', async () => {
      const failing = createUploadCleanup({
        storageUrl: () => Promise.reject(new Error('etcd unavailable')),
        storageToken: 't',
        connectorBackend: CONNECTORS,
        kbId: 'kb-1',
        headers: {},
        logger,
      })
      await failing.purgeUnreferenced(['doc-a'])
      await failing.abort('doc-a')
    })

    it('abandon posts ids to the KB service with caller headers', async () => {
      const execute = sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({ statusCode: 202, data: {} } as any)
      const ids = Array.from({ length: 501 }, (_, i) => `doc-${i}`)

      await cleanup({ authorization: 'Bearer user-token' }).abandon(ids)

      expect(execute.callCount).to.equal(2)
      const first = execute.firstCall.thisValue as any
      expect(first.uri).to.equal(`${CONNECTORS}/api/v1/kb/kb-1/uploads/abandon`)
      expect(first.headers.authorization).to.equal('Bearer user-token')
      expect(JSON.parse(first.body).documentIds).to.have.length(500)
      expect(JSON.parse((execute.secondCall.thisValue as any).body).documentIds).to.deep.equal(['doc-500'])
    })

    it('abandon failure is logged only', async () => {
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').rejects(new Error('connect ECONNREFUSED'))
      const warn = sinon.spy(logger, 'warn')

      await cleanup().abandon(['doc-a'])

      expect(warn.calledWith('abandon failed')).to.equal(true)
    })

    it('abort posts to the storage abort route', async () => {
      const abort = nock(STORAGE_SERVICE).post('/api/v1/document/internal/doc-a/abortDirectUpload').reply(200, {})

      await cleanup().abort('doc-a')

      expect(abort.isDone()).to.equal(true)
    })
  })

  describe('withinCleanupBudget', () => {
    it('returns once the budget is spent and leaves the rest to the sweep', async () => {
      const warn = sinon.spy(logger, 'warn')
      const started = Date.now()

      await withinCleanupBudget(new Promise<void>(() => undefined), logger, 20)

      // wall-clock-ok: the promise never settles, so without the 20 ms budget this would hang
      expect(Date.now() - started).to.be.lessThan(1000)
      expect(warn.calledOnce).to.equal(true)
    })

    it('swallows a failing cleanup', async () => {
      await withinCleanupBudget(Promise.reject(new Error('boom')), logger, 1000)
    })
  })

  describe('processUploadsInBackground', () => {
    const GRANT = { secret: 'test-secret', userId: 'user-1' }
    const indexing = () => sinon.stub(ConnectorServiceCommand.prototype, 'execute')
    const batch = (results: PlaceholderResultWithMetadata[], cleanup: UploadCleanup) =>
      processUploadsInBackground(results, 'org-1', 'kb-1', Date.now(), PY, {}, logger, sinon.stub(), GRANT, cleanup)

    it('skipped duplicates and failed files are purged; succeeded files are never cleaned', async () => {
      indexing().resolves({
        statusCode: 200,
        data: { failedFiles: ['/uploads/b.pdf'], skippedFiles: [{ filePath: '/uploads/c.pdf' }] },
      } as any)
      const cleanup = fakeCleanup()

      const counts = await batch([placeholder('a'), placeholder('b'), placeholder('c')], cleanup)

      expect(counts).to.include({ succeeded: 1, failed: 2 })
      expect(cleanup.purgeUnreferenced.firstCall.args[0]).to.deep.equal(['doc-b', 'doc-c'])
      expect(cleanup.abandon.firstCall.args[0]).to.deep.equal([])
    })

    it('a 4xx purges all processed ids', async () => {
      indexing().resolves({ statusCode: 400, data: {} } as any)
      const cleanup = fakeCleanup()

      await batch([placeholder('a'), placeholder('b')], cleanup)

      expect(cleanup.purgeUnreferenced.firstCall.args[0]).to.deep.equal(['doc-a', 'doc-b'])
      expect(cleanup.abandon.firstCall.args[0]).to.deep.equal([])
    })

    for (const status of [500, 408, 429]) {
      it(`a ${status} abandons all processed ids rather than purging them`, async () => {
        indexing().resolves({ statusCode: status, data: {} } as any)
        const cleanup = fakeCleanup()

        await batch([placeholder('a'), placeholder('b')], cleanup)

        expect(cleanup.abandon.firstCall.args[0]).to.deep.equal(['doc-a', 'doc-b'])
        expect(cleanup.purgeUnreferenced.firstCall.args[0]).to.deep.equal([])
      })
    }

    it('a throw abandons the successful uploads only', async () => {
      indexing().rejects(new Error('socket hang up'))
      const cleanup = fakeCleanup()

      await batch([placeholder('a'), placeholder('b', () => Promise.reject(new Error('refused')))], cleanup)

      expect(cleanup.abandon.firstCall.args[0]).to.deep.equal(['doc-a'])
    })

    it('all files indexed: no cleanup call', async () => {
      indexing().resolves({ statusCode: 200, data: {} } as any)
      const cleanup = fakeCleanup()

      await batch([placeholder('a')], cleanup)

      expect(cleanup.purgeUnreferenced.called || cleanup.abandon.called).to.equal(false)
    })

    describe('two files with one path in one upload', () => {
      const atPath = (key: string, filePath: string): PlaceholderResultWithMetadata => {
        const p = placeholder(key)
        p.metadata.filePath = filePath
        p.metadata.fileName = filePath.split('/').pop() as string
        return p
      }
      const run = async (results: PlaceholderResultWithMetadata[], cleanup: UploadCleanup) => {
        const publish = sinon.stub()
        const counts = await processUploadsInBackground(results, 'org-1', 'kb-1', Date.now(), PY, {}, logger, publish, { secret: 'test-scoped-secret', userId: 'user-1' }, cleanup)
        const events = (name: string) => publish.getCalls().filter((c) => c.args[0] === name).map((c) => c.args[1])
        return {
          counts,
          succeeded: events('file:succeeded').map((e) => e.recordId),
          failed: events('file:failed').map((e) => [e.recordId, e.reason]),
        }
      }

      for (const filePath of ['c.txt', 'F/d.txt']) {
        it(`${filePath}: the created record keeps its file; only the skipped duplicate is purged`, async () => {
          indexing().resolves({
            statusCode: 200,
            data: {
              failedFiles: [],
              failedRecordKeys: [],
              skippedFiles: [{ filePath, name: 'c', reason: 'DUPLICATE_NAME', recordKey: 'b' }],
            },
          } as any)
          const cleanup = fakeCleanup()

          const out = await run([atPath('a', filePath), atPath('b', filePath)], cleanup)

          expect(out.counts).to.deep.equal({ succeeded: 1, failed: 1 })
          expect(out.succeeded).to.deep.equal(['a'])
          expect(out.failed).to.deep.equal([['b', 'DUPLICATE_NAME']])
          expect(cleanup.purgeUnreferenced.firstCall.args[0]).to.deep.equal(['doc-b'])
          expect(cleanup.abandon.firstCall.args[0]).to.deep.equal([])
        })
      }

      it('a failure is matched by key, not by the shared path', async () => {
        indexing().resolves({
          statusCode: 200,
          data: { failedFiles: ['c.txt'], failedRecordKeys: ['a'], skippedFiles: [] },
        } as any)
        const cleanup = fakeCleanup()

        const out = await run([atPath('a', 'c.txt'), atPath('b', 'c.txt')], cleanup)

        expect(out.counts).to.deep.equal({ succeeded: 1, failed: 1 })
        expect(out.succeeded).to.deep.equal(['b'])
        expect(cleanup.purgeUnreferenced.firstCall.args[0]).to.deep.equal(['doc-a'])
      })

      it('a path-only answer that cannot tell the two apart purges neither', async () => {
        indexing().resolves({
          statusCode: 200,
          data: { skippedFiles: [{ filePath: 'c.txt', reason: 'DUPLICATE_NAME' }] },
        } as any)
        const cleanup = fakeCleanup()

        await run([atPath('a', 'c.txt'), atPath('b', 'c.txt')], cleanup)

        expect(cleanup.purgeUnreferenced.called).to.equal(false)
      })
    })

    it('without a cleanup the batch behaves as before', async () => {
      indexing().resolves({ statusCode: 500, data: {} } as any)

      const counts = await processUploadsInBackground([placeholder('a')], 'org-1', 'kb-1', Date.now(), PY, {}, logger, sinon.stub(), GRANT)

      expect(counts).to.include({ succeeded: 0, failed: 1 })
    })
  })

  describe('createPlaceholderDocument', () => {
    const kv = () => ({ get: sinon.stub().resolves(JSON.stringify({ storage: { endpoint: STORAGE_SERVICE } })) })
    const create = (kbId?: string) =>
      createPlaceholderDocument(
        { user: { userId: 'user-1' }, headers: {} } as any,
        { buffer: Buffer.from('x'), originalname: 'a.pdf', mimetype: 'application/pdf', size: 1 } as any,
        'a.pdf',
        false,
        kv() as any,
        { storageType: 's3', endpoint: STORAGE_SERVICE } as any,
        'storage-token',
        kbId,
      )

    it('tags the document with the knowledge base id', async () => {
      let body = ''
      nock(STORAGE_SERVICE)
        .post('/api/v1/document/internal/upload', (b: unknown) => {
          body = typeof b === 'string' ? b : Buffer.isBuffer(b) ? b.toString('utf8') : JSON.stringify(b)
          return true
        })
        .reply(200, { _id: 'doc-1', documentName: 'a' })

      await create('kb-1')

      expect(body).to.match(/name="customMetadata\[0\]\[key\]"\r\n\r\nconnectorId\r\n/)
      expect(body).to.match(/name="customMetadata\[0\]\[value\]"\r\n\r\nkb-1\r\n/)
    })

    it('a redirect with an id but no location aborts the placeholder', async () => {
      nock(STORAGE_SERVICE)
        .post('/api/v1/document/internal/upload')
        .reply(301, '', { 'x-document-id': 'doc-7' })
      const abort = nock(STORAGE_SERVICE).post('/api/v1/document/internal/doc-7/abortDirectUpload').reply(200, {})

      const error = await create('kb-1').then(
        () => expect.fail('must fail'),
        (e: Error) => e,
      )

      expect(error.message).to.equal(STORAGE_WRITE_FAILED_MESSAGE)
      expect(abort.isDone()).to.equal(true)
    })
  })
})
