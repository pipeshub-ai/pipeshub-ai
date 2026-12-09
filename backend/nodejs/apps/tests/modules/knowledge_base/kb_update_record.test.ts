import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import nock from 'nock'
import { ConnectorServiceCommand } from '../../../src/libs/commands/connector_service/connector.service.command'
import { BadGatewayError, BadRequestError, ServiceUnavailableError } from '../../../src/libs/errors/http.errors'
import * as kbUtils from '../../../src/modules/knowledge_base/utils/utils'
import { updateRecord } from '../../../src/modules/knowledge_base/controllers/kb_controllers'

// A storage refusal of the new file is the caller's to fix: a 400 with its reason, never a 500, and the
// record is not updated, since its name, size and type would then describe bytes that were never stored.
describe('updateRecord: a new file storage refuses', () => {
  let execute: sinon.SinonStub

  beforeEach(() => {
    execute = sinon.stub(ConnectorServiceCommand.prototype, 'execute')
    execute.onFirstCall().resolves({
      statusCode: 200,
      data: { record: { externalRecordId: 'doc-1', mimeType: 'application/pdf' }, knowledgeBase: { id: 'kb-1' } },
    } as any)
    execute.onSecondCall().resolves({ statusCode: 200, data: { userRole: 'WRITER' } } as any)
    execute.onThirdCall().resolves({ statusCode: 200, data: { updatedRecord: { _key: 'r1' } } } as any)
  })

  afterEach(() => {
    sinon.restore()
    nock.cleanAll()
  })

  const run = async (): Promise<sinon.SinonStub> => {
    const handler = updateRecord(
      { get: sinon.stub().resolves(null) } as any,
      {
        connectorBackend: 'http://localhost:8088',
        storage: { endpoint: 'http://localhost:3003' },
        scopedJwtSecret: 'test-scoped-secret',
      } as any,
    )
    const req: any = {
      headers: { authorization: 'Bearer t' },
      params: { recordId: 'r1' },
      query: {},
      user: { userId: 'user-1', orgId: 'org-1' },
      body: {
        fileBuffer: {
          originalname: 'report.pdf',
          mimetype: 'application/pdf',
          size: 16,
          lastModified: 1,
          buffer: Buffer.from('%PDF-1.4\n%%EOF\n'),
        },
      },
    }
    const res: any = { status: sinon.stub().returnsThis(), json: sinon.stub() }
    const next = sinon.stub()
    await handler(req, res, next)
    return next
  }

  it('passes on a refusal raised for the file', async () => {
    sinon
      .stub(kbUtils, 'uploadNextVersionToStorage')
      .rejects(new BadRequestError('Uploaded file extension .docx does not match the original document extension .pdf'))

    const next = await run()

    expect(next.calledOnce).to.be.true
    expect(next.firstCall.args[0].statusCode).to.equal(400)
    expect(next.firstCall.args[0].message).to.include('.docx')
    expect(execute.callCount).to.equal(2)
  })

  it("answers storage's own 4xx with a 400 that carries its reason", async () => {
    const refusal: any = new Error('Request failed with status code 400')
    refusal.response = { status: 400, data: { error: { message: 'This document cannot be versioned' } } }
    sinon.stub(kbUtils, 'uploadNextVersionToStorage').rejects(refusal)

    const next = await run()

    expect(next.firstCall.args[0].statusCode).to.equal(400)
    expect(next.firstCall.args[0].message).to.equal('This document cannot be versioned')
    expect(execute.callCount).to.equal(2)
  })

  // Storage checked our scoped token, not the person's session: a 401 or 403 is our failure, never a 400.
  for (const status of [401, 403]) {
    it(`answers a storage ${status} as a 502, without storage's words`, async () => {
      const refused: any = new Error(`Request failed with status code ${status}`)
      refused.response = { status, data: { error: { message: 'Invalid or expired token' } } }
      sinon.stub(kbUtils, 'uploadNextVersionToStorage').rejects(refused)

      const next = await run()

      expect(next.firstCall.args[0]).to.be.instanceOf(BadGatewayError)
      expect(next.firstCall.args[0].statusCode).to.equal(502)
      expect(next.firstCall.args[0].message).to.not.include('token')
      expect(execute.callCount).to.equal(2)
    })
  }

  it('answers a storage 503 with a retryable 503, not a 400 or 500', async () => {
    const busy: any = new Error('Request failed with status code 503')
    busy.response = {
      status: 503,
      data: { error: { message: "We couldn't save this file right now. Please try again in a moment." } },
    }
    sinon.stub(kbUtils, 'uploadNextVersionToStorage').rejects(busy)

    const next = await run()

    expect(next.firstCall.args[0]).to.be.instanceOf(ServiceUnavailableError)
    expect(next.firstCall.args[0].statusCode).to.equal(503)
    expect(execute.callCount).to.equal(2)
  })

  it('tells the connector the content changed once the file is stored, so the record is indexed again', async () => {
    sinon.stub(kbUtils, 'uploadNextVersionToStorage').resolves({ documentId: 'doc-1', documentName: 'report' })

    const next = await run()

    expect(next.called).to.be.false
    expect(execute.callCount).to.equal(3)
    const update = execute.thirdCall.thisValue
    expect(update.uri).to.include('/api/v1/kb/record/r1')
    const body = typeof update.body === 'string' ? JSON.parse(update.body) : update.body
    expect(body.fileMetadata).to.include({ originalname: 'report.pdf', size: 16 })
  })

  // A file kept without versions is replaced in place, before the record is updated: a failed update
  // must not leave the record describing bytes that are gone.
  describe('a file replaced in place', () => {
    const STORAGE = 'http://localhost:3003'
    const DOC = '/api/v1/document/internal/doc-1'
    const OLD_BYTES = '%PDF-1.4\nold version\n%%EOF\n'

    const NEW_BYTES = '%PDF-1.4\n%%EOF\n'

    // `current` is what storage holds when a restore checks the file: our new bytes unless another update replaced them.
    const storageWithFlatDocument = (current: string = NEW_BYTES): string[] => {
      const written: string[] = []
      nock(STORAGE).post(`${DOC}/uploadNextVersion`).reply(400, { error: { message: 'This document cannot be versioned' } })
      nock(STORAGE).get(DOC).reply(200, { _id: 'doc-1', documentName: 'report', extension: 'pdf', isVersionedFile: false })
      nock(STORAGE).get(`${DOC}/buffer`).reply(200, Buffer.from(OLD_BYTES), { 'Content-Type': 'application/octet-stream' })
      nock(STORAGE).get(`${DOC}/buffer`).reply(200, Buffer.from(current), { 'Content-Type': 'application/octet-stream' })
      nock(STORAGE)
        .put(`${DOC}/buffer`)
        .times(2)
        .reply((_uri, body) => {
          written.push(typeof body === 'string' ? body : JSON.stringify(body))
          return [200, 'stored']
        })
      return written
    }

    it('puts the old bytes back when the connector refuses the update', async () => {
      const written = storageWithFlatDocument()
      execute.onThirdCall().resolves({ statusCode: 409, data: { detail: 'This record was changed by someone else.' } } as any)

      const next = await run()

      expect(next.firstCall.args[0].statusCode).to.equal(409)
      expect(written).to.have.length(2)
      expect(written[0]).to.include(NEW_BYTES)
      expect(written[1]).to.include(OLD_BYTES)
    })

    it('leaves the file alone when another update replaced it since', async () => {
      const written = storageWithFlatDocument('%PDF-1.4\nsomeone else\n%%EOF\n')
      execute.onThirdCall().resolves({ statusCode: 409, data: { detail: 'This record was changed by someone else.' } } as any)

      const next = await run()

      expect(next.firstCall.args[0].statusCode).to.equal(409)
      expect(written).to.have.length(1)
    })

    it('keeps the new bytes when the record update succeeds', async () => {
      const written = storageWithFlatDocument()

      const next = await run()

      expect(next.called).to.be.false
      expect(written).to.have.length(1)
      expect(written[0]).to.include(NEW_BYTES)
    })

    // The connector saves before it can fail with a 5xx, and a lost answer says nothing, so the update may have
    // been saved with the new bytes.
    it('keeps the new bytes when the connector answers a 5xx', async () => {
      const written = storageWithFlatDocument()
      execute.onThirdCall().resolves({ statusCode: 500, data: { detail: 'PipesHub could not update this file.' } } as any)

      const next = await run()

      expect(next.firstCall.args[0].statusCode).to.equal(502)
      expect(written).to.have.length(1)
    })

    it('keeps the new bytes when the record update gets no answer, and passes on its error', async () => {
      const restorePrevious = sinon.stub().resolves()
      sinon.stub(kbUtils, 'uploadNextVersionToStorage').resolves({ documentId: 'doc-1', documentName: 'report', restorePrevious })
      execute.onThirdCall().rejects(new ServiceUnavailableError('The connector service is unavailable.'))

      const next = await run()

      expect(restorePrevious.called).to.be.false
      expect(next.firstCall.args[0].statusCode).to.equal(503)
    })
  })
})
