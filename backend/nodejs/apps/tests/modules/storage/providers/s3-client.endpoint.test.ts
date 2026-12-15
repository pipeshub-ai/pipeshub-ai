import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { S3Client } from '@aws-sdk/client-s3'
import { Logger } from '../../../../src/libs/services/logger.service'
import { mkdtempSync, writeFileSync } from 'fs'
import { tmpdir } from 'os'
import { join } from 'path'
import {
  createS3Service,
  LEGACY_ENDPOINT_WARNINGS,
  resetLegacyEndpointWarning,
  resolveStorageS3Endpoint,
  resolveStorageS3ForcePathStyle,
  s3Addressing,
} from '../../../../src/modules/storage/providers/s3-client'
import AmazonS3Adapter from '../../../../src/modules/storage/providers/s3.provider'
import { envGuard } from '../../../helpers/env-guard'

const VARS = [
  'PIPESHUB_STORAGE_S3_ENDPOINT',
  'PIPESHUB_STORAGE_S3_FORCE_PATH_STYLE',
  'AWS_ENDPOINT_URL_S3',
  'AWS_S3_FORCE_PATH_STYLE',
  'AWS_ENDPOINT_URL',
  'AWS_CONFIG_FILE',
  'AWS_IGNORE_CONFIGURED_ENDPOINT_URLS',
]

let warn: sinon.SinonStub

describe('createS3Service storage endpoint variables', () => {
  const env = envGuard()
  beforeEach(() => {
    env.snapshot()
    for (const v of VARS) delete process.env[v]
    resetLegacyEndpointWarning()
    warn = sinon.stub(Logger.prototype, 'warn')
    sinon.stub(S3Client.prototype, 'send').resolves({})
  })
  afterEach(() => {
    sinon.restore()
    env.restore()
  })

  async function build() {
    const svc = createS3Service({ region: 'us-east-1', accessKeyId: 'AKIAIOSFODNN7EXAMPLE', secretAccessKey: 'secret' })
    const url = new URL(await svc.getSignedUrlPromise('getObject', { Bucket: 'bkt', Key: 'k', Expires: 60 }))
    return url
  }

  it('gives the adapter, which builds object URLs from s3Addressing, the same endpoint as the client', () => {
    process.env.PIPESHUB_STORAGE_S3_ENDPOINT = 'http://minio.internal:9000/'
    process.env.PIPESHUB_STORAGE_S3_FORCE_PATH_STYLE = 'true'
    process.env.AWS_ENDPOINT_URL_S3 = 'http://other.example:9000'
    process.env.AWS_IGNORE_CONFIGURED_ENDPOINT_URLS = 'true'
    expect(s3Addressing()).to.deep.equal({ endpoint: 'http://minio.internal:9000', forcePathStyle: true })
    expect(warn.called).to.equal(false)
  })

  it('uses PIPESHUB_STORAGE_S3_ENDPOINT without a warning', async () => {
    process.env.PIPESHUB_STORAGE_S3_ENDPOINT = 'http://minio.internal:9000'
    process.env.PIPESHUB_STORAGE_S3_FORCE_PATH_STYLE = 'true'
    const url = await build()
    expect(url.origin).to.equal('http://minio.internal:9000')
    expect(url.pathname).to.equal('/bkt/k')
    expect(warn.called).to.equal(false)
  })

  it('falls back to AWS_ENDPOINT_URL_S3 and warns once, naming the new variable and the boto3 effect', async () => {
    process.env.AWS_ENDPOINT_URL_S3 = 'http://legacy.internal:9000'
    process.env.AWS_S3_FORCE_PATH_STYLE = 'true'
    const first = await build()
    await build()
    expect(first.origin).to.equal('http://legacy.internal:9000')
    expect(warn.callCount).to.equal(1)
    expect(warn.firstCall.args[0]).to.equal(LEGACY_ENDPOINT_WARNINGS.fallback)
    expect(String(warn.firstCall.args[0])).to.contain('boto3')
    expect(warn.firstCall.args[1]).to.deep.equal({ variable: 'AWS_ENDPOINT_URL_S3', storage_variable: 'PIPESHUB_STORAGE_S3_ENDPOINT' })
    expect(JSON.stringify(warn.firstCall.args)).not.to.contain('legacy.internal')
  })

  it('the new variable wins over the old one (and the old one is warned about)', async () => {
    process.env.PIPESHUB_STORAGE_S3_ENDPOINT = 'http://new.internal:9000'
    process.env.AWS_ENDPOINT_URL_S3 = 'http://legacy.internal:9000'
    process.env.PIPESHUB_STORAGE_S3_FORCE_PATH_STYLE = 'true'
    const url = await build()
    expect(url.origin).to.equal('http://new.internal:9000')
    expect(warn.callCount).to.equal(1) // the old one still moves boto3
  })

  it('drops trailing slashes from the endpoint', async () => {
    process.env.PIPESHUB_STORAGE_S3_ENDPOINT = 'http://minio.internal:9000//'
    process.env.PIPESHUB_STORAGE_S3_FORCE_PATH_STYLE = 'true'
    const url = await build()
    expect(url.pathname).to.equal('/bkt/k')
  })

  it('without any variable the bucket is addressed on AWS', async () => {
    const url = await build()
    expect(url.hostname).to.equal('bkt.s3.us-east-1.amazonaws.com')
  })

  for (const [value, pathStyle] of [['true', true], ['TRUE', true], ['1', true], ['false', false], ['yes', false], ['', false]] as const) {
    it(`PIPESHUB_STORAGE_S3_FORCE_PATH_STYLE=${JSON.stringify(value)} is ${pathStyle ? 'path' : 'virtual-hosted'} style`, async () => {
      process.env.PIPESHUB_STORAGE_S3_ENDPOINT = 'http://minio.internal:9000'
      process.env.PIPESHUB_STORAGE_S3_FORCE_PATH_STYLE = value
      const url = await build()
      expect(url.hostname === 'minio.internal').to.equal(pathStyle)
    })
  }

  it('an empty new variable is unset: the old one is used, with the warning', async () => {
    process.env.PIPESHUB_STORAGE_S3_ENDPOINT = ''
    process.env.AWS_ENDPOINT_URL_S3 = 'http://legacy.internal:9000'
    process.env.AWS_S3_FORCE_PATH_STYLE = 'true'
    expect((await build()).origin).to.equal('http://legacy.internal:9000')
    expect(warn.callCount).to.equal(1)
  })

  it('trims whitespace and trailing slashes from the new variable', () => {
    process.env.PIPESHUB_STORAGE_S3_ENDPOINT = '  http://minio.internal:9000///  '
    expect(resolveStorageS3Endpoint()).to.equal('http://minio.internal:9000')
  })

  it('drops trailing slashes from the old variable', () => {
    process.env.AWS_ENDPOINT_URL_S3 = 'http://legacy.internal:9000/'
    expect(resolveStorageS3Endpoint()).to.equal('http://legacy.internal:9000')
  })

  it('a new path-style false beats an old true', () => {
    process.env.PIPESHUB_STORAGE_S3_FORCE_PATH_STYLE = 'false'
    process.env.AWS_S3_FORCE_PATH_STYLE = 'true'
    expect(resolveStorageS3ForcePathStyle()).to.equal(false)
  })

  it('the old path-style variable still works alone', () => {
    process.env.AWS_S3_FORCE_PATH_STYLE = 'true'
    expect(resolveStorageS3ForcePathStyle()).to.equal(true)
  })

  function adapterUnder(variable: string, endpoint: string, bucket: string, answer: { conditionalDelete: boolean; bump: boolean }) {
    process.env[variable] = endpoint
    const adapter = new (AmazonS3Adapter as any)({
      accessKeyId: 'AKIAIOSFODNN7EXAMPLE', secretAccessKey: 's', region: 'us-east-1', bucket,
    })
    const probe = sinon.stub(adapter, 'probeConditionalSupport').resolves(answer)
    return { adapter, probe }
  }

  it('two endpoints for one bucket do not share a conditional-capability answer', async () => {
    const one = adapterUnder('PIPESHUB_STORAGE_S3_ENDPOINT', 'http://one.internal:9000', 'endpoint-memo-bucket', { conditionalDelete: true, bump: true })
    const two = adapterUnder('PIPESHUB_STORAGE_S3_ENDPOINT', 'http://two.internal:9000', 'endpoint-memo-bucket', { conditionalDelete: false, bump: false })
    const first = await one.adapter.conditionalCapabilities()
    const second = await two.adapter.conditionalCapabilities()
    expect(one.probe.callCount).to.equal(1)
    expect(two.probe.callCount).to.equal(1)
    expect(first).to.not.deep.equal(second)
  })

  it('an adapter keys its answer by the endpoint its client was built for, not the one in the environment now', async () => {
    const one = adapterUnder('PIPESHUB_STORAGE_S3_ENDPOINT', 'http://built-one.internal:9000', 'endpoint-memo-built', { conditionalDelete: true, bump: true })
    process.env.PIPESHUB_STORAGE_S3_ENDPOINT = 'http://built-two.internal:9000'
    await one.adapter.conditionalCapabilities()
    // An adapter built now, under the second endpoint, must ask its own store, not reuse the first one's answer.
    const two = adapterUnder('PIPESHUB_STORAGE_S3_ENDPOINT', 'http://built-two.internal:9000', 'endpoint-memo-built', { conditionalDelete: false, bump: false })
    await two.adapter.conditionalCapabilities()
    expect(one.probe.callCount).to.equal(1)
    expect(two.probe.callCount).to.equal(1)
  })

  it('warns once across many clients and reads, naming no value', async () => {
    process.env.AWS_ENDPOINT_URL_S3 = 'http://legacy.internal:9000'
    for (let i = 0; i < 5; i++) await build()
    for (let i = 0; i < 5; i++) resolveStorageS3Endpoint()
    expect(warn.callCount).to.equal(1)
    expect(String(warn.firstCall.args[0])).not.to.match(/legacy\.internal|9000/)
  })

  it('falls back to the SDK-wide AWS_ENDPOINT_URL with the same warning, naming the new variable', async () => {
    process.env.AWS_ENDPOINT_URL = 'http://global.internal:9000/'
    process.env.PIPESHUB_STORAGE_S3_FORCE_PATH_STYLE = 'true'
    expect((await build()).origin).to.equal('http://global.internal:9000')
    expect(warn.callCount).to.equal(1)
    expect(warn.firstCall.args[0]).to.equal(LEGACY_ENDPOINT_WARNINGS.fallback)
    expect(warn.firstCall.args[1]).to.deep.equal({ variable: 'AWS_ENDPOINT_URL', storage_variable: 'PIPESHUB_STORAGE_S3_ENDPOINT' })
    expect(JSON.stringify(warn.firstCall.args)).not.to.contain('global.internal')
  })

  it('AWS_ENDPOINT_URL_S3 wins over AWS_ENDPOINT_URL', () => {
    process.env.AWS_ENDPOINT_URL_S3 = 'http://s3.internal:9000'
    process.env.AWS_ENDPOINT_URL = 'http://global.internal:9000'
    expect(resolveStorageS3Endpoint()).to.equal('http://s3.internal:9000')
  })

  it('warns once when the new variable and an old one are both set, and the new one is used', async () => {
    process.env.PIPESHUB_STORAGE_S3_ENDPOINT = 'http://new.internal:9000'
    process.env.AWS_ENDPOINT_URL = 'http://global.internal:9000'
    process.env.PIPESHUB_STORAGE_S3_FORCE_PATH_STYLE = 'true'
    expect((await build()).origin).to.equal('http://new.internal:9000')
    await build()
    expect(warn.callCount).to.equal(1)
    expect(warn.firstCall.args[0]).to.equal(LEGACY_ENDPOINT_WARNINGS.besideOwn)
    expect(warn.firstCall.args[1]).to.include({ variable: 'AWS_ENDPOINT_URL' })
    expect(JSON.stringify(warn.firstCall.args)).not.to.contain('global.internal')
  })

  it('warns when the new variable and AWS_ENDPOINT_URL_S3 are both set', () => {
    process.env.PIPESHUB_STORAGE_S3_ENDPOINT = 'http://new.internal:9000'
    process.env.AWS_ENDPOINT_URL_S3 = 'http://legacy.internal:9000'
    resolveStorageS3Endpoint()
    expect(warn.callCount).to.equal(1)
    expect(warn.firstCall.args[0]).to.equal(LEGACY_ENDPOINT_WARNINGS.besideOwn)
    expect(warn.firstCall.args[1]).to.include({ variable: 'AWS_ENDPOINT_URL_S3' })
  })

  it('with no storage variable the SDK cannot move storage through a shared-config endpoint_url', async () => {
    const dir = mkdtempSync(join(tmpdir(), 'storage-s3-endpoint-aws-'))
    const file = join(dir, 'config')
    writeFileSync(file, '[default]\nendpoint_url = http://cfg.internal:1\n')
    process.env.AWS_CONFIG_FILE = file
    const url = await build()
    expect(url.hostname).to.equal('bkt.s3.us-east-1.amazonaws.com')
    expect(warn.called).to.equal(false)
  })

  it('AWS_IGNORE_CONFIGURED_ENDPOINT_URLS=true skips AWS_ENDPOINT_URL but keeps AWS_ENDPOINT_URL_S3', () => {
    process.env.AWS_IGNORE_CONFIGURED_ENDPOINT_URLS = 'true'
    process.env.AWS_ENDPOINT_URL = 'http://global.internal:9000'
    expect(resolveStorageS3Endpoint()).to.equal(undefined)
    expect(warn.called).to.equal(false)
    process.env.AWS_ENDPOINT_URL_S3 = 'http://legacy.internal:9000'
    expect(resolveStorageS3Endpoint()).to.equal('http://legacy.internal:9000')
  })

  it('the fallback warning advises the new variable and keeping the old one only if another component needs it', () => {
    process.env.AWS_ENDPOINT_URL_S3 = 'http://legacy.internal:9000'
    resolveStorageS3Endpoint()
    expect(String(warn.firstCall.args[0])).to.contain('storage endpoint variable').and.to.contain('another component needs it')
    expect(warn.firstCall.args[1]).to.include({ storage_variable: 'PIPESHUB_STORAGE_S3_ENDPOINT' })
  })

  it('an empty new path-style variable is unset: the old one applies', () => {
    process.env.PIPESHUB_STORAGE_S3_FORCE_PATH_STYLE = ''
    process.env.AWS_S3_FORCE_PATH_STYLE = 'true'
    expect(resolveStorageS3ForcePathStyle()).to.equal(true)
  })

  it('strips a trailing slash from AWS_ENDPOINT_URL', () => {
    process.env.AWS_ENDPOINT_URL = 'http://g.internal:9000/'
    expect(resolveStorageS3Endpoint()).to.equal('http://g.internal:9000')
  })

  it('trims whitespace around the old endpoint variables and the path-style value', () => {
    process.env.AWS_ENDPOINT_URL_S3 = '  http://x.internal:9000  '
    expect(resolveStorageS3Endpoint()).to.equal('http://x.internal:9000')
    process.env.PIPESHUB_STORAGE_S3_FORCE_PATH_STYLE = ' true '
    process.env.AWS_S3_FORCE_PATH_STYLE = 'false'
    expect(resolveStorageS3ForcePathStyle()).to.equal(true)
  })

  it('the memo key follows the SDK-wide fallback: two AWS_ENDPOINT_URL values, two probes', async () => {
    const one = adapterUnder('AWS_ENDPOINT_URL', 'http://one.internal:9000', 'endpoint-memo-global', { conditionalDelete: true, bump: true })
    const two = adapterUnder('AWS_ENDPOINT_URL', 'http://two.internal:9000', 'endpoint-memo-global', { conditionalDelete: true, bump: true })
    await one.adapter.conditionalCapabilities()
    await two.adapter.conditionalCapabilities()
    expect(one.probe.callCount + two.probe.callCount).to.equal(2)
  })

  it('the ignore flag is read case-insensitively: TRUE skips AWS_ENDPOINT_URL', () => {
    process.env.AWS_IGNORE_CONFIGURED_ENDPOINT_URLS = 'TRUE'
    process.env.AWS_ENDPOINT_URL = 'http://global.internal:9000'
    expect(resolveStorageS3Endpoint()).to.equal(undefined)
  })

  it('AWS_IGNORE_CONFIGURED_ENDPOINT_URLS=false does not skip AWS_ENDPOINT_URL', () => {
    process.env.AWS_IGNORE_CONFIGURED_ENDPOINT_URLS = 'false'
    process.env.AWS_ENDPOINT_URL = 'http://global.internal:9000'
    expect(resolveStorageS3Endpoint()).to.equal('http://global.internal:9000')
    expect(warn.callCount).to.equal(1)
  })

  it('under the ignore flag no SDK but storage reads the old variables, so one next to the new variable is not warned about', () => {
    process.env.AWS_IGNORE_CONFIGURED_ENDPOINT_URLS = 'true'
    process.env.PIPESHUB_STORAGE_S3_ENDPOINT = 'http://new.internal:9000'
    process.env.AWS_ENDPOINT_URL = 'http://global.internal:9000'
    resolveStorageS3Endpoint()
    process.env.AWS_ENDPOINT_URL_S3 = 'http://legacy.internal:9000'
    expect(resolveStorageS3Endpoint()).to.equal('http://new.internal:9000')
    expect(warn.called).to.equal(false)
  })

  it('under the ignore flag the fallback warning says storage is the only reader and does not mention boto3', () => {
    process.env.AWS_IGNORE_CONFIGURED_ENDPOINT_URLS = 'true'
    process.env.AWS_ENDPOINT_URL_S3 = 'http://legacy.internal:9000'
    expect(resolveStorageS3Endpoint()).to.equal('http://legacy.internal:9000')
    expect(warn.callCount).to.equal(1)
    expect(warn.firstCall.args[0]).to.equal(LEGACY_ENDPOINT_WARNINGS.fallbackOnlyReader)
    expect(String(warn.firstCall.args[0])).not.to.contain('boto3')
    expect(warn.firstCall.args[1]).to.include({ variable: 'AWS_ENDPOINT_URL_S3' })
  })
})
