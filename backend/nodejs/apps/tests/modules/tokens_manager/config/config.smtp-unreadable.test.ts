import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { loadAppConfig } from '../../../../src/modules/tokens_manager/config/config'
import { ConfigService } from '../../../../src/modules/tokens_manager/services/cm.service'
import { SecretUnavailable } from '../../../../src/libs/errors/encryption.errors'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'

// After a lost SECRET_KEY the stored SMTP settings cannot be read; the API must still start (the admin page that
// replaces them is served by it), and the mail paths re-read the settings and say they cannot be read.
describe('loadAppConfig with stored SMTP settings that cannot be read', () => {
  afterEach(() => {
    sinon.restore()
    registerUpstreams({})
  })

  const serviceWith = (smtp: () => Promise<unknown>) =>
    new Proxy({}, { get: (_t, name) => (name === 'getSmtpConfig' ? smtp : async () => 'http://unused:1') })

  it('starts with no cached SMTP copy', async () => {
    const unreadable = serviceWith(() => Promise.reject(new SecretUnavailable('tag_failure', '/services/smtp')))
    sinon.stub(ConfigService, 'getInstance').returns(unreadable as unknown as ConfigService)

    expect((await loadAppConfig()).smtp).to.equal(null)
  })

  it('still fails on any other error', async () => {
    const down = serviceWith(() => Promise.reject(new Error('store down')))
    sinon.stub(ConfigService, 'getInstance').returns(down as unknown as ConfigService)

    const outcome = await loadAppConfig().then(() => 'started', (e: unknown) => (e as Error).message)
    expect(outcome).to.equal('store down')
  })
})
