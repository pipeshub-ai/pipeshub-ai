import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import mongoose from 'mongoose'
import { StorageController } from '../../../../src/modules/storage/controllers/storage.controller'
import { StorageVendor } from '../../../../src/modules/storage/types/storage.service.types'
import * as storageUtils from '../../../../src/modules/storage/utils/utils'
import {
  DOWNLOAD_NAME_MAX_LENGTH,
  downloadBaseName,
  downloadNameToSend,
} from '../../../../src/modules/storage/utils/utils'
import { DocumentIdParamsWithVersion } from '../../../../src/modules/storage/validators/validators'
import { NotFoundError, ServiceUnavailableError } from '../../../../src/libs/errors/http.errors'
import { useInertWriteState } from '../../../support/inert-write-state'

const ORG = '64b000000000000000000001'

const makeDocument = (overrides: Record<string, unknown> = {}): any => ({
  _id: new mongoose.Types.ObjectId(),
  documentName: 'report',
  extension: '.pdf',
  isVersionedFile: false,
  storageVendor: StorageVendor.S3,
  versionHistory: [],
  orgId: ORG,
  ...overrides,
})

const makeRes = (): any => {
  const res: any = {
    statusCode: 0,
    body: null,
    status(code: number) {
      res.statusCode = code
      return res
    },
    json(data: unknown) {
      res.body = data
      return res
    },
    setHeader: sinon.stub(),
  }
  return res
}

describe('Storage download with a file name (the record download link)', () => {
  useInertWriteState()
  let controller: StorageController
  let kv: { get: sinon.SinonStub; set: sinon.SinonStub; watchKey: sinon.SinonStub }
  let adapter: { getSignedUrl: sinon.SinonStub; objectExists: sinon.SinonStub; openStoredFile: sinon.SinonStub }

  const download = async (doc: any, query: Record<string, string>, headers: Record<string, string> = {}) => {
    sinon.stub(storageUtils, 'getDocumentInfo').resolves({ document: doc })
    kv.get.resolves(JSON.stringify({ storageType: doc.storageVendor }))
    const res = makeRes()
    const next = sinon.stub()
    await controller.downloadDocument(
      { user: { orgId: ORG, userId: 'u1' }, headers, params: { documentId: String(doc._id) }, query } as any,
      res,
      next,
    )
    return { res, next }
  }

  beforeEach(() => {
    kv = { get: sinon.stub().resolves(null), set: sinon.stub().resolves(), watchKey: sinon.stub().resolves() }
    controller = new StorageController({ endpoint: 'http://localhost:3000' } as any, { debug() {}, info() {}, warn() {}, error() {} } as any, kv as any, 'secret')
    adapter = {
      getSignedUrl: sinon.stub().resolves({ statusCode: 200, data: 'https://signed.url' }),
      objectExists: sinon.stub().resolves(true),
      openStoredFile: sinon.stub(),
    }
    sinon.stub(controller, 'initializeStorageAdapter').resolves(adapter as any)
  })

  afterEach(() => sinon.restore())

  for (const vendor of [StorageVendor.S3, StorageVendor.AzureBlob]) {
    it(`on ${vendor}, checks the object is there, then signs an attachment under the record name`, async () => {
      const { res, next } = await download(makeDocument({ storageVendor: vendor }), { fileName: 'Q3 report.PDF' })

      expect(next.called, String(next.firstCall?.args[0])).to.equal(false)
      expect(res.body).to.deep.equal({ signedUrl: 'https://signed.url' })
      sinon.assert.callOrder(adapter.objectExists, adapter.getSignedUrl)
      // The stored extension is added back once by the provider.
      expect(adapter.getSignedUrl.firstCall.args[2]).to.equal('Q3 report')
    })

    it(`on ${vendor}, saves double quotes in a name as _, as the browser did on the stream download`, async () => {
      await download(makeDocument({ storageVendor: vendor }), { fileName: `quotes "double" 'single'.pdf` })

      expect(adapter.getSignedUrl.firstCall.args[2]).to.equal(`quotes _double_ 'single'`)
    })
  }

  it('answers 404 for a file no longer in storage, and signs nothing', async () => {
    adapter.objectExists.resolves(false)

    const { next } = await download(makeDocument(), { fileName: 'Q3 report.pdf' })

    expect(next.firstCall.args[0]).to.be.instanceOf(NotFoundError)
    expect(adapter.getSignedUrl.called).to.equal(false)
  })

  it('answers 503 when storage cannot say whether the file is there', async () => {
    adapter.objectExists.rejects(new Error('socket hang up'))

    const { next } = await download(makeDocument(), { fileName: 'Q3 report.pdf' })

    expect(next.firstCall.args[0]).to.be.instanceOf(ServiceUnavailableError)
    expect(adapter.getSignedUrl.called).to.equal(false)
  })

  it('without a file name, behaves as before: no check, no name for a PDF', async () => {
    const { res } = await download(makeDocument(), {})

    expect(res.body).to.deep.equal({ signedUrl: 'https://signed.url' })
    expect(adapter.objectExists.called).to.equal(false)
    expect(adapter.getSignedUrl.firstCall.args[2]).to.equal(undefined)
  })

  it('on local storage, serves the file under the record name without a separate check', async () => {
    const serve = sinon.stub(storageUtils, 'serveFileFromLocalStorage')

    await download(makeDocument({ storageVendor: StorageVendor.Local }), { fileName: 'Q3 report.pdf' })

    expect(adapter.objectExists.called).to.equal(false)
    expect(serve.firstCall.lastArg).to.equal('Q3 report')
  })

  it("on local storage, passes a resume's range and If-Range to the file server", async () => {
    const serve = sinon.stub(storageUtils, 'serveFileFromLocalStorage')

    await download(makeDocument({ storageVendor: StorageVendor.Local }), { fileName: 'Q3 report.pdf' }, { range: 'bytes=4-', 'if-range': '"tag-1"' })

    const args = serve.firstCall.args
    expect(args[4]).to.equal('bytes=4-')
    expect(args[args.length - 2]).to.equal('"tag-1"')
  })

  for (const vendor of [StorageVendor.S3, StorageVendor.AzureBlob]) {
    for (const [label, fileName] of [['an empty name', ''], ['a name of spaces only', '   '], ['a name of control characters', '\r\n']] as const) {
      it(`on ${vendor}, given ${label}, still checks the object and signs an attachment under the document's name`, async () => {
        const { res, next } = await download(makeDocument({ storageVendor: vendor }), { fileName })

        expect(next.called, String(next.firstCall?.args[0])).to.equal(false)
        expect(res.body).to.deep.equal({ signedUrl: 'https://signed.url' })
        sinon.assert.callOrder(adapter.objectExists, adapter.getSignedUrl)
        expect(adapter.getSignedUrl.firstCall.args[2]).to.equal('report')
      })
    }
  }

  it('on S3, signs a name too long for the header cut to fit with its extension', async () => {
    await download(makeDocument(), { fileName: `${'a'.repeat(300)}.pdf` })

    expect(adapter.getSignedUrl.firstCall.args[2]).to.equal('a'.repeat(251))
  })

  for (const [label, fileName, expected] of [
    ['a name too long for the header', `${'a'.repeat(300)}.pdf`, 'a'.repeat(251)],
    ['a name with double quotes', `quotes "double" 'single'.pdf`, `quotes _double_ 'single'`],
    ['an empty name', '', 'report'],
  ] as const) {
    it(`on local storage, serves ${label} as ${expected.length > 40 ? 'a cut name' : JSON.stringify(expected)}`, async () => {
      const serve = sinon.stub(storageUtils, 'serveFileFromLocalStorage')

      await download(makeDocument({ storageVendor: StorageVendor.Local }), { fileName })

      expect(serve.firstCall.lastArg).to.equal(expected)
    })
  }
})

describe('The storage download route takes any record name', () => {
  const parse = (fileName: string) =>
    DocumentIdParamsWithVersion.safeParse({ params: { documentId: '64b000000000000000000002' }, headers: { authorization: 'Bearer t' }, query: { fileName } })

  for (const [label, fileName] of [['a 300-character name', 'a'.repeat(300)], ['an empty name', '']] as const) {
    it(`accepts ${label} (storage fits it to the header itself)`, () => {
      expect(parse(fileName).success, JSON.stringify(parse(fileName).error?.issues)).to.equal(true)
    })
  }
})

/** A test title's view of a name: long ones by their length. */
const shown = (name: string | undefined): string =>
  name === undefined ? 'nothing' : JSON.stringify(name.length > 40 ? `${name.slice(0, 12)}…(${name.length} characters)` : name)

describe('downloadNameToSend', () => {
  const cases: Array<[string, string | undefined]> = [
    ['Q3 report.pdf', 'Q3 report.pdf'],
    ['  padded  ', 'padded'],
    ['', undefined],
    ['   ', undefined],
    ['""', '__'],
    ['\r\n', undefined],
    ['a'.repeat(300), 'a'.repeat(DOWNLOAD_NAME_MAX_LENGTH)],
  ]
  for (const [name, expected] of cases) {
    it(`${shown(name)} -> ${shown(expected)}`, () => {
      expect(downloadNameToSend(name)).to.equal(expected)
    })
  }
})

describe('downloadBaseName', () => {
  const cases: Array<[string, string | undefined, string | undefined]> = [
    ['Q3 report.pdf', '.pdf', 'Q3 report'],
    ['Q3 report.PDF', '.pdf', 'Q3 report'],
    ['notes', '.txt', 'notes'],
    ['notes.txt', undefined, 'notes.txt'],
    ['bad\r\nSet-Cookie: x=1".pdf', '.pdf', 'badSet-Cookie: x=1_'],
    [`quotes "double" 'single'.pdf`, '.pdf', `quotes _double_ 'single'`],
    ['  rapport été  ', '.docx', 'rapport été'],
    ['.pdf', '.pdf', undefined],
    ['\r\n', '.pdf', undefined],
    [`${'a'.repeat(300)}.pdf`, '.pdf', 'a'.repeat(251)],
    ['a'.repeat(300), undefined, 'a'.repeat(255)],
    // The cut never splits an emoji's surrogate pair.
    [`${'a'.repeat(250)}😀tail`, '.pdf', 'a'.repeat(250)],
  ]
  for (const [name, extension, expected] of cases) {
    it(`${shown(name)} with ${String(extension)} -> ${shown(expected)}`, () => {
      expect(downloadBaseName(name, extension)).to.equal(expected)
    })
  }
})

describe('Azure signed URL names a file without an extension', () => {
  afterEach(() => sinon.restore())

  it('never writes "undefined" into the downloaded name', async () => {
    const adapter = Object.create(require('../../../../src/modules/storage/providers/azure.provider').default.prototype)
    adapter.containerName = 'cont'
    adapter.waitForContainer = sinon.stub().resolves()
    const client = { generateSasUrl: sinon.stub().resolves('https://sas'), url: 'https://u' }
    adapter.containerClient = { getBlockBlobClient: sinon.stub().returns(client), getBlobClient: sinon.stub().returns(client) }
    adapter.blobAt = sinon.stub().returns(client)

    await adapter.getSignedUrl(
      { _id: 'd1', orgId: ORG, azureBlob: { url: `https://acct.blob.core.windows.net/cont/${ORG}/PipesHub/notes` } },
      undefined,
      'notes',
      300,
    )

    expect(client.generateSasUrl.firstCall.args[0].contentDisposition).to.equal("attachment; filename*=UTF-8''notes")
  })
})
