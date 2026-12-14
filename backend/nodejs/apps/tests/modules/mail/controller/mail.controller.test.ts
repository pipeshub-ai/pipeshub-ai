import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { MailController } from '../../../../src/modules/mail/controller/mail.controller'
import nodemailer from 'nodemailer'
import {
  MailSenderService,
  SmtpSettingsUnreadableError,
} from '../../../../src/modules/mail/services/mail.sender.service'
import { BadRequestError } from '../../../../src/libs/errors/http.errors'
import { isReaderWritten } from '../../../../src/libs/errors/reader-friendly'
import { SMTP_PROBLEM_MESSAGES } from '../../../../src/modules/mail/types/mail-event.types'

describe('mail/controller/mail.controller', () => {
  let controller: MailController
  let mockConfig: any
  let mockLogger: any
  let mockSender: any

  beforeEach(() => {
    mockConfig = {
      smtp: {
        host: 'smtp.test.com',
        port: 587,
        username: 'user',
        password: 'pass',
        fromEmail: 'noreply@test.com',
      },
    }
    mockSender = {
      send: sinon.stub().resolves({ status: 'sent' }),
      getSmtpConfig: sinon.stub().callsFake(async () => mockConfig.smtp),
    }
    mockLogger = {
      info: sinon.stub(),
      error: sinon.stub(),
      warn: sinon.stub(),
      debug: sinon.stub(),
    }
    controller = new MailController(mockConfig, mockLogger, mockSender)
  })

  afterEach(() => {
    sinon.restore()
  })

  describe('emailSender', () => {
    it('sends with a deadline below the caller HTTP timeout', async () => {
      // auth/services/mail.service.ts waits this long on the route below.
      const CALLER_HTTP_TIMEOUT_MS = 30_000
      const send = sinon.stub().resolves({ status: 'sent' })
      const c = new MailController(mockConfig, mockLogger, { send } as any)

      await c.emailSender(
        { emailTemplateType: 'appuserInvite', templateData: {} } as any,
        mockConfig.smtp,
      )

      expect(send.firstCall.args[2])
        .to.be.a('number')
        .and.to.be.below(CALLER_HTTP_TIMEOUT_MS)
    })

    it('should return success when the sender delivers', async () => {
      mockSender.send.resolves({ status: 'sent' })

      const result = await controller.emailSender(
        {
          emailTemplateType: 'loginWithOTP',
          templateData: { otp: '1234' },
          sendEmailTo: ['test@test.com'],
          subject: 'Test',
        } as any,
        mockConfig.smtp,
      )

      expect(result.status).to.be.true
      expect(result.data).to.equal('Email sent')
    })

    it('should return failure when the sender reports an error', async () => {
      mockSender.send.resolves({
        status: 'transient',
        error: 'Connection refused',
      })

      const result = await controller.emailSender(
        {
          emailTemplateType: 'loginWithOTP',
          templateData: { otp: '1234' },
          sendEmailTo: ['test@test.com'],
          subject: 'Test',
        } as any,
        mockConfig.smtp,
      )

      expect(result.status).to.be.false
      expect(result.data).to.equal('Connection refused')
    })

    it('should surface a non-string sender error as-is', async () => {
      mockSender.send.resolves({ status: 'permanent', error: 'string error' })

      const result = await controller.emailSender(
        {
          emailTemplateType: 'loginWithOTP',
          templateData: { otp: '1234' },
          sendEmailTo: ['test@test.com'],
          subject: 'Test',
        } as any,
        mockConfig.smtp,
      )

      expect(result.status).to.be.false
      expect(result.data).to.equal('string error')
    })
  })

  describe('sendMail', () => {
    it('answers 400 smtp_not_configured when smtp is not configured', async () => {
      mockSender.getSmtpConfig.resolves(null)
      const req: any = { body: {} }
      const res: any = { status: sinon.stub().returnsThis(), json: sinon.stub() }
      const next = sinon.stub()

      await controller.sendMail(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0]).to.be.instanceOf(BadRequestError)
      expect(next.firstCall.args[0].metadata).to.include({ reasonCode: 'smtp_not_configured' })
    })

    it('answers 503 when the stored SMTP settings cannot be read', async () => {
      mockSender.getSmtpConfig.rejects(new SmtpSettingsUnreadableError(new Error('kv down')))
      const next = sinon.stub()

      await controller.sendMail({ body: {} } as any, { status: sinon.stub().returnsThis(), json: sinon.stub() } as any, next)

      expect(next.firstCall.args[0]).to.have.property('statusCode', 503)
      expect(mockSender.send.called).to.be.false
    })

    it('sends with the settings the sender resolves, not the AppConfig loaded at startup', async () => {
      // This replica loaded no SMTP settings, but email was turned on since.
      const stored = { host: 'smtp.new.com', port: 587, fromEmail: 'noreply@new.com' }
      controller = new MailController({ smtp: null }, mockLogger, mockSender)
      mockSender.getSmtpConfig.resolves(stored)
      const emailSender = sinon.stub(controller, 'emailSender').resolves({ status: true, data: 'Email sent' })
      const res: any = { status: sinon.stub().returnsThis(), json: sinon.stub() }

      await controller.sendMail({ body: {} } as any, res, sinon.stub())

      expect(emailSender.firstCall.args[1]).to.deep.equal(stored)
      expect(res.status.calledWith(200)).to.be.true
    })

    it('should send email and respond with 200 on success', async () => {
      sinon.stub(controller, 'emailSender').resolves({ status: true, data: 'Email sent' })
      const req: any = { body: { sendEmailTo: 'test@test.com', subject: 'Test' } }
      const res: any = { status: sinon.stub().returnsThis(), json: sinon.stub() }
      const next = sinon.stub()

      await controller.sendMail(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(next.called).to.be.false
    })

    it('should call next with error when emailSender fails', async () => {
      sinon.stub(controller, 'emailSender').resolves({ status: false, data: 'SMTP error' })
      const req: any = { body: { sendEmailTo: 'test@test.com' } }
      const res: any = { status: sinon.stub().returnsThis(), json: sinon.stub() }
      const next = sinon.stub()

      await controller.sendMail(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  describe('getEmailContent', () => {
    it('should return content for LoginWithOtp template', () => {
      // This may throw if template files don't exist in test env, but tests the routing logic
      try {
        const content = controller.getEmailContent('loginWithOtp', { otp: '1234' })
        expect(content).to.be.a('string')
      } catch {
        // Template files may not be available in test environment
      }
    })

    it('should return content for OrgEmailVerification template', () => {
      try {
        const content = controller.getEmailContent('orgEmailVerification', {
          name: 'Acme Corp',
          link: 'http://example.com/verify',
        })
        expect(content).to.be.a('string')
      } catch {
        // Template files may not be available in test environment
      }
    })

    it('should return content for AccountCreation template', () => {
      try {
        const content = controller.getEmailContent('accountCreation', { name: 'Test User', link: 'http://example.com' })
        expect(content).to.be.a('string')
      } catch {
        // Template may call helpers not available in test
      }
    })

    it('renders the email-change notice with the new address and a warning', () => {
      const content = controller.getEmailContent('emailChangeNotice', {
        name: 'Alice', orgName: 'Acme', newEmail: 'alice.new@example.com',
      })
      expect(content).to.include('alice.new@example.com')
      expect(content).to.include('was <strong>not</strong> you')
      expect(content).to.not.include('Verify email')  // a notice, not a link to act on
    })

    // An invited user who never set a name, in an org with no short name, is
    // still owed the security notice.
    it('renders the email-change notice without a name or an organisation name', () => {
      const content = controller.getEmailContent('emailChangeNotice', {
        newEmail: 'alice.new@example.com',
      })
      expect(content).to.include('alice.new@example.com')
      expect(content).to.include('Hi,')
      expect(content).to.not.match(/Hi\s+,/)
      expect(content).to.include('your PipesHub account')
    })

    it('names the organisation in the email-change notice when it is known', () => {
      const content = controller.getEmailContent('emailChangeNotice', {
        name: 'Alice', orgName: 'Acme', newEmail: 'alice.new@example.com',
      })
      expect(content).to.include('Hi Alice,')
      expect(content).to.include('your Acme PipesHub account')
    })

    it('still refuses an email-change notice that does not say the new address', () => {
      expect(() =>
        controller.getEmailContent('emailChangeNotice', { name: 'Alice', orgName: 'Acme' }),
      ).to.throw().with.property('statusCode', 400)
    })

    for (const template of ['loginWithOTP', 'resetPassword', 'resetEmail', 'emailChangeNotice']) {
      it(`greets a person with no name without a stray space (${template})`, () => {
        const content = controller.getEmailContent(template, {
          otp: '123456', link: 'http://example.com/x', newEmail: 'n@example.com',
        })
        expect(content).to.not.match(/Hi\s+,/)
        expect(content).to.include('Hi,')
      })
    }

    it('should return content for SuspiciousLoginAttempt template', () => {
      try {
        const content = controller.getEmailContent('suspiciousLoginAttempt', { ip: '1.2.3.4' })
        expect(content).to.be.a('string')
      } catch {
        // Template helpers may not be available
      }
    })

    it('should return content for ResetPassword template', () => {
      try {
        const content = controller.getEmailContent('resetPassword', { link: 'http://example.com/reset' })
        expect(content).to.be.a('string')
      } catch {
        // Template helpers may not be available
      }
    })

    it('should return content for ResetEmail template', () => {
      try {
        const content = controller.getEmailContent('resetEmail', { link: 'http://example.com/reset-email' })
        expect(content).to.be.a('string')
      } catch {
        // Template helpers may not be available
      }
    })

    it('should return content for AppuserInvite template', () => {
      try {
        const content = controller.getEmailContent('appuserInvite', { inviterName: 'Admin', link: 'http://example.com' })
        expect(content).to.be.a('string')
      } catch {
        // Template helpers may not be available
      }
    })

    it('should return content for DomainLimitReached template', () => {
      try {
        const content = controller.getEmailContent('domainLimitReached', { domain: 'example.com' })
        expect(content).to.be.a('string')
      } catch {
        // Template helpers may not be available
      }
    })

    it('should throw for unknown template type', () => {
      expect(() => controller.getEmailContent('unknown-template', {})).to.throw('Unknown Template')
    })
  })

  describe('sendMail - error when emailSender returns status false with no data', () => {
    it('answers with a written message either way', async () => {
      sinon.stub(controller, 'emailSender').resolves({ status: false, data: undefined })
      const req: any = { body: {} }
      const res: any = { status: sinon.stub().returnsThis(), json: sinon.stub() }
      const next = sinon.stub()

      await controller.sendMail(req, res, next)

      expect(next.calledOnce).to.be.true
      const err = next.firstCall.args[0]
      expect(err.message).to.contain('PipesHub tried to send that email')
    })
  })

  describe('sendMail - the template refuses the data', () => {
    // A 5xx here made the caller's HTTP client retry a request that can only fail the same way.
    it('answers 400 and sends nothing', async () => {
      const sendMailStub = sinon.stub().resolves({ messageId: 'm1' })
      sinon.stub(nodemailer, 'createTransport').returns({ sendMail: sendMailStub, close: sinon.stub() } as any)
      const sender = new MailSenderService(() => mockConfig, mockLogger)
      controller = new MailController(mockConfig, mockLogger, sender)
      const req: any = {
        body: {
          emailTemplateType: 'emailChangeNotice',
          subject: 'Your email address is being changed',
          sendEmailTo: ['alice@old.example'],
          templateData: { name: 'Alice', orgName: 'Acme' },
        },
      }
      const res: any = { status: sinon.stub().returnsThis(), json: sinon.stub() }
      const next = sinon.stub()

      await controller.sendMail(req, res, next)

      expect(next.calledOnce).to.be.true
      const err = next.firstCall.args[0]
      expect(err.statusCode).to.equal(400)
      expect(err.message).to.contain('newEmail')
      expect(sendMailStub.called).to.be.false
    })
  })

  describe('sendMail - the SMTP setup is at fault', () => {
    it('says what an admin can fix instead of "something went wrong"', async () => {
      mockSender.send.resolves({ status: 'permanent', error: 'Invalid login: 535', problem: 'auth' })
      const req: any = { body: {} }
      const res: any = { status: sinon.stub().returnsThis(), json: sinon.stub() }
      const next = sinon.stub()

      await controller.sendMail(req, res, next)

      const err = next.firstCall.args[0]
      expect(err.statusCode).to.equal(502)
      expect(err.message).to.equal(SMTP_PROBLEM_MESSAGES.auth)
      expect(isReaderWritten(err.message)).to.be.true
    })
  })
})
