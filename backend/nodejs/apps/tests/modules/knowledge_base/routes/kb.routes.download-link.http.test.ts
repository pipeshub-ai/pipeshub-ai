import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import jwt from 'jsonwebtoken'
import axios from 'axios'
import { PassThrough } from 'stream'
import {
  KbHarness,
  MEMBER,
  RECORD_ID,
  SCOPED_JWT_SECRET,
  call,
  oauthToken,
  sessionToken,
  startKbHarness,
} from './kb-http-harness'
import { ErrorMiddleware } from '../../../../src/libs/middlewares/error.middleware'
import { Logger } from '../../../../src/libs/services/logger.service'
import { signUserActionToken } from '../../../../src/libs/utils/createJwt'
import { TokenScopes } from '../../../../src/libs/enums/token-scopes.enum'
import { storageEtcdPaths } from '../../../../src/modules/storage/constants/constants'
import { KB_DIRECT_DOWNLOAD_ENV } from '../../../../src/modules/knowledge_base/utils/direct-download-switch'
import { captureLogRecords, newRequestId, recordsOf } from '../../../helpers/log-capture'

const OTHER_RECORD = 'c8d2b01f-5e3a-4d9f-8b7a-9f3e6d4c2b8a'
const LINK_PATH = `/api/v1/stream/record/${RECORD_ID}/download-link`
const STORAGE_PATH = '/api/v1/document/internal/doc-1/download'
const PDF = '%PDF-1.7 the whole file'

/** A link token as the gateway signs it, with claims and lifetime a test can change. */
const linkToken = (claims: Record<string, unknown> = {}, expiresIn: number = 300): string =>
  signUserActionToken(
    { orgId: MEMBER.orgId, userId: MEMBER._id, recordId: RECORD_ID, documentId: 'doc-1', scopes: [TokenScopes.RECORD_DOWNLOAD], ...claims },
    SCOPED_JWT_SECRET,
    { expiresIn },
  )

const download = (h: KbHarness, recordId: string, token: string, headers: Record<string, string> = {}) =>
  call(h, 'GET', `/record/${recordId}/download?token=${encodeURIComponent(token)}`, { headers })

describe('Knowledge base routes over HTTP: the record download link', () => {
  let h: KbHarness
  let session: string
  let savedSwitch: string | undefined

  const useBucketStorage = () => h.kv.values.set(storageEtcdPaths, JSON.stringify({ storageType: 's3' }))
  const storageAnswers = (status: number, body: string, headers: Record<string, string> = {}) =>
    h.backend.on('GET', STORAGE_PATH, { status, raw: body, headers: { 'content-type': 'application/pdf', ...headers } })

  beforeEach(async () => {
    savedSwitch = process.env[KB_DIRECT_DOWNLOAD_ENV]
    delete process.env[KB_DIRECT_DOWNLOAD_ENV]
    h = await startKbHarness()
    session = sessionToken(h, MEMBER)
  })

  afterEach(async () => {
    sinon.restore()
    await h.close()
    if (savedSwitch === undefined) delete process.env[KB_DIRECT_DOWNLOAD_ENV]
    else process.env[KB_DIRECT_DOWNLOAD_ENV] = savedSwitch
  })

  describe('asking for a link', () => {
    it('on local storage, turns the connector service\'s yes into a token link for this record', async () => {
      h.backend.on('GET', LINK_PATH, { status: 200, body: { url: null, documentId: 'doc-1', fileName: 'Q3 report.pdf', localFile: true } })

      const r = await call(h, 'GET', `/record/${RECORD_ID}/download-link?version=2`, { token: session })

      expect(r.status).to.equal(200)
      expect(r.headers.get('cache-control')).to.equal('no-store')
      const url = new URL(String(r.body.url), h.origin)
      expect(url.pathname).to.equal(`/api/v1/knowledgeBase/record/${RECORD_ID}/download`)
      const claims = jwt.decode(url.searchParams.get('token')!) as Record<string, unknown>
      expect(claims).to.include({ orgId: MEMBER.orgId, userId: MEMBER._id, recordId: RECORD_ID, documentId: 'doc-1', fileName: 'Q3 report.pdf' })
      expect(claims.scopes).to.deep.equal([TokenScopes.RECORD_DOWNLOAD])
      expect(Number(claims.exp) - Number(claims.iat)).to.equal(300)
      const [asked] = h.backend.callsTo('GET', LINK_PATH)
      expect(asked!.headers.authorization).to.equal(`Bearer ${session}`)
      expect(asked!.query.get('version')).to.equal('2')
    })

    const signedBucketLink = 'https://bucket.s3.amazonaws.com/o/doc-1.pdf?X-Amz-Signature=abc'
    const linkClaims = async (fileName: string) => {
      h.backend.on('GET', LINK_PATH, { status: 200, body: { url: null, documentId: 'doc-1', fileName, localFile: true } })
      const r = await call(h, 'GET', `/record/${RECORD_ID}/download-link`, { token: session })
      expect(r.status).to.equal(200)
      return jwt.decode(new URL(String(r.body.url), h.origin).searchParams.get('token')!) as Record<string, unknown>
    }

    // Storage switched between this read and the connector service's: neither link fits, so the stream decides.
    for (const [label, body] of [
      ['a bucket link', { url: signedBucketLink, documentId: 'doc-1', fileName: 'Q3 report.pdf', localFile: false }],
      ['a file it did not check on local storage', { url: null, documentId: 'doc-1', fileName: 'Q3 report.pdf', localFile: false }],
      ['an answer that does not say where it checked', { url: null, documentId: 'doc-1', fileName: 'Q3 report.pdf' }],
    ] as const) {
      it(`on local storage, answers no link when the connector service sent ${label}`, async () => {
        h.backend.on('GET', LINK_PATH, { status: 200, body })

        const r = await call(h, 'GET', `/record/${RECORD_ID}/download-link`, { token: session })

        expect(r.status).to.equal(200)
        expect(r.body).to.deep.equal({ url: null })
      })
    }

    it('on local storage, answers no link for a bucket link that names no stored file', async () => {
      h.backend.on('GET', LINK_PATH, { status: 200, body: { url: signedBucketLink } })

      const r = await call(h, 'GET', `/record/${RECORD_ID}/download-link`, { token: session })

      expect(r.body).to.deep.equal({ url: null })
    })

    for (const [label, fileName] of [['an empty', ''], ['a whitespace-only', '   '], ['a control-characters-only', '\r\n']] as const) {
      it(`puts no file name in the token for ${label} record name (storage then uses the file's own)`, async () => {
        const claims = await linkClaims(fileName)

        expect(claims).to.include({ documentId: 'doc-1' })
        expect(claims).to.not.have.property('fileName')
      })
    }

    it('puts double quotes in the token as _, as the browser saved them on the stream download', async () => {
      expect(await linkClaims(`quotes "double".pdf`)).to.include({ fileName: 'quotes _double_.pdf' })
    })

    it('cuts a record name too long for storage before it goes into the token', async () => {
      const claims = await linkClaims(`${'a'.repeat(3000)}.pdf`)

      expect(claims.fileName).to.equal('a'.repeat(255))
    })

    it('relays a signed bucket link when the switch is on', async () => {
      process.env[KB_DIRECT_DOWNLOAD_ENV] = 'true'
      useBucketStorage()
      const signed = 'https://bucket.s3.amazonaws.com/o/doc-1.pdf?X-Amz-Signature=abc'
      h.backend.on('GET', LINK_PATH, { status: 200, body: { url: signed, documentId: 'doc-1', fileName: 'Q3 report.pdf' } })

      const r = await call(h, 'GET', `/record/${RECORD_ID}/download-link`, { token: session })

      expect(r.status).to.equal(200)
      expect(r.body).to.deep.equal({ url: signed })
    })

    it('with bucket storage and the switch off, answers no link without asking the connector service', async () => {
      useBucketStorage()

      const r = await call(h, 'GET', `/record/${RECORD_ID}/download-link`, { token: session })

      expect(r.status).to.equal(200)
      expect(r.body).to.deep.equal({ url: null })
      expect(h.backend.callsTo('GET', LINK_PATH)).to.have.length(0)
    })

    it('with bucket storage and a mistyped switch on the hardened profile, answers no link instead of failing', async () => {
      const savedHardened = process.env.PIPESHUB_HARDENED
      process.env[KB_DIRECT_DOWNLOAD_ENV] = 'maybe'
      process.env.PIPESHUB_HARDENED = 'true'
      useBucketStorage()
      try {
        const r = await call(h, 'GET', `/record/${RECORD_ID}/download-link`, { token: session })

        expect(r.status).to.equal(200)
        expect(r.body).to.deep.equal({ url: null })
        expect(h.backend.callsTo('GET', LINK_PATH)).to.have.length(0)
      } finally {
        if (savedHardened === undefined) delete process.env.PIPESHUB_HARDENED
        else process.env.PIPESHUB_HARDENED = savedHardened
      }
    })

    it('answers no link for a file the connector service says is not stored (a connector record)', async () => {
      h.backend.on('GET', LINK_PATH, { status: 200, body: { url: null } })

      const r = await call(h, 'GET', `/record/${RECORD_ID}/download-link`, { token: session })

      expect(r.body).to.deep.equal({ url: null })
    })

    it('passes the connector service\'s refusal on and mints nothing', async () => {
      h.backend.on('GET', LINK_PATH, { status: 403, body: { detail: 'You do not have access to this record' } })

      const r = await call(h, 'GET', `/record/${RECORD_ID}/download-link`, { token: session })

      expect(r.status).to.equal(403)
      expect(r.text).to.include('You do not have access to this record')
      expect(r.text).to.not.include('token=')
    })

    it('refuses an OAuth token without kb:read before any call', async () => {
      const r = await call(h, 'GET', `/record/${RECORD_ID}/download-link`, { token: oauthToken(h, MEMBER, 'kb:write') })

      expect(r.status).to.equal(403)
      expect(h.backend.callsTo('GET', LINK_PATH)).to.have.length(0)
    })

    it('needs a session', async () => {
      const r = await call(h, 'GET', `/record/${RECORD_ID}/download-link`)

      expect(r.status).to.equal(401)
      expect(h.backend.callsTo('GET', LINK_PATH)).to.have.length(0)
    })
  })

  describe('downloading through the link', () => {
    it('streams the file from storage as the token\'s user, under the record name, and is never cached', async () => {
      storageAnswers(200, PDF, { 'content-disposition': 'attachment; filename="Q3 report.pdf"' })

      const r = await download(h, RECORD_ID, linkToken({ fileName: 'Q3 report.pdf' }))

      expect(r.status).to.equal(200)
      expect(r.text).to.equal(PDF)
      expect(r.headers.get('cache-control')).to.equal('no-store')
      expect(r.headers.get('referrer-policy')).to.equal('no-referrer')
      expect(r.headers.get('content-disposition')).to.equal('attachment; filename="Q3 report.pdf"')
      const [asked] = h.backend.callsTo('GET', STORAGE_PATH)
      expect(asked!.query.get('fileName')).to.equal('Q3 report.pdf')
      const bearer = jwt.decode(String(asked!.headers.authorization).replace(/^Bearer /, '')) as Record<string, unknown>
      expect(bearer).to.include({ orgId: MEMBER.orgId, userId: MEMBER._id })
    })

    it('passes a byte range to storage and relays its 206', async () => {
      storageAnswers(206, PDF.slice(0, 4), { 'content-range': `bytes 0-3/${PDF.length}`, 'accept-ranges': 'bytes' })

      const r = await download(h, RECORD_ID, linkToken(), { range: 'bytes=0-3' })

      expect(r.status).to.equal(206)
      expect(r.text).to.equal('%PDF')
      expect(r.headers.get('content-range')).to.equal(`bytes 0-3/${PDF.length}`)
      expect(h.backend.callsTo('GET', STORAGE_PATH)[0]!.headers.range).to.equal('bytes=0-3')
    })

    it('passes a resume\'s If-Range to storage, so a changed file comes back whole', async () => {
      storageAnswers(200, PDF)

      const r = await download(h, RECORD_ID, linkToken(), { range: 'bytes=4-', 'if-range': '"old-tag"' })

      expect(r.status).to.equal(200)
      expect(r.text).to.equal(PDF)
      const [asked] = h.backend.callsTo('GET', STORAGE_PATH)
      expect(asked!.headers.range).to.equal('bytes=4-')
      expect(asked!.headers['if-range']).to.equal('"old-tag"')
    })

    const refused: Array<[string, () => string, string]> = [
      ['an expired link', () => linkToken({}, -10), RECORD_ID],
      ['a link for another record', () => linkToken(), OTHER_RECORD],
      ['a link without its file', () => linkToken({ documentId: undefined }), RECORD_ID],
      ['a link without its org', () => linkToken({ orgId: undefined }), RECORD_ID],
      ['a link signed with the service key', () => jwt.sign({ orgId: MEMBER.orgId, userId: MEMBER._id, recordId: RECORD_ID, documentId: 'doc-1', scopes: [TokenScopes.RECORD_DOWNLOAD] }, SCOPED_JWT_SECRET, { expiresIn: 300 }), RECORD_ID],
      ['a password-reset token', () => linkToken({ scopes: [TokenScopes.PASSWORD_RESET] }), RECORD_ID],
      ['a sign-in session token', () => session, RECORD_ID],
    ]
    for (const [name, token, recordId] of refused) {
      it(`refuses ${name} without reaching storage`, async () => {
        storageAnswers(200, PDF)

        const r = await download(h, recordId, token())

        expect(r.status).to.equal(401)
        expect(h.backend.callsTo('GET', STORAGE_PATH)).to.have.length(0)
      })
    }

    it('refuses a request with no token', async () => {
      const r = await call(h, 'GET', `/record/${RECORD_ID}/download`)

      expect(r.status).to.equal(400)
      expect(h.backend.callsTo('GET', STORAGE_PATH)).to.have.length(0)
    })

    it('answers 404 when the file is no longer in storage', async () => {
      h.backend.on('GET', STORAGE_PATH, { status: 404, body: { error: { message: 'Document not found' } } })

      const r = await download(h, RECORD_ID, linkToken())

      expect(r.status).to.equal(404)
    })

    for (const status of [400, 409, 503]) {
      it(`releases storage's unread ${status} answer instead of leaving its connection open`, async () => {
        const body = new PassThrough()
        body.end(JSON.stringify({ error: { message: 'refused' } }))
        const refusal = Object.assign(new Error(`Request failed with status code ${status}`), {
          isAxiosError: true,
          response: { status, data: body, headers: {} },
        })
        sinon.stub(axios, 'get').rejects(refusal)

        const r = await download(h, RECORD_ID, linkToken())

        expect(r.status).to.be.at.least(400)
        expect(body.destroyed).to.equal(true)
      })
    }
  })

  it('never writes the link token to a log line', async () => {
    const records = captureLogRecords()
    const middlewareLogger = (ErrorMiddleware as any).logger
    // Another file may have replaced the root since ErrorMiddleware took its logger at load.
    ;(ErrorMiddleware as any).logger = Logger.getInstance({ service: 'ErrorMiddleware' })
    try {
      h.backend.on('GET', LINK_PATH, { status: 200, body: { url: null, documentId: 'doc-1', fileName: 'Q3 report.pdf', localFile: true } })
      storageAnswers(200, PDF)
      const linkRequest = newRequestId('kb-download-link')
      const link = await call(h, 'GET', `/record/${RECORD_ID}/download-link`, { token: session, headers: { 'x-request-id': linkRequest } })
      const url = new URL(String(link.body.url), h.origin)
      const token = url.searchParams.get('token')!
      const ok = newRequestId('kb-download-ok')
      const refusedId = newRequestId('kb-download-refused')
      expect((await download(h, RECORD_ID, token, { 'x-request-id': ok })).status).to.equal(200)
      expect((await download(h, OTHER_RECORD, token, { 'x-request-id': refusedId })).status).to.equal(401)

      const ids = [linkRequest, ok, refusedId]
      const ended = () => ids.every((id) => recordsOf(records, id).some((l) => l.message === 'http.request.end'))
      const deadline = Date.now() + 5000
      while (Date.now() < deadline && !ended()) await new Promise((resolve) => setImmediate(resolve))
      expect(ended(), 'every request wrote its access line').to.equal(true)

      const lines = ids.flatMap((id) => recordsOf(records, id))
      const text = JSON.stringify(lines, (_k, v: unknown) => (v instanceof Error ? { message: v.message, stack: v.stack, cause: String((v as any).cause) } : v))
      expect(text).to.not.include(token)
      expect(text).to.not.include(token.split('.')[2]!)
    } finally {
      ;(ErrorMiddleware as any).logger = middlewareLogger
    }
  })
})
