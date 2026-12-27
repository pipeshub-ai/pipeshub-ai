import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import * as cmConfig from '../../../../src/modules/configuration_manager/config/config'
import * as encryptorModule from '../../../../src/libs/encryptor/encryptor'
import { Logger } from '../../../../src/libs/services/logger.service'
import { FixedClock } from '../../../../src/libs/types/clock'
import { PlatformFeatureFlags } from '../../../../src/modules/configuration_manager/services/platform-feature-flags.service'
import { FAIL_FAST_CACHE_TIMEOUT_MS } from '../../../../src/libs/services/cache/fail-fast-cache'
import { settlesAt } from '../../../helpers/settles-at'

/** Two flags that default to off. */
const FLAG_KEYS = { stored: 'ENABLE_API_TOOLSETS', unset: 'ENABLE_PROJECTS' } as const

describe('PlatformFeatureFlags', () => {
  let kvGet: sinon.SinonStub
  let clock: FixedClock
  let flags: PlatformFeatureFlags

  // Stored as the cipher writes it ("iv:ciphertext:tag"); the stub below decrypts the middle part.
  const store = (featureFlags: Record<string, boolean>) =>
    `${'ab'.repeat(12)}:${Buffer.from(JSON.stringify({ featureFlags })).toString('hex')}:${'cd'.repeat(16)}`

  beforeEach(() => {
    sinon.stub(cmConfig, 'loadConfigurationManagerConfig').returns({
      algorithm: 'aes-256-gcm',
      secretKey: 'k',
    } as any)
    const decrypt = sinon.stub().callsFake((v: string) => Buffer.from(v.split(':')[1]!, 'hex').toString())
    sinon.stub(encryptorModule.EncryptionService, 'getInstance').returns({ decrypt } as any)
    kvGet = sinon.stub().resolves(store({ [FLAG_KEYS.stored]: true }))
    clock = new FixedClock(1_000)
    flags = new PlatformFeatureFlags({ get: kvGet } as any, clock)
  })

  afterEach(() => sinon.restore())

  it('reads KV once for two calls within the TTL', async () => {
    expect(await flags.isEnabled(FLAG_KEYS.stored)).to.equal(true)
    clock.advance(9_999)
    expect(await flags.isEnabled(FLAG_KEYS.stored)).to.equal(true)
    expect(kvGet.callCount).to.equal(1)
  })

  it('re-reads after the TTL elapses', async () => {
    await flags.isEnabled(FLAG_KEYS.stored)
    clock.advance(10_000)
    kvGet.resolves(store({ [FLAG_KEYS.stored]: false }))
    expect(await flags.isEnabled(FLAG_KEYS.stored)).to.equal(false)
    expect(kvGet.callCount).to.equal(2)
  })

  it('collapses concurrent calls into one read', async () => {
    const results = await Promise.all([
      flags.isEnabled(FLAG_KEYS.stored),
      flags.isEnabled(FLAG_KEYS.stored),
      flags.isEnabled(FLAG_KEYS.unset),
    ])
    expect(results).to.deep.equal([true, true, false])
    expect(kvGet.callCount).to.equal(1)
  })

  it('serves the last good value when KV throws after the TTL', async () => {
    await flags.isEnabled(FLAG_KEYS.stored)
    clock.advance(10_000)
    kvGet.rejects(new Error('kv down'))
    expect(await flags.isEnabled(FLAG_KEYS.stored)).to.equal(true)
  })

  it('gives up on a hung read after 250 ms and keeps the last good value until the TTL passes', async () => {
    await flags.isEnabled(FLAG_KEYS.stored)
    clock.advance(10_000)
    kvGet.returns(new Promise(() => undefined)) // Redis paused: the read never settles
    expect(await settlesAt(FAIL_FAST_CACHE_TIMEOUT_MS, () => flags.isEnabled(FLAG_KEYS.stored))).to.equal(true)
    expect(await flags.isEnabled(FLAG_KEYS.stored)).to.equal(true)
    expect(kvGet.callCount, 'not read again within the TTL').to.equal(2)
  })

  it('says in the warning whether a last good value existed', async () => {
    const warn = sinon.stub(Logger.prototype, 'warn')
    const readFailures = () =>
      warn.args.filter(([message]) => message === 'Platform settings read failed; serving last good value')
    kvGet.rejects(new Error('kv down'))
    await flags.isEnabled(FLAG_KEYS.stored)
    expect(readFailures().map(([, meta]) => meta.has_last_good)).to.deep.equal([false])

    kvGet.resolves(store({ [FLAG_KEYS.stored]: true }))
    await flags.isEnabled(FLAG_KEYS.stored)
    clock.advance(10_000)
    kvGet.rejects(new Error('kv down'))
    await flags.isEnabled(FLAG_KEYS.stored)
    expect(readFailures().map(([, meta]) => meta.has_last_good)).to.deep.equal([false, true])
  })

  it('answers the safe value, not the release default, when the settings cannot be read', async () => {
    kvGet.rejects(new Error('kv down'))
    expect(await flags.isEnabled('ENABLE_ACTIONS'), 'on by default, off while unreadable').to.equal(false)
  })

  it('falls back to the default false when KV throws and nothing is cached', async () => {
    kvGet.rejects(new Error('kv down'))
    expect(await flags.isEnabled(FLAG_KEYS.stored)).to.equal(false)
  })

  it('returns false for an unknown key', async () => {
    expect(await flags.isEnabled('NOT_A_FLAG')).to.equal(false)
  })

  it('defaults a flag to false when the store has no entry', async () => {
    kvGet.resolves(null)
    expect(await flags.isEnabled(FLAG_KEYS.unset)).to.equal(false)
  })

  it('carries no container metadata: it is constructed directly and its clock and TTL have no bindings', () => {
    const keys = Reflect.getMetadataKeys(PlatformFeatureFlags).map(String)
    expect(keys.filter((k) => k.startsWith('inversify'))).to.deep.equal([])
  })
})
