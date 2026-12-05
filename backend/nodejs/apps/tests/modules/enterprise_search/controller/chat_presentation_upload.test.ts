import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import mongoose from 'mongoose'
import { EventEmitter } from 'events'
import { readFileSync } from 'fs'
import { join } from 'path'
import yaml from 'js-yaml'
import {
  CHAT_ATTACHMENT_UPLOAD_MAX_BYTES,
  CHAT_ATTACHMENT_MAX_REQUEST_BYTES,
  resolveChatAttachmentMimeType,
  uploadChatAttachments,
  uploadChatAttachmentsInternal,
} from '../../../../src/modules/enterprise_search/controller/es_controller'
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command'
import * as upstream from '../../../../src/libs/http/upstream-call'
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config'
import { ErrorMiddleware } from '../../../../src/libs/middlewares/error.middleware'

const PPTX = 'application/vnd.openxmlformats-officedocument.presentationml.presentation'
const PPT = 'application/vnd.ms-powerpoint'
const MIB = 1024 * 1024
const USER = {
  userId: new mongoose.Types.ObjectId('507f1f77bcf86cd799439011'),
  orgId: new mongoose.Types.ObjectId('507f1f77bcf86cd799439012'),
}
const APP_CONFIG: any = {
  aiBackend: 'http://localhost:8000',
  connectorBackend: 'http://localhost:8088',
  cmBackend: 'http://localhost:3001',
  iamBackend: 'http://localhost:3001',
}

function file(originalname: string, mimetype: string, size = 16): any {
  return { originalname, mimetype, size, buffer: Buffer.alloc(Math.min(size, 16)) }
}

function request(files: any[]): any {
  return { headers: { authorization: 'Bearer t' }, body: {}, files, user: USER, on: sinon.stub() }
}

/** A response that is an emitter, as Express's is: `close` before `finish` is a client that left. */
function response(): any {
  const res: any = new EventEmitter()
  res.writableFinished = false
  res.status = sinon.stub().returns(res)
  res.json = sinon.stub().callsFake(() => {
    res.writableFinished = true
    return res
  })
  return res
}

describe('chat attachments: PowerPoint decks', () => {
  beforeEach(() => registerAppUpstreams(APP_CONFIG))
  afterEach(() => {
    sinon.restore()
    upstream.registerUpstreams({})
  })

  describe('resolveChatAttachmentMimeType', () => {
    it('accepts a .pptx and a .ppt by their own types', () => {
      expect(resolveChatAttachmentMimeType({ mimetype: PPTX, originalname: 'd.pptx' })).to.equal(PPTX)
      expect(resolveChatAttachmentMimeType({ mimetype: PPT, originalname: 'd.ppt' })).to.equal(PPT)
    })

    it('stores the aliases browsers and Slack send as the canonical type', () => {
      for (const alias of ['application/x-mspowerpoint', 'application/powerpoint', 'application/x-ppt', 'APPLICATION/X-PPT']) {
        expect(resolveChatAttachmentMimeType({ mimetype: alias, originalname: 'd.ppt' }), alias).to.equal(PPT)
      }
      expect(resolveChatAttachmentMimeType({ mimetype: `${PPTX}+xml`, originalname: 'd.pptx' })).to.equal(PPTX)
    })

    it('reads a generic content type by the extension', () => {
      expect(resolveChatAttachmentMimeType({ mimetype: 'application/octet-stream', originalname: 'D.PPTX' })).to.equal(PPTX)
      expect(resolveChatAttachmentMimeType({ mimetype: '', originalname: 'old.ppt' })).to.equal(PPT)
    })

    it('still refuses the formats a deck is not read in', () => {
      for (const name of ['macro.pptm', 'keynote.key', 'show.ppsx', 'template.potx']) {
        expect(resolveChatAttachmentMimeType({ mimetype: 'application/octet-stream', originalname: name }), name).to.equal(null)
      }
      expect(
        resolveChatAttachmentMimeType({ mimetype: 'application/vnd.ms-powerpoint.presentation.macroEnabled.12', originalname: 'm.pptm' }),
      ).to.equal(null)
    })

    it('refuses a show or template a browser labels with the PowerPoint type, as under a generic type', () => {
      for (const name of ['show.pps', 'template.pot', 'addin.ppa', 'SHOW.PPS']) {
        for (const mimetype of [PPT, 'application/x-mspowerpoint', 'application/octet-stream']) {
          expect(resolveChatAttachmentMimeType({ mimetype, originalname: name }), `${name} ${mimetype}`).to.equal(null)
        }
      }
      // The bytes, not the name, decide which reader runs: a .pptx labelled as a .ppt is still a deck.
      expect(resolveChatAttachmentMimeType({ mimetype: PPT, originalname: 'd.pptx' })).to.equal(PPT)
      expect(resolveChatAttachmentMimeType({ mimetype: PPT, originalname: 'deck' })).to.equal(PPT)
    })
  })

  describe('uploadChatAttachments', () => {
    it('names PowerPoint among the supported types when it refuses a file', async () => {
      const next = sinon.stub()
      await uploadChatAttachments(APP_CONFIG)(request([file('x.zip', 'application/zip')]), response(), next)

      expect(next.firstCall.args[0].message).to.include('PPTX, PPT')
    })

    it('forwards a deck of up to 25 MB as its canonical type', async () => {
      let sent: any
      sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(function (this: any) {
        sent = JSON.parse(this.body).attachments[0]
        return Promise.resolve({ statusCode: 200, data: { attachments: [] } } as any)
      })
      const next = sinon.stub()

      await uploadChatAttachments(APP_CONFIG)(
        request([file('deck.ppt', 'application/x-mspowerpoint', 25 * MIB)]), response(), next,
      )

      expect(next.called).to.be.false
      expect(sent.mimeType).to.equal(PPT)
    })

    it('refuses a deck over 25 MB, and any other file over 5 MB, by the bytes received', async () => {
      const execute = sinon.stub(AIServiceCommand.prototype, 'execute')
      for (const [f, limit] of [
        [file('deck.pptx', PPTX, 25 * MIB + 1), 25],
        [file('report.pdf', 'application/pdf', 5 * MIB + 1), 5],
      ] as const) {
        const next = sinon.stub()
        await uploadChatAttachments(APP_CONFIG)(request([f]), response(), next)

        const error = next.firstCall.args[0]
        expect(error.statusCode ?? error.status ?? error.code).to.be.oneOf([413, 'PAYLOAD_TOO_LARGE'])
        expect(error.message).to.equal(
          `${f.originalname} is larger than the ${limit} MB a file attached to a message can be. Attach a smaller file, or add it to a knowledge base.`,
        )
      }
      expect(execute.called).to.be.false
    })

    it('refuses an upload past the total the query service takes, before calling it', async () => {
      const execute = sinon.stub(AIServiceCommand.prototype, 'execute')
      const next = sinon.stub()

      await uploadChatAttachments(APP_CONFIG)(
        request([file('a.pptx', PPTX, 25 * MIB), file('b.pptx', PPTX, 25 * MIB), file('c.txt', 'text/plain', 1)]),
        response(),
        next,
      )

      expect(next.firstCall.args[0].message).to.include('too large to upload together')
      expect(execute.called).to.be.false
    })

    it('stops the query service call when the client goes away before the answer', async () => {
      let signal: AbortSignal | undefined
      const res = response()
      sinon.stub(upstream, 'upstreamFetch').callsFake((_url: any, init: any) => {
        signal = init.signal
        res.emit('close')
        return new Promise((_resolve, reject) => {
          if (init.signal.aborted) reject(init.signal.reason as Error)
          init.signal.addEventListener('abort', () => reject(init.signal.reason as Error))
        })
      })
      const next = sinon.stub()

      await uploadChatAttachments(APP_CONFIG)(request([file('deck.pptx', PPTX)]), res, next)

      expect(signal?.aborted).to.be.true
      expect(res.json.called).to.be.false
    })

    it('does not abort a call whose answer was sent', async () => {
      let signal: AbortSignal | undefined
      sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(function (this: any) {
        signal = this.signal
        return Promise.resolve({ statusCode: 200, data: {} } as any)
      })
      const res = response()

      await uploadChatAttachments(APP_CONFIG)(request([file('deck.pptx', PPTX)]), res, sinon.stub())
      res.emit('close')

      expect(signal?.aborted).to.be.false
    })
  })

  describe('uploadChatAttachmentsInternal', () => {
    it('holds the same per-type caps, and the client leaving stops the call', async () => {
      const next = sinon.stub()
      await uploadChatAttachmentsInternal(APP_CONFIG)(request([file('report.pdf', 'application/pdf', 6 * MIB)]), response(), next)
      expect(next.firstCall.args[0].message).to.include('larger than the 5 MB')

      let signal: AbortSignal | undefined
      sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(function (this: any) {
        signal = this.signal
        return Promise.resolve({ statusCode: 200, data: {} } as any)
      })
      await uploadChatAttachmentsInternal(APP_CONFIG)(request([file('deck.pptx', PPTX, 20 * MIB)]), response(), sinon.stub())
      expect(signal).to.be.instanceOf(AbortSignal)
    })
  })

  it('lets multer through a 25 MB file, and a request no larger than the total', () => {
    expect(CHAT_ATTACHMENT_UPLOAD_MAX_BYTES).to.equal(25 * MIB)
    expect(CHAT_ATTACHMENT_MAX_REQUEST_BYTES).to.equal(50 * MIB)
  })
})

describe('chat attachments: caps by canonical type', () => {
  afterEach(() => sinon.restore())

  it('lets an alias-labelled deck through the internal route at the deck cap', async () => {
    registerAppUpstreams(APP_CONFIG)
    let sent = false
    sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(() => {
      sent = true
      return Promise.resolve({ statusCode: 200, data: {} } as any)
    })
    const next = sinon.stub()

    await uploadChatAttachmentsInternal(APP_CONFIG)(
      request([file('old.ppt', 'application/x-mspowerpoint', 20 * MIB)]), response(), next,
    )

    expect(next.called).to.be.false
    expect(sent).to.be.true
    upstream.registerUpstreams({})
  })

  it('does not report an upload the client abandoned as an error', async () => {
    registerAppUpstreams(APP_CONFIG)
    const res = response()
    sinon.stub(upstream, 'upstreamFetch').callsFake((_url: any, init: any) => {
      res.emit('close')
      return Promise.reject(init.signal.reason as Error)
    })
    const next = sinon.stub()

    await uploadChatAttachments(APP_CONFIG)(request([file('deck.pptx', PPTX)]), res, next)

    expect(next.called).to.be.false
    upstream.registerUpstreams({})
  })
})

describe('chat attachments: the documented error bodies', () => {
  const SPEC = join(__dirname, '..', '..', '..', '..', 'src', 'modules', 'api-docs', 'pipeshub-openapi.yaml')
  const UPLOADS = ['/conversations/attachments/upload', '/agents/{agentKey}/conversations/attachments/upload']

  it('documents every refusal of an upload with the envelope the error middleware sends', () => {
    const spec: any = yaml.load(readFileSync(SPEC, 'utf8'))
    for (const path of UPLOADS) {
      const responses = spec.paths[path].post.responses
      for (const [status, answer] of Object.entries<any>(responses)) {
        if (status.startsWith('2') || answer.$ref) continue
        const schema = answer.content?.['application/json']?.schema
        if (!schema) continue
        expect(schema, `${path} ${status}`).to.deep.equal({ $ref: '#/components/schemas/ErrorResponse' })
      }
      // The statuses a query service refusal reaches the client with.
      for (const status of ['400', '413', '422', '502', '503']) {
        expect(responses, `${path} ${status}`).to.have.property(status)
      }
    }
  })
})

describe('chat attachments: a refusal the query service sends', () => {
  const BUSY = "deck.pptx wasn't attached because other presentations are being read right now. Try again in a minute."
  // The query service's other 503 sentences for an upload (presentations.py, documents.py, chatbot.py), word for word.
  const OTHER_503 = [
    "deck.pptx wasn't attached because presentations can't be read on this server right now. Try again later, or attach it as a PDF.",
    "report.docx wasn't attached because other documents are being read right now. Try again in a minute.",
    "report.docx wasn't attached because documents can't be read on this server right now. Try again later, or attach it as a PDF.",
    "We couldn't upload these files. Please try again; if it keeps failing, contact your admin.",
  ]
  const HEAVY = "deck.pptx is too large or complex to read right now, so it wasn't attached. Try again, or split it into smaller files and attach those."

  beforeEach(() => registerAppUpstreams(APP_CONFIG))
  afterEach(() => {
    sinon.restore()
    upstream.registerUpstreams({})
  })

  /** What the client receives: the route's own answer, or the error middleware's for what it passed on. */
  async function answer(route: typeof uploadChatAttachments, status: number, body: unknown): Promise<{ status: number; body: any }> {
    sinon.stub(upstream, 'upstreamFetch').resolves(
      new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } }),
    )
    const res = response()
    const next = sinon.stub()
    await route(APP_CONFIG)(request([file('deck.pptx', PPTX)]), res, next)
    if (res.json.called) return { status: res.status.firstCall.args[0], body: res.json.firstCall.args[0] }

    let sent: any
    let code = 0
    const out: any = {
      headersSent: false,
      status: (s: number) => { code = s; return out },
      json: (payload: unknown) => { sent = payload; return out },
      send: () => out,
      setHeader: () => out,
      getHeader: () => undefined,
    }
    const req: any = { headers: {}, path: '/t', method: 'POST', query: {}, params: {}, get: () => undefined }
    const middleware = ErrorMiddleware as unknown as { logger: Record<string, sinon.SinonStub> }
    const original = middleware.logger
    middleware.logger = { error: sinon.stub(), warn: sinon.stub(), info: sinon.stub(), debug: sinon.stub() }
    try {
      ErrorMiddleware.handleError()(next.firstCall.args[0], req, out, sinon.stub())
    } finally {
      middleware.logger = original
    }
    return { status: code, body: sent }
  }

  for (const route of [uploadChatAttachments, uploadChatAttachmentsInternal]) {
    it(`${route.name}: answers a deck the query service is too busy to read in ErrorResponse, in its words`, async () => {
      const got = await answer(route, 503, { detail: BUSY })

      expect(got.status).to.equal(503)
      expect(got.body).to.not.have.property('detail')
      expect(got.body.error.message).to.equal(BUSY)
      expect(got.body.error.code).to.equal('HTTP_SERVICE_UNAVAILABLE')
    })

    it(`${route.name}: answers a deck too heavy to read in ErrorResponse, in its words`, async () => {
      const got = await answer(route, 422, { detail: HEAVY })

      expect(got.status).to.equal(422)
      expect(got.body).to.not.have.property('detail')
      expect(got.body.error.message).to.equal(HEAVY)
      expect(got.body.error.code).to.equal('HTTP_UNPROCESSABLE_ENTITY')
    })
  }

  for (const words of OTHER_503) {
    it(`keeps the query service's 503 words: ${words.slice(0, 40)}...`, async () => {
      const got = await answer(uploadChatAttachments, 503, { detail: words })

      expect(got.status).to.equal(503)
      expect(got.body.error.message).to.equal(words)
    })
  }

  it('does not repeat a 503 whose words are not one the reader was written', async () => {
    const got = await answer(uploadChatAttachments, 503, { detail: 'redis at 10.0.0.4:6379 refused' })

    expect(got.status).to.equal(503)
    expect(got.body.error.message).to.not.include('10.0.0.4')
  })

  it('keeps a known 503 sentence only behind a file name, not a page of text', async () => {
    const padded = await answer(uploadChatAttachments, 503, {
      detail: `${'x'.repeat(600)} wasn't attached because other presentations are being read right now. Try again in a minute.`,
    })
    expect(padded.body.error.message).to.not.include('xxxx')
  })

  it('answers a failure inside the query service 502, without its words', async () => {
    const got = await answer(uploadChatAttachments, 500, { detail: 'Traceback: KeyError at chatbot.py:1040' })

    expect(got.status).to.equal(502)
    expect(got.body.error.code).to.equal('HTTP_BAD_GATEWAY')
    expect(got.body.error.message).to.not.include('Traceback')
  })
})
