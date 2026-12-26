// The skills upload routes end to end over a socket: the real skills router (auth stand-in, scope check, rate
// limiter, path guard, multer to disk) and the real ErrorMiddleware. A refused upload is 413 (past a limit) or 400
// (sent wrong), never 500, and nothing reaches the skills service.
import 'reflect-metadata'
import { once } from 'events'
import { readdirSync } from 'fs'
import { tmpdir } from 'os'
import { AddressInfo } from 'net'
import { randomUUID } from 'crypto'
import express from 'express'
import axios from 'axios'
import { expect } from 'chai'
import sinon from 'sinon'
import { ErrorMiddleware } from '../../../../src/libs/middlewares/error.middleware'
import { UnauthorizedError } from '../../../../src/libs/errors/http.errors'
import { createSkillsRouter } from '../../../../src/modules/skills/routes/skills.routes'

const MiB = 1024 * 1024
const FILE_CAP = 25 * MiB
const ARCHIVE_CAP = 50 * MiB
const TOO_LARGE = "The upload is too large: a file, or the number of files or fields, is over this route's limit."
const UNREADABLE = 'The upload could not be read. Send it as multipart/form-data with the expected file field.'

type Answer = { status: number; body: any; text: string }

function app(): express.Express {
  const authMiddleware = {
    // As the real one: no bearer token is a 401; a token names the caller (one per request, so no test meets
    // another's rate limit).
    authenticate: (req: any, _res: any, next: any) => {
      if (!req.headers.authorization) {
        next(new UnauthorizedError('No token provided'))
        return
      }
      req.user = { userId: String(req.headers['x-test-user'] || randomUUID()), orgId: 'org-1' }
      next()
    },
  }
  const container: any = {
    get: (key: string) =>
      key === 'AppConfig' ? { aiBackend: 'http://ai:8000' } : key === 'AuthMiddleware' ? authMiddleware : undefined,
    isBound: () => false,
  }
  const a = express()
  a.use('/api/v1/skills', createSkillsRouter(container))
  a.use(ErrorMiddleware.handleError())
  return a
}

const file = (field: string, size: number, name = 'f.bin'): FormData => {
  const form = new FormData()
  form.append(field, new Blob([Buffer.alloc(size, 'a')]), name)
  return form
}

const uploadDirs = (): string[] => readdirSync(tmpdir()).filter((n) => n.startsWith('pipeshub-upload-'))

describe('skills upload routes over HTTP', () => {
  let base: string
  let close: () => void
  let put: sinon.SinonStub
  let post: sinon.SinonStub
  let originalLogger: unknown

  before(async () => {
    const server = app().listen(0, '127.0.0.1')
    await once(server, 'listening')
    base = `http://127.0.0.1:${(server.address() as AddressInfo).port}/api/v1/skills`
    close = () => server.close()
  })
  after(() => close())

  beforeEach(() => {
    originalLogger = (ErrorMiddleware as any).logger
    ;(ErrorMiddleware as any).logger = { error: sinon.stub(), warn: sinon.stub(), info: sinon.stub(), debug: sinon.stub() }
    put = sinon.stub(axios, 'put').resolves({ status: 200, data: { status: 'success' } })
    post = sinon.stub(axios, 'post').resolves({ status: 201, data: { name: 'deck' } })
  })
  afterEach(() => {
    ;(ErrorMiddleware as any).logger = originalLogger
    sinon.restore()
  })

  async function send(method: string, path: string, body?: FormData, headers: Record<string, string> = {}): Promise<Answer> {
    const r = await fetch(`${base}${path}`, { method, body, headers: { authorization: 'Bearer t', ...headers } })
    const text = await r.text()
    let parsed: any = text
    try {
      parsed = JSON.parse(text)
    } catch {
      /* not JSON */
    }
    return { status: r.status, body: parsed, text }
  }

  describe('PUT /:name/resource/file', () => {
    it('forwards a file of exactly 25 MiB', async () => {
      const r = await send('PUT', '/deck/resource/file?path=assets%2Fbig.bin', file('file', FILE_CAP))
      expect(r.status).to.equal(200)
      expect(put.calledOnce).to.equal(true)
      expect(put.firstCall.args[0]).to.equal('http://ai:8000/api/v1/skills/deck/resource/file')
      expect(put.firstCall.args[2].params).to.deep.equal({ path: 'assets/big.bin' })
    })

    it('answers one byte past 25 MiB with 413 naming the file, and sends nothing on', async () => {
      const r = await send('PUT', '/deck/resource/file?path=a.bin', file('file', FILE_CAP + 1, 'big.pdf'))
      expect(r.status).to.equal(413)
      expect(r.body.error).to.include({ code: 'HTTP_PAYLOAD_TOO_LARGE', message: 'big.pdf: too large (limit 25 MB)' })
      expect(put.called).to.equal(false)
    })

    it('answers a file under another field name with 400, without naming it', async () => {
      const r = await send('PUT', '/deck/resource/file?path=a.bin', file('upload', 3))
      expect(r.status).to.equal(400)
      expect(r.body.error.message).to.equal(UNREADABLE)
      expect(r.text).to.not.include('upload"')
      expect(put.called).to.equal(false)
    })

    it('answers two files with 413 and the generic limit message', async () => {
      const form = file('file', 3)
      form.append('file', new Blob([Buffer.from('b')]), 'g.bin')
      const r = await send('PUT', '/deck/resource/file?path=a.bin', form)
      expect(r.status).to.equal(413)
      expect(r.body.error.message).to.equal(TOO_LARGE)
      expect(put.called).to.equal(false)
    })

    it('answers a request without a file with 400', async () => {
      const form = new FormData()
      form.append('note', 'no file here')
      const r = await send('PUT', '/deck/resource/file?path=a.bin', form)
      expect(r.status).to.equal(400)
      expect(r.body.detail).to.equal("A file upload is required (field 'file')")
      expect(put.called).to.equal(false)
    })

    it('answers an unsafe skill name with 400 before the body is stored', async () => {
      const before = uploadDirs()
      const r = await send('PUT', '/..%2F/resource/file?path=a.bin', file('file', 3))
      expect(r.status).to.equal(400)
      expect(put.called).to.equal(false)
      expect(uploadDirs()).to.deep.equal(before)
    })

    it('removes its temporary folder once answered', async () => {
      const before = uploadDirs()
      await send('PUT', '/deck/resource/file?path=a.bin', file('file', 3))
      await send('PUT', '/deck/resource/file?path=a.bin', file('file', FILE_CAP + 1))
      expect(uploadDirs()).to.deep.equal(before)
    })
  })

  describe('POST /import/upload/save', () => {
    it('answers an archive one byte past 50 MiB with 413, and sends nothing on', async () => {
      const r = await send('POST', '/import/upload/save?digest=sha256%3Aa', file('file', ARCHIVE_CAP + 1, 'deck.zip'))
      expect(r.status).to.equal(413)
      expect(r.body.error.message).to.equal('deck.zip: too large (limit 50 MB)')
      expect(post.called).to.equal(false)
    })

    it('forwards the archive with the digest and name from the query', async () => {
      const r = await send('POST', '/import/upload/save?digest=sha256%3Aa&name=deck', file('file', 10, 'deck.zip'))
      expect(r.status).to.equal(201)
      expect(post.firstCall.args[0]).to.equal('http://ai:8000/api/v1/skills/import/upload/save')
      expect(post.firstCall.args[2].params).to.deep.equal({ digest: 'sha256:a', name: 'deck' })
    })
  })

  describe('POST /with-files', () => {
    const PAYLOAD = JSON.stringify({ name: 'deck', description: 'Builds decks', body: 'Use it.' })
    const create = (files: Array<[string, number]>, fields: Record<string, string> = {}): FormData => {
      const form = new FormData()
      form.append('payload', PAYLOAD)
      form.append('paths', JSON.stringify(files.map(([p]) => p)))
      for (const [key, value] of Object.entries(fields)) form.append(key, value)
      for (const [p, size] of files) form.append('files', new Blob([Buffer.alloc(size, 'a')]), p.split('/').pop())
      return form
    }

    it('forwards the skill and its files in one request', async () => {
      const r = await send('POST', '/with-files', create([['notes.md', 5], ['assets/big.bin', FILE_CAP]]))
      expect(r.status).to.equal(201)
      expect(post.calledOnce).to.equal(true)
      expect(post.firstCall.args[0]).to.equal('http://ai:8000/api/v1/skills/with-files')
    })

    it('answers a file one byte past 25 MiB with 413 naming the file, and sends nothing on', async () => {
      const r = await send('POST', '/with-files', create([['notes.md', 5], ['big.bin', FILE_CAP + 1]]))
      expect(r.status).to.equal(413)
      expect(r.body.error).to.include({ code: 'HTTP_PAYLOAD_TOO_LARGE', message: 'big.bin: too large (limit 25 MB)' })
      expect(post.called).to.equal(false)
    })

    it('names the file past the limit when other files follow it', async () => {
      const r = await send('POST', '/with-files', create([['big.bin', FILE_CAP + 1], ['notes.md', 5], ['later.md', 5]]))
      expect(r.status).to.equal(413)
      expect(r.body.error).to.include({ code: 'HTTP_PAYLOAD_TOO_LARGE', message: 'big.bin: too large (limit 25 MB)' })
      expect(post.called).to.equal(false)
    })

    it('answers 501 files with 413', async () => {
      const files = Array.from({ length: 501 }, (_, i): [string, number] => [`f${i}.md`, 1])
      const r = await send('POST', '/with-files', create(files))
      expect(r.status).to.equal(413)
      expect(post.called).to.equal(false)
    })

    it('answers a request past 66 MiB with 413, though each file is under its cap', async () => {
      const MiBs = 23 * MiB
      const r = await send('POST', '/with-files', create([['a.bin', MiBs], ['b.bin', MiBs], ['c.bin', MiBs]]))
      expect(r.status).to.equal(413)
      expect(post.called).to.equal(false)
    })

    it('answers a field it does not take with 413', async () => {
      const r = await send('POST', '/with-files', create([['a.md', 1]], { extra: 'x' }))
      expect(r.status).to.equal(413)
      expect(post.called).to.equal(false)
    })

    it('answers a file under another field name with 400, without naming it', async () => {
      const form = create([])
      form.append('upload', new Blob([Buffer.from('a')]), 'a.md')
      const r = await send('POST', '/with-files', form)
      expect(r.status).to.equal(400)
      expect(r.body.error.message).to.equal(UNREADABLE)
      expect(post.called).to.equal(false)
    })

    it('answers a request without a payload with 400', async () => {
      const form = new FormData()
      form.append('files', new Blob([Buffer.from('a')]), 'a.md')
      const r = await send('POST', '/with-files', form)
      expect(r.status).to.equal(400)
      expect(post.called).to.equal(false)
    })

    it('removes its temporary folder once answered', async () => {
      const before = uploadDirs()
      await send('POST', '/with-files', create([['a.md', 3], ['b.md', 3]]))
      await send('POST', '/with-files', create([['a.md', 3], ['big.bin', FILE_CAP + 1]]))
      expect(uploadDirs()).to.deep.equal(before)
    })

    it('admits 10 creates a minute per user, in a bucket apart from file uploads', async () => {
      const headers = { 'x-test-user': `limit-${randomUUID()}` }
      const creates: number[] = []
      for (let i = 0; i < 11; i += 1) {
        creates.push((await send('POST', '/with-files', create([['a.md', 1]]), headers)).status)
      }
      expect(creates.slice(0, 10).every((s) => s < 400)).to.equal(true)
      expect(creates[10]).to.equal(429)
      // The creates used up their own allowance only: the same user still uploads files.
      expect((await send('PUT', '/deck/resource/file?path=a.md', file('file', 1), headers)).status).to.be.below(400)
    })

    it('is not refused once file uploads used up their allowance', async () => {
      const headers = { 'x-test-user': `limit-${randomUUID()}` }
      const uploads: number[] = []
      for (let i = 0; i < 61; i += 1) {
        uploads.push((await send('PUT', '/deck/resource/file?path=a.md', file('file', 1), headers)).status)
      }
      expect(uploads[60]).to.equal(429)
      expect((await send('POST', '/with-files', create([['a.md', 1]]), headers)).status).to.be.below(400)
    })
  })

  describe('without a bearer token', () => {
    for (const [method, path] of [
      ['POST', '/import/npm/save?digest=x'],
      ['POST', '/import/url/save?digest=x'],
      ['POST', '/import/upload/save?digest=x'],
      ['PUT', '/deck/resource/file?path=a.bin'],
      ['POST', '/with-files'],
      ['GET', '/deck/resource?path=a.bin'],
    ] as const) {
      it(`${method} ${path.split('?')[0]} is 401 and stores nothing`, async () => {
        const before = uploadDirs()
        const request = sinon.stub(axios, 'request').resolves({ status: 200, data: {}, headers: {} })
        const body = method === 'GET' ? undefined : file('file', 3)
        const r = await fetch(`${base}${path}`, { method, body })
        expect(r.status).to.equal(401)
        expect(put.called || post.called || request.called).to.equal(false)
        expect(uploadDirs()).to.deep.equal(before)
      })
    }
  })
})
