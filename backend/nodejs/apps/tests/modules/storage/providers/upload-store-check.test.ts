import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import http from 'http'
import { AddressInfo } from 'net'
import AmazonS3Adapter, {
  forgetUploadStoreChecks,
} from '../../../../src/modules/storage/providers/s3.provider'
import { Logger } from '../../../../src/libs/services/logger.service'

/** How the stand-in store treats a copy header the signature does not cover. */
type Behaviour = 'copies' | 'answers-copy' | 'refuses' | 'ignores' | 'down' | 'throttles' | 'never-deletes' | 'rejects'

describe('Signed uploads: a store is tested before it is given upload links', () => {
  const saved = { ...process.env }
  const objects = new Map<string, Buffer>()
  let requests: string[]
  let behaviour: Behaviour
  let server: http.Server
  let endpoint: string
  let warnings: string[]

  before(async () => {
    server = http.createServer((req, res) => {
      const chunks: Buffer[] = []
      req.on('data', (chunk: Buffer) => chunks.push(chunk))
      req.on('end', () => {
        const key = decodeURIComponent(new URL(req.url ?? '/', 'http://store').pathname)
        const source = req.headers['x-amz-copy-source']
        requests.push(`${req.method} ${key}${source === undefined ? '' : ' (copy)'}`)
        const answer = (status: number, body: Buffer | string = ''): void => {
          res.writeHead(status, { 'Content-Length': String(Buffer.byteLength(body)) })
          res.end(body)
        }
        if (req.method === 'PUT' && source !== undefined) {
          if (behaviour === 'down') return answer(500)
          if (behaviour === 'throttles') return answer(429)
          if (behaviour === 'refuses') return answer(403, '<Error><Code>AccessDenied</Code></Error>')
          if (behaviour === 'copies') {
            objects.set(key, objects.get(decodeURIComponent(String(source))) as Buffer)
            return answer(200)
          }
          if (behaviour === 'answers-copy') return answer(200, '<CopyObjectResult></CopyObjectResult>')
        }
        if (req.method === 'PUT' && behaviour === 'rejects') {
          return answer(403, '<Error><Code>AccessDenied</Code><Message>no access for user alice</Message></Error>')
        }
        if (req.method === 'PUT') {
          objects.set(key, Buffer.concat(chunks))
          return answer(200)
        }
        if (req.method === 'DELETE') {
          if (behaviour === 'never-deletes') return undefined
          objects.delete(key)
          return answer(204)
        }
        const found = objects.get(key)
        return found === undefined ? answer(404) : answer(200, found)
      })
    })
    await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve))
    endpoint = `http://127.0.0.1:${(server.address() as AddressInfo).port}`
  })

  after(async () => {
    server.closeAllConnections()
    await new Promise<void>((resolve) => server.close(() => resolve()))
  })

  beforeEach(() => {
    requests = []
    warnings = []
    objects.clear()
    forgetUploadStoreChecks()
    for (const name of Object.keys(process.env)) {
      if (name.startsWith('PIPESHUB_STORAGE_S3_') || name.startsWith('AWS_')) delete process.env[name]
    }
    process.env.PIPESHUB_STORAGE_S3_ENDPOINT = endpoint
    process.env.PIPESHUB_STORAGE_S3_FORCE_PATH_STYLE = 'true'
    sinon.stub(Logger.prototype, 'warn').callsFake((message: unknown) => {
      warnings.push(String(message))
    })
  })

  afterEach(() => {
    sinon.restore()
    for (const name of Object.keys(process.env)) if (!(name in saved)) delete process.env[name]
    Object.assign(process.env, saved)
  })

  const sign = (): Promise<string> =>
    new AmazonS3Adapter({ accessKeyId: 'k', secretAccessKey: 's', region: 'us-east-1', bucket: 'files' })
      .signObjectUrl('org/key', {
        method: 'PUT',
        contentType: 'application/pdf',
        contentLength: 3,
        sha256: 'a'.repeat(64),
        expiresInSeconds: 900,
        uploadLink: true,
      })
      .then(
        () => 'signed',
        (error: unknown) => (error as Error).constructor.name,
      )

  for (const good of ['refuses', 'ignores'] as const) {
    it(`signs for a store that ${good} the header, testing it once`, async () => {
      behaviour = good

      expect(await sign()).to.equal('signed')
      const seen = requests.length
      expect(await sign()).to.equal('signed')

      expect(requests.length).to.equal(seen)
      expect(objects.size).to.equal(0)
      expect(warnings.join()).to.not.contain('signed headers')
    })
  }

  for (const bad of ['copies', 'answers-copy'] as const) {
    it(`signs nothing for a store that ${bad === 'copies' ? 'acts on' : 'answers'} the header`, async () => {
      behaviour = bad

      expect(await Promise.all([sign(), sign()])).to.deep.equal(['StorageConfigurationError', 'StorageConfigurationError'])

      expect(warnings.join()).to.contain('does not check all signed headers')
      expect(requests.filter((r) => r.endsWith('(copy)'))).to.have.length(1)
      expect(objects.size).to.equal(0)
    })
  }

  it('asks a store it could not test again later, and signs nothing until then', async () => {
    const clock = sinon.useFakeTimers({ now: Date.now(), toFake: ['Date'] })
    behaviour = 'down'
    expect(await sign()).to.equal('StorageConfigurationError')
    behaviour = 'refuses'
    expect(await sign(), 'within the pause').to.equal('StorageConfigurationError')

    clock.tick(60_000)

    expect(await sign()).to.equal('signed')
    expect(objects.size).to.equal(0)
  })

  it('gives up on a store whose call never answers, and signs nothing', async function () {
    this.timeout(10_000)
    behaviour = 'never-deletes'
    // The minute a whole check may take passes in two seconds; every other timer is left alone.
    const real = global.setTimeout
    sinon.stub(global, 'setTimeout').callsFake(((run: () => void, ms?: number, ...rest: []) =>
      real(run, ms === 60_000 ? 2_000 : ms, ...rest)) as typeof setTimeout)

    expect(await sign()).to.equal('StorageConfigurationError')

    expect(requests.some((r) => r.startsWith('DELETE'))).to.equal(true)
    server.closeAllConnections()
  })

  it('says why it could not test a store, without the store\'s own words', async () => {
    const logged: unknown[] = []
    sinon.restore()
    sinon.stub(Logger.prototype, 'warn').callsFake((_message: unknown, details: unknown) => {
      logged.push(details)
    })
    behaviour = 'rejects'

    expect(await sign()).to.equal('StorageConfigurationError')

    expect(logged).to.deep.include({ bucket: 'files', status: 403, code: 'AccessDenied' })
    expect(JSON.stringify(logged)).to.not.contain('alice')
  })

  it('does not take a throttled answer for a check', async () => {
    behaviour = 'throttles'
    expect(await sign()).to.equal('StorageConfigurationError')
    expect(objects.size).to.equal(0)
  })

  it('touches only objects of its own', async () => {
    behaviour = 'copies'
    await sign()

    for (const request of requests) expect(request).to.match(/^\S+ \/files\/upload-store-check\//)
  })
})
