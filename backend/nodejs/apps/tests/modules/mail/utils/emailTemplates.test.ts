import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import Handlebars from 'handlebars'

describe('mail/utils/emailTemplates', () => {
  let emailTemplates: typeof import('../../../../src/modules/mail/utils/emailTemplates')

  before(() => {
    emailTemplates = require('../../../../src/modules/mail/utils/emailTemplates')
  })

  afterEach(() => {
    sinon.restore()
  })

  describe('Handlebars helper: checkIfLengthLT5', () => {
    let helper: Function

    before(function () {
      helper = (Handlebars.helpers as any)['checkIfLengthLT5']
      if (!helper) this.skip()
    })

    it('should call inverse when str is null', () => {
      const options = {
        fn: sinon.stub().returns('fn'),
        inverse: sinon.stub().returns('inverse'),
      }
      helper.call({}, null, options)
      expect(options.inverse.calledOnce).to.be.true
      expect(options.fn.called).to.be.false
    })

    it('should call fn when str.length < 5', () => {
      const options = {
        fn: sinon.stub().returns('fn'),
        inverse: sinon.stub().returns('inverse'),
      }
      helper.call({}, 'abc', options)
      expect(options.fn.calledOnce).to.be.true
      expect(options.inverse.called).to.be.false
    })

    it('should call inverse when str.length >= 5', () => {
      const options = {
        fn: sinon.stub().returns('fn'),
        inverse: sinon.stub().returns('inverse'),
      }
      helper.call({}, 'hello world', options)
      expect(options.inverse.calledOnce).to.be.true
      expect(options.fn.called).to.be.false
    })

    it('should call inverse when str is exactly length 5', () => {
      const options = {
        fn: sinon.stub().returns('fn'),
        inverse: sinon.stub().returns('inverse'),
      }
      helper.call({}, '12345', options)
      expect(options.inverse.calledOnce).to.be.true
    })
  })

  describe('Handlebars helper: checkIfLengthGTE5', () => {
    let helper: Function

    before(function () {
      helper = (Handlebars.helpers as any)['checkIfLengthGTE5']
      if (!helper) this.skip()
    })

    it('should call fn when str is null', () => {
      const options = {
        fn: sinon.stub().returns('fn'),
        inverse: sinon.stub().returns('inverse'),
      }
      helper.call({}, null, options)
      expect(options.fn.calledOnce).to.be.true
      expect(options.inverse.called).to.be.false
    })

    it('should call fn when str.length >= 5', () => {
      const options = {
        fn: sinon.stub().returns('fn'),
        inverse: sinon.stub().returns('inverse'),
      }
      helper.call({}, 'hello world', options)
      expect(options.fn.calledOnce).to.be.true
      expect(options.inverse.called).to.be.false
    })

    it('should call inverse when str.length < 5', () => {
      const options = {
        fn: sinon.stub().returns('fn'),
        inverse: sinon.stub().returns('inverse'),
      }
      helper.call({}, 'abc', options)
      expect(options.inverse.calledOnce).to.be.true
      expect(options.fn.called).to.be.false
    })

    it('should call fn when str is exactly length 5', () => {
      const options = {
        fn: sinon.stub().returns('fn'),
        inverse: sinon.stub().returns('inverse'),
      }
      helper.call({}, '12345', options)
      expect(options.fn.calledOnce).to.be.true
    })
  })

  describe('Template exports', () => {
    it('loginWithOTPRequest should compile and return HTML', () => {
      const result = emailTemplates.loginWithOTPRequest({ name: 'John', otp: '12345' })
      expect(result).to.be.a('string')
      expect(result.length).to.be.greaterThan(0)
    })

    it('suspiciousLoginAttempt should compile and return HTML', () => {
      const result = emailTemplates.suspiciousLoginAttempt({ name: 'John' })
      expect(result).to.be.a('string')
      expect(result.length).to.be.greaterThan(0)
    })

    it('resetPassword should compile and return HTML', () => {
      const result = emailTemplates.resetPassword({ name: 'John', link: 'http://example.com/reset' })
      expect(result).to.be.a('string')
      expect(result.length).to.be.greaterThan(0)
    })

    it('resetPassword says reset by default and set when the person has no password yet', () => {
      const reset = emailTemplates.resetPassword({ name: 'John', link: 'http://example.com/reset' })
      expect(reset).to.include('reset the password').and.to.include('Reset password</a>')
      expect(reset).to.not.include('Set password</a>')
      const setup = emailTemplates.resetPassword({ name: 'John', link: 'http://example.com/reset', setup: true })
      expect(setup).to.include('set a password').and.to.include('Set password</a>')
      expect(setup).to.not.include('Reset password</a>')
    })

    it('resetEmail should compile and return HTML', () => {
      const result = emailTemplates.resetEmail({ name: 'John', link: 'http://example.com' })
      expect(result).to.be.a('string')
      expect(result.length).to.be.greaterThan(0)
    })

    // The link is signed to last 20 minutes (jwtGeneratorForValidateEmailLink).
    it('resetEmail should tell the reader the link lasts 20 minutes', () => {
      const result = emailTemplates.resetEmail({ name: 'John', link: 'http://example.com' })
      expect(result).to.include('this link will expire in 20 minutes')
      expect(result).to.not.include('14 days')
    })

    it('accountCreation should compile and return HTML', () => {
      const result = emailTemplates.accountCreation({ name: 'Acme Corp' })
      expect(result).to.be.a('string')
      expect(result.length).to.be.greaterThan(0)
    })

    it('appUserInvite should compile and return HTML', () => {
      const result = emailTemplates.appUserInvite({ name: 'Jane', link: 'http://invite.example.com' })
      expect(result).to.be.a('string')
      expect(result.length).to.be.greaterThan(0)
    })

    it('appUserInvite tells only a returning person that their earlier account comes back', () => {
      const text = (data: Record<string, unknown>) =>
        emailTemplates.appUserInvite({ invitee: 'Ada', orgName: 'Acme', ...data }).replace(/\s+/g, ' ')
      expect(text({ rejoin: true })).to.include('invited you to re-join').and.to.include('You had an account here before.')
      expect(text({})).to.include('invited you to join').and.not.to.include('You had an account here before.')
    })

    it('orgEmailVerification should compile and return HTML', () => {
      const result = emailTemplates.orgEmailVerification({
        name: 'Acme Corp',
        link: 'http://example.com/verify',
      })
      expect(result).to.be.a('string')
      expect(result.length).to.be.greaterThan(0)
    })

    it('connectorAccountConnect names the source, the inviter and the opt-out link', () => {
      const data = {
        orgName: 'Acme',
        connectorName: 'Team Notion',
        sourceName: 'Notion',
        link: 'https://app.test/connect-account?token=t1',
        optOutLink: 'https://app.test/connect-account?token=t1&optOut=1',
        reconnect: false,
        inviterName: 'Ada <Admin>',
        expiresInDays: 7,
      }
      const invite = emailTemplates.connectorAccountConnect(data)
      expect(invite).to.match(/Connect your\s+<strong[^>]*>Notion<\/strong>\s+account/)
      expect(invite).to.include('Ada &lt;Admin&gt;')
      expect(invite).to.include('href="https://app.test/connect-account?token=t1&optOut=1"')
      expect(invite).to.include('This link works for 7 days.')

      expect(invite).to.match(/from Acme asked you to connect\s+your Notion account\./)
      expect(invite).to.include('Connector: Team Notion')

      const reconnect = emailTemplates.connectorAccountConnect({ ...data, reconnect: true, inviterName: null })
      expect(reconnect).to.match(/Reconnect your\s+<strong[^>]*>Notion<\/strong>\s+account/)
      expect(reconnect).to.not.include('asked you to connect')

      const noOrg = emailTemplates.connectorAccountConnect({ ...data, orgName: null })
      expect(noOrg).to.match(/<\/strong>\s+asked you to connect\s+your Notion account\./)
      expect(noOrg).to.not.match(/from\s+(asked|null)/)
    })

    it('connectorAccountConnect names the workspace to choose, or says who can tell', () => {
      const data = {
        connectorName: 'Team Notion',
        sourceName: 'Notion',
        link: 'https://app.test/connect-account?token=t1',
        optOutLink: 'https://app.test/connect-account?token=t1&optOut=1',
        expiresInDays: 7,
        asksForWorkspace: true,
        connectorPhrase: 'the Team Notion connector',
      }
      const named = emailTemplates.connectorAccountConnect({ ...data, workspaceName: '<b>Acme</b>', addNoun: true })
      expect(named).to.match(/Choose the <strong[^>]*>&lt;b&gt;Acme&lt;\/b&gt;<\/strong>\s+workspace when Notion asks\./)

      const unknown = emailTemplates.connectorAccountConnect({ ...data, workspaceName: null })
      expect(unknown).to.match(
        /Notion may ask which workspace to choose\. Your admin can\s+tell you which one the Team Notion connector uses\./,
      )

      // A token connector: Notion never asks there.
      const token = emailTemplates.connectorAccountConnect({ ...data, pastesToken: true, workspaceName: 'Acme' })
      expect(token).to.match(/Create the token in <strong[^>]*>Acme<\/strong>\./)
      expect(token).to.not.include('Notion asks')
      const tokenUnknown = emailTemplates.connectorAccountConnect({ ...data, pastesToken: true, workspaceName: null })
      expect(tokenUnknown).to.match(/Your admin can tell you which Notion workspace the Team Notion connector uses\./)

      // The sender says whether the noun is wanted and how to name the connector.
      const sent = emailTemplates.connectorAccountConnect({ ...data, workspaceName: 'Acme', addNoun: true })
      expect(sent).to.match(/Choose the <strong[^>]*>Acme<\/strong> workspace when Notion asks\./)
      const said = emailTemplates.connectorAccountConnect({ ...data, workspaceName: 'Acme Workspace', addNoun: false })
      expect(said).to.match(/Choose <strong[^>]*>Acme Workspace<\/strong> when Notion asks\./)

      const other = emailTemplates.connectorAccountConnect({ ...data, asksForWorkspace: false })
      expect(other).to.not.include('workspace')
    })

    it('should throw when templateData is null (compileTemplate guard)', () => {
      expect(() => emailTemplates.loginWithOTPRequest(null as any)).to.throw('Invalid templateData')
    })

    it('should handle empty templateData object', () => {
      const result = emailTemplates.loginWithOTPRequest({})
      expect(result).to.be.a('string')
    })
  })
  describe('sandboxCapacityAlert', () => {
    // Built the same way the platform alert handler builds it.
    let build: typeof import('../../../../src/modules/notification/utils/sandbox-capacity-mail').buildSandboxCapacityMail
    let getEmailContent: typeof import('../../../../src/modules/mail/utils/email-content').getEmailContent

    before(() => {
      build = require('../../../../src/modules/notification/utils/sandbox-capacity-mail').buildSandboxCapacityMail
      getEmailContent = require('../../../../src/modules/mail/utils/email-content').getEmailContent
    })

    const { parseSandboxCapacityAlert } = require('../../../../src/modules/notification/utils/sandbox-capacity-alert')
    const payload = (overrides: Record<string, unknown> = {}) => ({
      v: 1,
      alertId: 'a1',
      level: 'warning',
      host: 'pipeshub-7d9c',
      memorySource: 'host',
      windowMinutes: 30,
      runs: 412,
      waited: 57,
      refused: 0,
      busyPercent: 72,
      refusedPercent: 0,
      longestWaitSeconds: 118,
      slotWaitSeconds: 120,
      reason: 'memory',
      limit: { current: 3, ceiling: 6, floor: 2 },
      hostMemoryTotalGb: 16,
      hostMemoryFreeGb: 1.1,
      ...overrides,
    })
    const mail = (overrides: Record<string, unknown> = {}, type = 'SANDBOX_CAPACITY_WARNING') => {
      const parsed = parseSandboxCapacityAlert({ type, payload: payload(overrides) })
      if (!parsed.ok) throw new Error(parsed.reason)
      return build(parsed.alert)
    }
    const render = (overrides: Record<string, unknown> = {}) =>
      getEmailContent('sandboxCapacityAlert', mail(overrides)!.templateData as never)

    it('lists the action for each reason', () => {
      expect(render({ reason: 'memory' })).to.contain('Add memory to the host')
      expect(render({ reason: 'cpu' })).to.contain('Add CPU cores to the host')
      expect(render({ reason: 'slots' })).to.contain('SANDBOX_MAX_TOTAL')
      expect(render()).to.contain('load alerts guide')
    })

    it('shows the indexing paragraph only when indexing slowed down for memory', () => {
      expect(render()).to.not.contain('Already done')
      const html = render({ indexingSlowedSince: '2026-11-16T10:13:40Z' })
      expect(html).to.contain('Already done')
      expect(html).to.contain('10:13 UTC')
    })

    it('labels the memory row for the code runner and uses its action when the memory is the sidecar', () => {
      const html = render({ memorySource: 'sidecar' })
      expect(html).to.contain('Code runner memory free / total')
      expect(html).to.contain('sandbox.dind.resources')
      expect(render()).to.contain('Host memory free / total')
    })

    it('leaves the memory row out when the values are unknown', () => {
      const html = render({ hostMemoryTotalGb: null, hostMemoryFreeGb: null })
      expect(html).to.not.contain('memory free / total')
    })

    it('ignores free text in the event', () => {
      const html = render({ reasonText: '<script>alert(1)</script>', indexingText: 'x' })
      expect(html).to.not.contain('script')
      expect(html).to.contain('Free memory on the host was low')
    })

    it('puts the brand product name in the subject', () => {
      expect(mail()!.subject).to.equal('PipesHub: code runs in chat are waiting for capacity')
    })

    it('has no email for a resolved notice', () => {
      expect(mail({}, 'SANDBOX_CAPACITY_RESOLVED')).to.equal(null)
    })

    it('refuses data missing the required fields', () => {
      expect(() => getEmailContent('sandboxCapacityAlert', { heading: 'x' })).to.throw('sandboxCapacityAlert requires')
    })
  })
})
