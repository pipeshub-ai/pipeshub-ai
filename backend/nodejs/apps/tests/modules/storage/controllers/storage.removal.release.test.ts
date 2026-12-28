/// <reference types="mocha" />
import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { deleteConnectorDocuments } from '../../../../src/modules/storage/controllers/storage.removal'
import { setDocumentRepository } from '../../../../src/libs/repositories/document'
import { StorageUploadError } from '../../../../src/libs/errors/storage.errors'

const flush = async () => { for (let i = 0; i < 20; i++) await Promise.resolve() }

describe("deleteConnectorDocuments: one release of a connector's storage at a time", () => {
  let logger: Record<'info' | 'warn', sinon.SinonStub>
  let deleteTree: sinon.SinonStub
  let removeRows: sinon.SinonStub
  let finish: { resolve: (rows: number) => void; reject: (error: Error) => void }
  const scope = (connectorId: string) => ({ connectorId, prefixes: [`o1/PipesHub/records/${connectorId}`] })
  const release = (connectorId = 'c1', waitMs?: number, orgId = 'o1') =>
    deleteConnectorDocuments({ deleteTree } as never, orgId, scope(connectorId), logger as never, waitMs)

  beforeEach(() => {
    logger = { info: sinon.stub(), warn: sinon.stub() }
    deleteTree = sinon.stub().resolves()
    removeRows = sinon.stub().callsFake(
      () => new Promise<number>((resolve, reject) => { finish = { resolve, reject } }),
    )
    setDocumentRepository({ streamTaggedOutsidePrefixes: async function* () {}, deleteByConnector: removeRows } as never)
  })

  afterEach(() => {
    setDocumentRepository()
    sinon.restore()
  })

  it('a call while a release is running joins it, and one after it starts a new one', async () => {
    const first = release()
    const second = release()
    await flush()
    expect(deleteTree.callCount).to.equal(1)
    finish.resolve(3)
    expect(await Promise.all([first, second])).to.deep.equal([3, 3])
    expect(logger.info.args).to.deep.equal([['Deleted storage documents for a connector', { connector_id: 'c1', deleted: 3 }]])

    const later = release()
    await flush()
    expect(deleteTree.callCount).to.equal(2)
    finish.resolve(0)
    expect(await later).to.equal(0)
  })

  it('another connector, and the same id in another organisation, are releases of their own', async () => {
    const calls = [release('c1'), release('c2'), release('c1', undefined, 'o2')]
    await flush()
    expect(deleteTree.callCount).to.equal(3)
    // Nothing left to wait for: these runs are never finished.
    expect(calls).to.have.length(3)
  })

  it('goes on after its caller stopped waiting, and says once how it ended', async () => {
    expect(await release('c3', 5)).to.equal(null)
    finish.reject(new StorageUploadError('Failed to delete some objects from S3', {
      statusCode: 503, code: 'SlowDown', originalError: 'o1/PipesHub/records/c3/Salaries.docx: SlowDown',
    }))
    await flush()
    expect(logger.warn.args).to.deep.equal([[
      'A connector storage release failed after its last caller left',
      { connector_id: 'c3', error_type: 'StorageUploadError', status: 503, code: 'SlowDown' },
    ]])
    // The next call is a new release.
    const again = release('c3')
    await flush()
    expect(removeRows.callCount).to.equal(2)
    finish.resolve(1)
    expect(await again).to.equal(1)
  })

  it('every caller that waits gets the failure, and the helper logs nothing beside their requests', async () => {
    const calls = [release('c4'), release('c4')]
    await flush()
    finish.reject(new Error('store down'))
    const outcomes = await Promise.allSettled(calls)
    expect(outcomes.map((o) => o.status)).to.deep.equal(['rejected', 'rejected'])
    expect(logger.warn.called).to.equal(false)
  })

  it('removes the files of documents filed elsewhere a few at a time, and the rows after the last of them', async () => {
    let running = 0
    let most = 0
    deleteTree.callsFake(async (path: string) => {
      if (!path.startsWith('uploads/')) return
      running += 1
      most = Math.max(most, running)
      await new Promise((resolve) => setTimeout(resolve, 2))
      running -= 1
    })
    let runningAtRows = -1
    removeRows.callsFake(async () => { runningAtRows = running; return 50 })
    setDocumentRepository({
      streamTaggedOutsidePrefixes: async function* () {
        for (let i = 0; i < 50; i++) yield { _id: `d${i}`, documentPath: 'uploads' }
      },
      deleteByConnector: removeRows,
    } as never)
    expect(await release('c5')).to.equal(50)
    expect(deleteTree.callCount).to.equal(51)
    expect(most).to.be.within(2, 8)
    expect(runningAtRows).to.equal(0)
  })
})
