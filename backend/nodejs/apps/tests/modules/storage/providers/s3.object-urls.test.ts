import 'reflect-metadata'
import type { AddressInfo } from 'net'
import express from 'express'
import { expect } from 'chai'
import sinon from 'sinon'
import AmazonS3Adapter from '../../../../src/modules/storage/providers/s3.provider'
import { StorageUrlParseError } from '../../../../src/libs/errors/storage.errors'
import { getBaseUrl } from '../../../../src/modules/storage/utils/utils'
import { envGuard } from '../../../helpers/env-guard'
import { Logger } from '../../../../src/libs/services/logger.service'
import { ErrorMiddleware } from '../../../../src/libs/middlewares/error.middleware'
import { requestContextMiddleware } from '../../../../src/libs/middlewares/request.context'
import { captureLogRecords, newRequestId, recordsOf } from '../../../helpers/log-capture'

// The object URLs the S3 adapter saves on a document and later turns back into a key, on AWS and on an
// S3-compatible store reached through PIPESHUB_STORAGE_S3_ENDPOINT (path-style or virtual-hosted).

const ENDPOINT = 'http://seaweedfs.pipeshub-local.svc:8333'
const KEY = 'org1/PipesHub/KnowledgeBase/doc-1/current/zephyr-b863a9ce.md'

interface Setup {
  endpoint?: string
  pathStyle?: boolean
  bucket?: string
}

function adapterFor({ endpoint, pathStyle, bucket = 'pipeshub' }: Setup): AmazonS3Adapter {
  delete process.env.AWS_ENDPOINT_URL // the SDK-wide endpoint, which the resolver also reads
  delete process.env.AWS_ENDPOINT_URL_S3
  delete process.env.PIPESHUB_STORAGE_S3_ENDPOINT
  delete process.env.AWS_S3_FORCE_PATH_STYLE
  delete process.env.PIPESHUB_STORAGE_S3_FORCE_PATH_STYLE
  if (endpoint !== undefined) process.env.PIPESHUB_STORAGE_S3_ENDPOINT = endpoint
  if (pathStyle === true) process.env.PIPESHUB_STORAGE_S3_FORCE_PATH_STYLE = 'true'
  return new AmazonS3Adapter({
    accessKeyId: 'AKIAIOSFODNN7EXAMPLE',
    secretAccessKey: 'wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY',
    region: 'us-east-1',
    bucket,
  })
}

// The "another host" WARNING is written once per document per process, so each read here names its own document.
let docSeq = 0
const nextDocId = (): string => `s3-object-urls-doc-${++docSeq}`
const keyOf = (adapter: AmazonS3Adapter, url: string, documentId: string = nextDocId()): string =>
  (adapter as unknown as { extractKeyFromUrl(u: string, id?: string): string }).extractKeyFromUrl(url, documentId)

const SETUPS: Array<[string, Setup]> = [
  ['AWS', {}],
  ['AWS, path style', { pathStyle: true }],
  ['a custom endpoint, path style', { endpoint: ENDPOINT, pathStyle: true }],
  ['a custom endpoint, virtual-hosted', { endpoint: ENDPOINT }],
]

// Saved by this adapter on AWS, before and after it followed the configured endpoint: read under every setup.
const AWS_FORMS = [
  `https://pipeshub.s3.us-east-1.amazonaws.com/${KEY}`,
  `https://pipeshub.s3.amazonaws.com/${KEY}`,
  `https://s3.us-east-1.amazonaws.com/pipeshub/${KEY}`,
  `https://s3.amazonaws.com/pipeshub/${KEY}`,
]
// What a direct upload saved from the presigned URL on the S3-compatible store: the configured endpoint's forms.
const ENDPOINT_FORMS = [
  `${ENDPOINT}/pipeshub/${KEY}`,
  `http://pipeshub.seaweedfs.pipeshub-local.svc:8333/${KEY}`,
]
// This bucket under a host the store is not configured with (an endpoint renamed or moved, another region, a legacy AWS
// host): read, since every read goes to the configured endpoint and bucket, with one WARNING naming the host. [url, host]
const OTHER_HOSTS: Array<[string, string]> = [
  [`http://seaweedfs.new-ns.svc:8333/pipeshub/${KEY}`, 'seaweedfs.new-ns.svc'],
  [`http://minio.pipeshub.svc:9000/pipeshub/${KEY}`, 'minio.pipeshub.svc'],
  [`http://seaweedfs.pipeshub-local.svc:9000/pipeshub/${KEY}`, 'seaweedfs.pipeshub-local.svc'],
  [`http://SeaweedFS.pipeshub-local.svc:8333/pipeshub/${KEY}`, 'seaweedfs.pipeshub-local.svc'],
  [`http://pipeshub.seaweedfs.new-ns.svc:8333/${KEY}`, 'pipeshub.seaweedfs.new-ns.svc'],
  [`https://pipeshub.s3.eu-west-1.amazonaws.com/${KEY}`, 'pipeshub.s3.eu-west-1.amazonaws.com'],
  [`https://pipeshub.s3-us-west-2.amazonaws.com/${KEY}`, 'pipeshub.s3-us-west-2.amazonaws.com'],
  [`https://pipeshub.s3.dualstack.us-east-1.amazonaws.com/${KEY}`, 'pipeshub.s3.dualstack.us-east-1.amazonaws.com'],
  [`https://s3.eu-west-1.amazonaws.com/pipeshub/${KEY}`, 's3.eu-west-1.amazonaws.com'],
]
// Another bucket, a userinfo or query trick, no key, not http(s), not a URL: refused under every setup.
const REFUSED = [
  `https://other.s3.us-east-1.amazonaws.com/${KEY}`,
  `https://s3.us-east-1.amazonaws.com/other/${KEY}`,
  `${ENDPOINT}/other/${KEY}`,
  `http://other.seaweedfs.pipeshub-local.svc:8333/${KEY}`,
  `http://pipeshubx.evil.example/${KEY}`,
  `http://xpipeshub.evil.example/${KEY}`,
  `http://evil.example/pipeshubx/${KEY}`,
  `http://evil.example/other/pipeshub/${KEY}`,
  `http://seaweedfs.pipeshub-local.svc:8333@evil.example/pipeshub/${KEY}`,
  `http://pipeshub.evil.example@other.example/${KEY}`,
  `https://evil.example/?${ENDPOINT}/pipeshub/${KEY}`,
  `https://evil.example/#/pipeshub/${KEY}`,
  `${ENDPOINT}/pipeshub/`,
  `${ENDPOINT}/pipeshub/?X-Amz-Signature=abc`,
  `http://pipeshub.evil.example/`,
  `ftp://seaweedfs.pipeshub-local.svc:8333/pipeshub/${KEY}`,
  `pipeshub/${KEY}`,
  '',
]

describe('AmazonS3Adapter stored object URLs', () => {
  const env = envGuard()
  let warn: sinon.SinonStub
  beforeEach(() => {
    env.snapshot()
    warn = sinon.stub(Logger.prototype, 'warn')
  })
  afterEach(() => {
    sinon.restore()
    env.restore()
  })

  describe('extractKeyFromUrl', () => {
    for (const [name, setup] of SETUPS) {
      describe(`on ${name}`, () => {
        const current = setup.endpoint !== undefined ? [...AWS_FORMS, ...ENDPOINT_FORMS] : AWS_FORMS
        for (const url of current) {
          it(`reads ${url}`, () => {
            expect(keyOf(adapterFor(setup), url)).to.equal(KEY)
            expect(warn.called).to.equal(false)
          })
        }

        const others: Array<[string, string]> =
          setup.endpoint !== undefined
            ? OTHER_HOSTS
            : [...OTHER_HOSTS, [ENDPOINT_FORMS[0]!, 'seaweedfs.pipeshub-local.svc'], [ENDPOINT_FORMS[1]!, 'pipeshub.seaweedfs.pipeshub-local.svc']]
        for (const [url, host] of others) {
          it(`reads ${url} from the configured store, with one warning naming the host`, () => {
            const id = nextDocId()
            expect(keyOf(adapterFor(setup), url, id)).to.equal(KEY)
            expect(warn.callCount).to.equal(1)
            expect(warn.firstCall.args[1]).to.deep.equal({ document_id: id, host })
            expect(JSON.stringify(warn.firstCall.args)).to.not.include('zephyr')
          })
        }

        for (const url of REFUSED) {
          it(`refuses ${JSON.stringify(url)}`, () => {
            expect(() => keyOf(adapterFor(setup), url)).to.throw(StorageUrlParseError, 'Invalid S3 URL format')
            expect(warn.called).to.equal(false)
          })
        }
      })
    }

    it('reads an endpoint that has a base path, in both forms; a URL without it is another host', () => {
      const adapter = adapterFor({ endpoint: 'http://store.example.com/base/', pathStyle: true })
      expect(keyOf(adapter, `http://store.example.com/base/pipeshub/${KEY}`)).to.equal(KEY)
      expect(keyOf(adapter, `http://pipeshub.store.example.com/base/${KEY}`)).to.equal(KEY)
      expect(keyOf(adapter, `http://store.example.com:80/base/pipeshub/${KEY}`)).to.equal(KEY)
      expect(warn.called).to.equal(false)
      expect(keyOf(adapter, `http://store.example.com/pipeshub/${KEY}`)).to.equal(KEY)
      expect(warn.callCount).to.equal(1)
    })

    it('reads a virtual-hosted URL signed with one extra slash after the base path', () => {
      // The SDK signed <base>//<key> when AWS_ENDPOINT_URL_S3 ended in a slash; documents saved then keep that form.
      const adapter = adapterFor({ endpoint: 'http://store.example.com/base/' })
      expect(keyOf(adapter, 'http://pipeshub.store.example.com/base//org/file%20name.txt')).to.equal('org/file name.txt')
      expect(keyOf(adapter, 'http://pipeshub.store.example.com/base/org/file%20name.txt')).to.equal('org/file name.txt')
      expect(warn.called).to.equal(false)
    })

    it('saves and reads the amazonaws.com.cn form in a China region', () => {
      delete process.env.AWS_ENDPOINT_URL
      delete process.env.AWS_ENDPOINT_URL_S3
      delete process.env.PIPESHUB_STORAGE_S3_ENDPOINT
      delete process.env.AWS_S3_FORCE_PATH_STYLE
      delete process.env.PIPESHUB_STORAGE_S3_FORCE_PATH_STYLE
      const adapter = new AmazonS3Adapter({
        accessKeyId: 'AKIAIOSFODNN7EXAMPLE',
        secretAccessKey: 'wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY',
        region: 'cn-north-1',
        bucket: 'pipeshub',
      })
      expect(adapter.getObjectUrl(KEY)).to.equal(`https://pipeshub.s3.cn-north-1.amazonaws.com.cn/${KEY}`)
      expect(keyOf(adapter, `https://pipeshub.s3.cn-north-1.amazonaws.com.cn/${KEY}`)).to.equal(KEY)
      expect(keyOf(adapter, `https://s3.cn-north-1.amazonaws.com.cn/pipeshub/${KEY}`)).to.equal(KEY)
      expect(warn.called).to.equal(false)
    })

    it('decodes the key of an endpoint URL as the SDK escapes it', () => {
      const adapter = adapterFor({ endpoint: ENDPOINT, pathStyle: true })
      expect(keyOf(adapter, `${ENDPOINT}/pipeshub/o1/My%20Docs/a%21%27%28%29%2Ab/x.md`)).to.equal("o1/My Docs/a!'()*b/x.md")
    })

    it('leaves a query and a fragment out of the key', () => {
      for (const setup of [{ endpoint: ENDPOINT, pathStyle: true }, {}]) {
        const adapter = adapterFor(setup)
        for (const url of [`${ENDPOINT}/pipeshub/${KEY}`, `https://pipeshub.s3.us-east-1.amazonaws.com/${KEY}`, `http://minio.svc:9000/pipeshub/${KEY}`]) {
          expect(keyOf(adapter, `${url}?X-Amz-Signature=abc`)).to.equal(KEY)
          expect(keyOf(adapter, `${url}#frag`)).to.equal(KEY)
          expect(keyOf(adapter, `${url}?a=1#frag`)).to.equal(KEY)
        }
      }
      expect(JSON.stringify(warn.getCalls().map((c) => c.args))).to.not.include('X-Amz-Signature')
    })

    it('drops a trailing slash from the key', () => {
      const adapter = adapterFor({ endpoint: ENDPOINT, pathStyle: true })
      expect(keyOf(adapter, `${ENDPOINT}/pipeshub/org1/folder/`)).to.equal('org1/folder')
      expect(keyOf(adapter, `http://minio.svc:9000/pipeshub/org1/folder/`)).to.equal('org1/folder')
    })

    it('takes dot segments literally and refuses a malformed escape', () => {
      const adapter = adapterFor({ endpoint: ENDPOINT, pathStyle: true })
      expect(keyOf(adapter, `${ENDPOINT}/pipeshub/org1/../org2/x`)).to.equal('org1/../org2/x')
      expect(keyOf(adapter, `http://minio.svc:9000/pipeshub/org1/../org2/x`)).to.equal('org1/../org2/x')
      expect(() => keyOf(adapter, `${ENDPOINT}/pipeshub/org1/%E0%A4%A/x`)).to.throw(StorageUrlParseError)
      expect(() => keyOf(adapter, `http://minio.svc:9000/pipeshub/org1/%E0%A4%A/x`)).to.throw(StorageUrlParseError)
    })

    it('refuses a virtual-hosted URL of another bucket whatever its path, on AWS and on the endpoint', () => {
      for (const setup of [{}, { endpoint: ENDPOINT, pathStyle: true }, { endpoint: ENDPOINT }]) {
        const adapter = adapterFor(setup)
        for (const url of [
          `https://other.s3.us-east-1.amazonaws.com/pipeshub/${KEY}`,
          `https://other.s3.amazonaws.com/pipeshub/${KEY}`,
          `https://other.s3-us-west-2.amazonaws.com/pipeshub/${KEY}`,
          `https://other.s3.dualstack.eu-west-1.amazonaws.com/pipeshub/${KEY}`,
          `https://my.other.s3.us-east-1.amazonaws.com/pipeshub/${KEY}`,
        ]) {
          expect(() => keyOf(adapter, url), url).to.throw(StorageUrlParseError)
        }
      }
      const adapter = adapterFor({ endpoint: ENDPOINT, pathStyle: true })
      expect(() => keyOf(adapter, `http://other.seaweedfs.pipeshub-local.svc:8333/pipeshub/${KEY}`)).to.throw(StorageUrlParseError)
      // The same shape under a host that is neither AWS nor the endpoint is path style on a renamed host.
      expect(keyOf(adapter, `http://other.minio.svc:9000/pipeshub/${KEY}`)).to.equal(KEY)
      expect(warn.callCount).to.equal(1)
    })

    it('refuses a host longer than a DNS name, fast', () => {
      const adapter = adapterFor({})
      const host = `a.s3-${'-.s3--'.repeat(20000)}`
      const started = Date.now()
      expect(() => keyOf(adapter, `https://${host}/pipeshub/${KEY}`)).to.throw(StorageUrlParseError)
      // wall-clock-ok: a capped host is refused in about a millisecond; one second only catches a regex that backtracks
      expect(Date.now() - started).to.be.below(1000)
    })

    it('reads a 253-character host with a trailing root dot under another host', () => {
      const host = `pipeshub.${'a'.repeat(63)}.${'b'.repeat(63)}.${'c'.repeat(63)}.${'d'.repeat(52)}.`
      expect(host.length).to.equal(254)
      expect(keyOf(adapterFor({}), `https://${host}/pipeshub/${KEY}`)).to.equal(KEY)
    })

    it('reads a path-style bucket segment before a host label', () => {
      const adapter = adapterFor({ endpoint: ENDPOINT, pathStyle: true })
      expect(keyOf(adapter, `http://pipeshub.oldhost.svc/pipeshub/${KEY}`)).to.equal(KEY)
      expect(keyOf(adapter, `http://pipeshub.oldhost.svc/other/${KEY}`)).to.equal(`other/${KEY}`)
    })

    // [bucket, endpoint, url, the key read or 'refused']
    const FALLBACK_SHAPES: Array<[string, string | undefined, string, string]> = [
      ['pipeshub', 'http://seaweedfs:8333', `https://other.s3.us-east-1.amazonaws.com/pipeshub/${KEY}`, 'refused'],
      ['pipeshub', 'http://seaweedfs:8333', `http://other.minio.svc:9000/pipeshub/${KEY}`, KEY],
      ['pipeshub', 'http://seaweedfs:8333', `http://pipeshub.minio.svc/other/${KEY}`, `other/${KEY}`],
      ['www', undefined, `https://www.example.com/${KEY}`, KEY],
      ['s3-docs', undefined, `https://s3.amazonaws.com/other/${KEY}`, 'refused'],
      ['pipeshub', undefined, `http://10.0.0.9:9000/pipeshub/${KEY}`, KEY],
      ['pipeshub', undefined, `http://[fd00::1]:9000/pipeshub/${KEY}`, KEY],
      ['pipeshub', undefined, `http://10.0.0.9/pipeshub/${KEY}`, KEY],
      ['pipeshub', undefined, `http://PIPESHUB.MINIO.SVC/${KEY}`, KEY],
      ['pipeshub', undefined, `http://minio.svc/PIPESHUB/${KEY}`, 'refused'],
      ['MyBucket', undefined, `http://minio.svc/MyBucket/${KEY}`, KEY],
      ['pipeshub', undefined, `http://minio.svc/pipe%73hub/${KEY}`, 'refused'],
      ['pipeshub', undefined, `http://pipe%73hub.minio.svc/${KEY}`, 'refused'],
      ['pipeshub', undefined, `http://minio.svc/x/pipeshub/${KEY}`, 'refused'],
      ['pipeshub', undefined, `HTTPS://minio.svc/pipeshub/${KEY}`, 'refused'],
      ['pipeshub', undefined, `http://minio.svc\\@evil/pipeshub/${KEY}`, 'refused'],
      ['pipeshub', undefined, `http://pipeshub/${KEY}`, 'refused'],
      ['my.bucket', undefined, `http://my.bucket.minio.svc/${KEY}`, KEY],
      ['my.bucket', undefined, `http://my.bucketx.minio.svc/${KEY}`, 'refused'],
      ['pipeshub', undefined, `http://minio.svc/pipeshub/${KEY}?X-Amz-Signature=sekret`, KEY],
      ['pipeshub', undefined, `http://minio.svc/pipeshub/${KEY}#X-Amz-Signature=sekret`, KEY],
      ['pipeshub', undefined, `http:///pipeshub/${KEY}`, 'refused'],
    ]
    for (const [bucket, endpoint, url, want] of FALLBACK_SHAPES) {
      it(`under another host, bucket ${bucket}: ${want === 'refused' ? 'refuses' : 'reads'} ${url}`, () => {
        const adapter = adapterFor({ endpoint, pathStyle: true, bucket })
        let got: string
        try {
          got = keyOf(adapter, url)
        } catch (error) {
          expect(error).to.be.instanceOf(StorageUrlParseError)
          got = 'refused'
        }
        expect(got).to.equal(want)
        const logged = JSON.stringify(warn.getCalls().map((c) => c.args))
        expect(logged).to.not.include('sekret')
        expect(logged).to.not.include('zephyr')
      })
    }

    it('warns once per document per process, for at most 1000 documents', () => {
      const adapter = adapterFor({ endpoint: ENDPOINT, pathStyle: true })
      const old = `http://minio.old:9000/pipeshub/${KEY}`
      const first = nextDocId()
      for (let i = 0; i < 100; i++) expect(keyOf(adapter, old, first)).to.equal(KEY)
      expect(warn.callCount).to.equal(1)
      for (let i = 0; i < 1000; i++) keyOf(adapter, old)
      expect(warn.callCount).to.equal(1001)
      // The first document was evicted by the 1000 after it, so it warns again; the newest does not.
      keyOf(adapter, old, first)
      expect(warn.callCount).to.equal(1002)
      keyOf(adapter, old, `s3-object-urls-doc-${docSeq}`)
      expect(warn.callCount).to.equal(1002)
    })

    it('keeps the parse error contract, with the origin and the document id and never the path', () => {
      const adapter = adapterFor({ endpoint: ENDPOINT, pathStyle: true })
      try {
        keyOf(adapter, `http://user:pw@evil.example:8333/other/${KEY}?X-Amz-Signature=sekret`, 'doc-7')
        expect.fail('should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(StorageUrlParseError)
        const e = error as StorageUrlParseError
        expect(e.code).to.equal('STORAGE_URL_UNPARSEABLE')
        expect(e.metadata).to.include({ bucket: 'pipeshub', region: 'us-east-1', origin: 'http://evil.example:8333', documentId: 'doc-7' })
        expect(e.metadata).to.not.have.property('url')
        expect(JSON.stringify(e.metadata)).to.not.match(/zephyr|sekret|other\/|pw/)
      }
    })

    it('a read of a URL it refuses is one error line with no key and no query', async () => {
      warn.restore()
      const records = captureLogRecords()
      const adapter = adapterFor({ endpoint: ENDPOINT, pathStyle: true })
      const app = express()
      app.use(requestContextMiddleware)
      app.get('/read', (_req, _res, next) => {
        adapter
          .getBufferFromStorageService({ _id: 'doc-8', s3: { url: `http://minio.svc/other/${KEY}?X-Amz-Signature=sekret` } } as never)
          .catch(next)
      })
      app.use(ErrorMiddleware.handleError())
      const server = app.listen(0, '127.0.0.1')
      await new Promise((resolve) => server.once('listening', resolve))
      try {
        const id = newRequestId('s3-url')
        const { port } = server.address() as AddressInfo
        const res = await fetch(`http://127.0.0.1:${port}/read`, { headers: { 'x-request-id': id } })
        const body = await res.text()
        expect(res.status).to.equal(400)
        // The access line is written when the response finishes, after the client has the body.
        await new Promise((resolve) => setTimeout(resolve, 50))
        const lines = JSON.stringify(recordsOf(records, id))
        expect(lines).to.include('"STORAGE_URL_UNPARSEABLE"')
        expect(lines).to.not.include('STORAGE_STORAGE_')
        for (const text of [lines, body]) {
          expect(text).to.not.include('sekret')
          expect(text).to.not.include('zephyr')
        }
      } finally {
        server.close()
      }
    })
  })

  describe('getObjectUrl', () => {
    const cases: Array<[string, Setup, string]> = [
      ['AWS', {}, `https://pipeshub.s3.us-east-1.amazonaws.com/${KEY}`],
      ['AWS, path style', { pathStyle: true }, `https://s3.us-east-1.amazonaws.com/pipeshub/${KEY}`],
      ['AWS, a bucket name with dots', { bucket: 'my.bucket' }, `https://s3.us-east-1.amazonaws.com/my.bucket/${KEY}`],
      ['a custom endpoint, path style', { endpoint: ENDPOINT, pathStyle: true }, `${ENDPOINT}/pipeshub/${KEY}`],
      ['a custom endpoint, virtual-hosted', { endpoint: ENDPOINT }, `http://pipeshub.seaweedfs.pipeshub-local.svc:8333/${KEY}`],
      ['a custom endpoint given as an IP address', { endpoint: 'http://10.0.0.5:9000' }, `http://10.0.0.5:9000/pipeshub/${KEY}`],
      ['a custom endpoint with a base path', { endpoint: 'http://Store.Example.com:80/base/', pathStyle: true }, `http://store.example.com/base/pipeshub/${KEY}`],
      ['a virtual-hosted endpoint whose base path ends in a slash', { endpoint: 'https://store.example.com/base/' }, `https://pipeshub.store.example.com/base/${KEY}`],
    ]

    for (const [name, setup, expected] of cases) {
      it(`on ${name}, is the object's address, the same as a presigned upload URL's, and reads back`, async () => {
        const adapter = adapterFor(setup)
        const url = adapter.getObjectUrl(KEY)
        expect(url).to.equal(expected)

        // A direct upload saves the presigned URL without its query: both writes save one form.
        const presigned = await adapter.generatePresignedUrlForDirectUpload(KEY)
        expect(getBaseUrl(presigned.data!.url)).to.equal(url)

        expect(keyOf(adapter, url)).to.equal(KEY)
      })
    }

    it('escapes a key as the SDK does, so the saved URL equals the presigned one byte for byte', async () => {
      const adapter = adapterFor({ endpoint: ENDPOINT, pathStyle: true })
      const key = "o1/My Docs/a!'()*b#1/x.md"
      const url = adapter.getObjectUrl(key)
      expect(url).to.equal(`${ENDPOINT}/pipeshub/o1/My%20Docs/a%21%27%28%29%2Ab%231/x.md`)
      const presigned = await adapter.generatePresignedUrlForDirectUpload(key)
      expect(getBaseUrl(presigned.data!.url)).to.equal(url)
      expect(keyOf(adapter, url)).to.equal(key)
    })
  })
})
