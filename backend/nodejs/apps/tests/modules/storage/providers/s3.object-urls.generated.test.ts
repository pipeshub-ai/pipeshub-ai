import 'reflect-metadata'
import { expect } from 'chai'
import AmazonS3Adapter from '../../../../src/modules/storage/providers/s3.provider'
import { getBaseUrl } from '../../../../src/modules/storage/utils/utils'
import { envGuard } from '../../../helpers/env-guard'

// Generated keys x endpoint setups: the URL the adapter saves (getObjectUrl) equals the AWS SDK's presigned URL without its
// query (what a direct upload saves), and both read back to the key. The seed is fixed so a failure reproduces; set
// S3_URL_SEED to explore others.

const SEED = Number(process.env.S3_URL_SEED ?? 3734996773)

function rng(seed: number): () => number {
  let s = seed >>> 0
  return () => {
    s = (s + 0x6d2b79f5) >>> 0
    let t = s
    t = Math.imul(t ^ (t >>> 15), t | 1)
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61)
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296
  }
}

const ATOMS = ['a', 'Z', '0', ' ', '+', '%', '%2F', '#', '?', '&', '=', '!', "'", '(', ')', '*', '~', '.', '-', '_', 'é', '日本', '😀', ',', ';', ':', '@', '$', '[', ']', '{', '}', '^', '`', '|', '"', '<', '>', '\\']

const ENDPOINTS: Array<string | undefined> = [
  undefined,
  'http://seaweedfs.pipeshub-local.svc:8333',
  'https://minio.example.com',
  'https://minio.example.com:9443',
  'https://minio.example.com:443',
  'http://minio.example.com:80',
  'http://10.0.0.5:9000',
  'http://[::1]:9000',
  'http://localhost:9000',
  'https://store.example.com/base/',
  'https://store.example.com/base',
  'http://Store.EXAMPLE.com:8333',
]
const BUCKETS = ['pipeshub', 'my.bucket', 'abc', 'a-b-c', 'pipeshub-docs-1']

interface Case {
  endpoint?: string
  pathStyle: boolean
  bucket: string
  region: string
  key: string
}

function adapterFor(c: Case): AmazonS3Adapter {
  delete process.env.AWS_ENDPOINT_URL // the SDK-wide endpoint, which the resolver also reads
  delete process.env.AWS_ENDPOINT_URL_S3
  delete process.env.PIPESHUB_STORAGE_S3_ENDPOINT
  delete process.env.AWS_S3_FORCE_PATH_STYLE
  delete process.env.PIPESHUB_STORAGE_S3_FORCE_PATH_STYLE
  if (c.endpoint !== undefined) process.env.PIPESHUB_STORAGE_S3_ENDPOINT = c.endpoint
  if (c.pathStyle) process.env.PIPESHUB_STORAGE_S3_FORCE_PATH_STYLE = 'true'
  return new AmazonS3Adapter({
    accessKeyId: 'AKIAIOSFODNN7EXAMPLE',
    secretAccessKey: 'wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY',
    region: c.region,
    bucket: c.bucket,
  })
}

const keyOf = (a: AmazonS3Adapter, url: string): string =>
  (a as unknown as { extractKeyFromUrl(u: string): string }).extractKeyFromUrl(url)

async function check(c: Case): Promise<string[]> {
  const adapter = adapterFor(c)
  const saved = adapter.getObjectUrl(c.key)
  const presigned = await adapter.generatePresignedUrlForDirectUpload(c.key)
  const base = getBaseUrl(presigned.data?.url ?? '')
  const tag = JSON.stringify({ e: c.endpoint, p: c.pathStyle, b: c.bucket, r: c.region, k: c.key })
  const problems: string[] = []
  if (base !== saved) problems.push(`${tag} saved=${saved} presigned=${String(base)}`)
  for (const url of [saved, base ?? '']) {
    let got: string
    try {
      got = keyOf(adapter, url)
    } catch (error) {
      got = `threw ${(error as Error).message}`
    }
    if (got !== c.key) problems.push(`${tag} url=${url} read=${got}`)
  }
  return problems
}

describe(`AmazonS3Adapter saved URLs on generated keys and endpoints (S3_URL_SEED=${SEED})`, () => {
  const env = envGuard()
  beforeEach(() => env.snapshot())
  afterEach(() => env.restore())

  it('saves the presigned form and reads it back, on every setup', async function () {
    this.timeout(120000)
    const rand = rng(SEED)
    const pick = <T>(xs: T[]): T => xs[Math.floor(rand() * xs.length)] as T
    const segment = (): string => {
      let s = ''
      for (let i = 1 + Math.floor(rand() * 8); i > 0; i--) s += pick(ATOMS)
      return s
    }
    const key = (): string => {
      const parts = ['org1', 'PipesHub']
      for (let i = 1 + Math.floor(rand() * 5); i > 0; i--) parts.push(segment())
      return parts.join('/')
    }
    const problems: string[] = []
    let cases = 0
    for (const endpoint of ENDPOINTS)
      for (const pathStyle of [true, false])
        for (const bucket of BUCKETS)
          for (const region of ['us-east-1', 'eu-west-1', 'cn-north-1'])
            for (let i = 0; i < 6; i++) {
              cases++
              problems.push(...(await check({ endpoint, pathStyle, bucket, region, key: key() })))
            }
    expect(cases).to.equal(2160)
    expect(problems.slice(0, 10), `${problems.length} problems`).to.deep.equal([])
  })

  it('builds the AWS host for the no-endpoint cases even when the environment names an SDK-wide endpoint', async () => {
    process.env.AWS_ENDPOINT_URL = 'http://elsewhere.example:9000'
    const c = { pathStyle: false, bucket: 'pipeshub', region: 'cn-north-1', key: 'org1/a b.txt' }
    expect(adapterFor(c).getObjectUrl(c.key)).to.equal('https://pipeshub.s3.cn-north-1.amazonaws.com.cn/org1/a%20b.txt')
    expect(await check(c)).to.deep.equal([])
  })

  it('reads back the largest key S3 allows (1024 bytes of UTF-8)', async () => {
    const key = 'org1/' + 'é'.repeat(509) + 'x'
    expect(Buffer.byteLength(key)).to.equal(1024)
    expect(
      await check({ endpoint: 'http://seaweedfs.pipeshub-local.svc:8333', pathStyle: true, bucket: 'pipeshub', region: 'us-east-1', key }),
    ).to.deep.equal([])
  })
})
