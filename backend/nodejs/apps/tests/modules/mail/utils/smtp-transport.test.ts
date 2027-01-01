import 'reflect-metadata'
import { expect } from 'chai'
import { CONFIG_SECRET_PLACEHOLDER } from '../../../../src/modules/configuration_manager/utils/maskConfigSecrets'
import {
  savedLoginNewlyUnencrypted,
  smtpSettingsProblem,
  smtpTransportOptions,
} from '../../../../src/modules/mail/utils/smtp-transport'
import { envGuard } from '../../../helpers/env-guard'
import { startFakeSmtpServer, FakeSmtpServer } from '../../../helpers/fake-smtp-server'
import { REFUSED_PORT } from '../../../helpers/refused-port'

// Against a real SMTP conversation on a loopback port, so what is checked is
// what nodemailer does with these settings, not a stub of it.
describe('mail/utils/smtp-transport', () => {
  const env = envGuard()
  beforeEach(() => env.snapshot())
  afterEach(() => env.restore())

  describe('smtpSettingsProblem', () => {
    let server: FakeSmtpServer | undefined

    afterEach(async () => {
      await server?.close()
      server = undefined
    })

    // The fake server has no TLS, so every case that goes past EHLO allows that.
    const settings = (port: number, username?: string, password?: string) => ({
      host: '127.0.0.1', port, fromEmail: 'noreply@example.com', allowUnencrypted: true,
      ...(username ? { username } : {}), ...(password ? { password } : {}),
    })

    it('refuses a server without STARTTLS before signing in, unless an admin allowed it', async () => {
      server = await startFakeSmtpServer({ user: 'mailer', pass: 'right' })
      const strict = { ...settings(server.port, 'mailer', 'right'), allowUnencrypted: false }

      expect(await smtpSettingsProblem(strict)).to.equal('tls')
      expect(server.logins).to.deep.equal([])
    })

    it('does not sign in without STARTTLS with settings saved before the choice existed, when hardened', async () => {
      process.env.PIPESHUB_HARDENED = 'true'
      server = await startFakeSmtpServer({ user: 'mailer', pass: 'right' })
      const { allowUnencrypted: _unset, ...stored } = settings(server.port, 'mailer', 'right')

      expect(await smtpSettingsProblem(stored)).to.equal('tls')
      expect(server.logins).to.deep.equal([])
    })

    it('still signs in with such settings on the compatibility profile, so an upgrade does not stop mail', async () => {
      delete process.env.PIPESHUB_HARDENED
      server = await startFakeSmtpServer({ user: 'mailer', pass: 'right' })
      const { allowUnencrypted: _unset, ...stored } = settings(server.port, 'mailer', 'right')

      expect(await smtpSettingsProblem(stored)).to.equal(null)
      expect(server.logins).to.deep.equal(['mailer:right'])
    })

    it('accepts settings the server signs in with', async () => {
      server = await startFakeSmtpServer({ user: 'mailer', pass: 'right' })

      expect(await smtpSettingsProblem(settings(server.port, 'mailer', 'right'))).to.equal(null)
      expect(server.logins).to.deep.equal(['mailer:right'])
    })

    it('reports a rejected username or password as auth', async () => {
      server = await startFakeSmtpServer({ user: 'mailer', pass: 'right' })
      const errors: unknown[] = []

      const problem = await smtpSettingsProblem(settings(server.port, 'mailer', 'wrong'), (e) => errors.push(e))

      expect(problem).to.equal('auth')
      expect(errors).to.have.lengthOf(1, 'the server error is handed over for the log')
    })

    it('reports a host and port nothing answers on as unreachable', async () => {
      expect(await smtpSettingsProblem(settings(REFUSED_PORT, 'mailer', 'right'))).to.equal('unreachable')
    })

    it('reports a host that may not be reached as unreachable, without connecting to it', async () => {
      server = await startFakeSmtpServer({ user: 'mailer', pass: 'right' })
      const refused = { ...settings(server.port, 'mailer', 'right'), connectAddress: null }

      expect(await smtpSettingsProblem(refused)).to.equal('unreachable')
      expect(server.logins).to.deep.equal([])
    })

    it('reports any other refusal as rejected', async () => {
      server = await startFakeSmtpServer({ user: 'mailer', pass: 'right', greeting: '554 5.7.1 Go away\r\n' })

      expect(await smtpSettingsProblem(settings(server.port, 'mailer', 'right'))).to.equal('rejected')
    })

    it('connects without signing in when no username is set', async () => {
      server = await startFakeSmtpServer({ user: 'mailer', pass: 'right' })

      expect(await smtpSettingsProblem(settings(server.port))).to.equal(null)
      expect(server.logins).to.deep.equal([])
    })
  })

  describe('smtpTransportOptions', () => {
    it('never lets an attachment read a local file or fetch a URL', () => {
      const options = smtpTransportOptions({ host: 'h', port: 25, fromEmail: 'a@b.c' })
      expect(options).to.include({ disableFileAccess: true, disableUrlAccess: true })
    })

    it('speaks TLS from the start on 465 only', () => {
      expect(smtpTransportOptions({ host: 'h', port: 465, fromEmail: 'a@b.c' })).to.include({ port: 465, secure: true })
      for (const port of [25, 587, 2525, 0]) {
        expect(smtpTransportOptions({ host: 'h', port, fromEmail: 'a@b.c' }).secure).to.equal(false)
      }
    })

    it('requires STARTTLS on every other port when unencrypted mail is not allowed', () => {
      const required = (port: number, allowUnencrypted?: boolean) =>
        smtpTransportOptions({ host: 'h', port, fromEmail: 'a@b.c', allowUnencrypted }).requireTLS
      for (const port of [25, 587, 2525, 0]) {
        expect(required(port, false), String(port)).to.equal(true)
        expect(required(port, true), String(port)).to.equal(false)
      }
      expect(required(465, false)).to.equal(false)
    })

    it('follows the security profile for settings saved before the choice existed', () => {
      const required = (port: number, allowUnencrypted?: boolean) =>
        smtpTransportOptions({ host: 'h', port, fromEmail: 'a@b.c', allowUnencrypted }).requireTLS
      for (const hardened of [true, false]) {
        process.env.PIPESHUB_HARDENED = String(hardened)
        for (const port of [25, 587, 2525, 0]) {
          expect(required(port), `${port} ${hardened}`).to.equal(hardened)
          // A choice that was made holds on either profile.
          expect(required(port, false), `${port} ${hardened}`).to.equal(true)
          expect(required(port, true), `${port} ${hardened}`).to.equal(false)
        }
        expect(required(465), String(hardened)).to.equal(false)
      }
    })

    it('asks for the saved login again only when it would newly go unencrypted', () => {
      const M = CONFIG_SECRET_PLACEHOLDER
      const saved = { host: 'h', username: 'u', password: 'p', allowUnencrypted: false }
      const allow = { allowUnencrypted: true }
      expect(savedLoginNewlyUnencrypted({ ...allow, host: M, username: M, password: M }, saved)).to.equal(true)
      expect(savedLoginNewlyUnencrypted({ ...allow, host: M, username: 'u', password: M }, saved)).to.equal(true)
      expect(savedLoginNewlyUnencrypted({ ...allow, host: M, username: 'u', password: 'p' }, saved)).to.equal(false)
      expect(savedLoginNewlyUnencrypted({ ...allow, username: M, password: M }, { ...saved, ...allow })).to.equal(false)
      expect(savedLoginNewlyUnencrypted({ allowUnencrypted: false, username: M, password: M }, saved)).to.equal(false)
      // Settings without the choice needed TLS so far only on the hardened profile.
      process.env.PIPESHUB_HARDENED = 'true'
      expect(savedLoginNewlyUnencrypted({ ...allow, username: M, password: M }, { host: 'h' })).to.equal(true)
      process.env.PIPESHUB_HARDENED = 'false'
      expect(savedLoginNewlyUnencrypted({ ...allow, username: M, password: M }, { host: 'h' })).to.equal(false)
      process.env.PIPESHUB_HARDENED = 'true'
      expect(savedLoginNewlyUnencrypted({ ...allow, username: M, password: M }, null)).to.equal(false)
    })

    it('defaults the port to 587 and signs in only with a username', () => {
      expect(smtpTransportOptions({ host: 'h', port: 0, fromEmail: 'a@b.c' })).to.include({ port: 587 })
      expect(smtpTransportOptions({ host: 'h', port: 25, fromEmail: 'a@b.c' })).not.to.have.property('auth')
      expect(smtpTransportOptions({ host: 'h', port: 25, fromEmail: 'a@b.c', username: 'u', password: 'p' }).auth)
        .to.deep.equal({ user: 'u', pass: 'p' })
    })

    it('connects to the hostname of a host saved as a URL', () => {
      expect(smtpTransportOptions({ host: 'https://smtp.example.com/', port: 587, fromEmail: 'a@b.c' }).host)
        .to.equal('smtp.example.com')
    })
  })

  it('checks settings whose host was typed as a URL against the server it names', async () => {
    const server = await startFakeSmtpServer({ user: 'mailer', pass: 'right' })
    try {
      expect(await smtpSettingsProblem({
        host: 'smtp://127.0.0.1/', port: server.port, fromEmail: 'noreply@example.com',
        username: 'mailer', password: 'right', allowUnencrypted: true,
      })).to.equal(null)
    } finally {
      await server.close()
    }
  })
})
