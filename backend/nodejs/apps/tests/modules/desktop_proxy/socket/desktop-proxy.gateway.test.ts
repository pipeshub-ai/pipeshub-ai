import 'reflect-metadata'
import { expect } from 'chai'
import jwt from 'jsonwebtoken'
import { Logger } from '../../../../src/libs/services/logger.service'
import { withCause } from '../../../../src/libs/errors/base.error'
import { UnauthorizedError } from '../../../../src/libs/errors/http.errors'
import { AuthTokenService } from '../../../../src/libs/services/authtoken.service'
import sinon from 'sinon'
import { DesktopProxySocketGateway } from '../../../../src/modules/desktop_proxy/socket/desktop-proxy.gateway'

describe('DesktopProxySocketGateway', () => {
  afterEach(() => {
    sinon.restore()
  })

  describe('extractToken', () => {
    const makeGateway = () =>
      new DesktopProxySocketGateway({ verifyToken: sinon.stub() } as never)

    it('returns the token from a well-formed Bearer value', () => {
      expect((makeGateway() as any).extractToken('Bearer token-123')).to.equal('token-123')
    })

    it('returns null for a missing, bare, or empty-Bearer token', () => {
      const gateway = makeGateway() as any
      expect(gateway.extractToken('')).to.equal(null)
      expect(gateway.extractToken('not-a-bearer-token')).to.equal(null)
      expect(gateway.extractToken('Bearer ')).to.equal(null)
    })
  })

  describe('getHandshakeToken', () => {
    it('reads the handshake auth token and defaults to empty string', () => {
      const gateway = new DesktopProxySocketGateway(
        { verifyToken: sinon.stub() } as never,
      ) as any
      const socketWith = { handshake: { auth: { token: 'Bearer t' } } }
      const socketWithout = { handshake: { auth: {} } }

      expect(gateway.getHandshakeToken(socketWith)).to.equal('Bearer t')
      expect(gateway.getHandshakeToken(socketWithout)).to.equal('')
    })
  })
})

describe('DesktopProxySocketGateway.isLocalFsDeviceOnline', () => {
  it('returns null before the namespace is attached', () => {
    const authTokenService = { verifyToken: sinon.stub() }
    const gateway = new DesktopProxySocketGateway(authTokenService as never)
    expect(gateway.isReady()).to.equal(false)
    expect(gateway.isLocalFsDeviceOnline('org-1', 'user-1', 'dev-a')).to.equal(null)
    expect(gateway.isDesktopConnected('org-1', 'user-1')).to.equal(null)
  })
})

describe('DesktopProxySocketGateway session checks', () => {
  const USER = '64b000000000000000000001'
  const OTHER = '64b000000000000000000002'
  const ORG = '64b0000000000000000000aa'

  afterEach(() => {
    sinon.restore()
  })

  const makeSocket = (data: Record<string, unknown> = {}) => ({
    handshake: { auth: { token: 'Bearer t' } },
    data: { ...data },
    disconnect: sinon.stub(),
  })

  const makeGateway = (sessions: Record<string, sinon.SinonStub>) =>
    new DesktopProxySocketGateway(
      { verifyToken: sinon.stub().resolves({ userId: USER, orgId: ORG, role: 'member', iat: 1_000, sst: 1_000_250, email: 'old@x.com' }) } as never,
      sessions as never,
    ) as any

  describe('authenticateHandshake', () => {
    it('refuses a revoked session with a message the desktop client treats as auth', async () => {
      const gateway = makeGateway({
        findSessionRefusal: sinon.stub().resolves('User not found, please login again'),
      })
      const socket = makeSocket()

      const error = await gateway.authenticateHandshake(socket)

      expect(error).to.be.instanceOf(Error)
      expect(error.message).to.match(/auth/i)
      expect(error.message).to.contain('User not found')
      expect(socket.data.userId).to.equal(undefined)
    })

    it('accepts a live session and records the token issue time and email', async () => {
      const findSessionRefusal = sinon.stub().resolves(null)
      const gateway = makeGateway({ findSessionRefusal })
      const socket = makeSocket()

      expect(await gateway.authenticateHandshake(socket)).to.equal(undefined)
      expect(socket.data).to.deep.equal({
        userId: USER,
        orgId: ORG,
        sessionStart: 1_000_250,
        email: 'old@x.com',
      })
      expect(findSessionRefusal.firstCall.args[0]).to.include({ userId: USER, orgId: ORG })
    })

    it('logs a refused token once, with why, and still answers it as an auth failure', async () => {
      const warn = sinon.stub(Logger.prototype, 'warn')
      const expired = withCause(new UnauthorizedError('Invalid token'), new jwt.TokenExpiredError('jwt expired', new Date(0)))
      const gateway = new DesktopProxySocketGateway(
        { verifyToken: sinon.stub().rejects(expired) } as never,
        { findSessionRefusal: sinon.stub().resolves(null) } as never,
      ) as any

      const error = await gateway.authenticateHandshake(makeSocket())

      expect(error.message).to.equal('Authentication token expired')
      expect(warn.calledOnce).to.be.true
      expect(warn.firstCall.args[0]).to.equal('socket.auth.rejected')
      expect(warn.firstCall.args[1]).to.include({ outcome: 'failure', error_class: 'auth_expired', error: expired })
    })

    it('logs a wrong signature apart from an expired token, and answers both the same', async () => {
      const warn = sinon.stub(Logger.prototype, 'warn')
      const gateway = new DesktopProxySocketGateway(
        new AuthTokenService('the-session-secret', 'the-scoped-secret') as never,
        { findSessionRefusal: sinon.stub().resolves(null) } as never,
      ) as any
      const refuse = (token: string) =>
        gateway.authenticateHandshake({ handshake: { auth: { token: `Bearer ${token}` } }, data: {} })

      const claims = { userId: USER, orgId: ORG }
      const forged = await refuse(jwt.sign(claims, 'another-secret'))
      const expired = await refuse(jwt.sign(claims, 'the-session-secret', { expiresIn: -10 }))

      expect(warn.getCalls().map((call) => (call.args[1] as { error_class: string }).error_class)).to.deep.equal([
        'bad_request',
        'auth_expired',
      ])
      expect(forged.message).to.equal(expired.message)
      expect(forged.data).to.deep.equal(expired.data)
    })

    // A user revoked before a database outage must not get in during it.
    it('refuses with a retryable, non-auth message when the session check fails', async () => {
      const gateway = makeGateway({
        findSessionRefusal: sinon.stub().rejects(new Error('mongo down')),
      })
      const socket = makeSocket()

      const error = await gateway.authenticateHandshake(socket)

      expect(error).to.be.instanceOf(Error)
      // The desktop client stops retrying on messages matching this pattern.
      expect(error.message).not.to.match(/token|auth|unauthor|expired/i)
      expect(socket.data.userId).to.equal(undefined)
    })
  })

  describe('disconnectRevokedSessions', () => {
    const withSockets = (gateway: any, sockets: ReturnType<typeof makeSocket>[]) => {
      gateway.namespace = { sockets: new Map(sockets.map((s, i) => [String(i), s])) }
      return gateway
    }

    it('disconnects only the sockets whose session no longer holds', async () => {
      // The token's email, not the account's current one, is what gets re-checked.
      const revoked = makeSocket({ userId: USER, orgId: ORG, sessionStart: 1_000_250, email: 'old@x.com' })
      const live = makeSocket({ userId: OTHER, orgId: ORG, sessionStart: 1_000_300 })
      const findSessionRefusals = sinon.stub().resolves(['This account is disabled', null])
      const gateway = withSockets(makeGateway({ findSessionRefusals }), [revoked, live])

      await gateway.disconnectRevokedSessions()

      expect(findSessionRefusals.firstCall.args[0]).to.deep.equal([
        { userId: USER, orgId: ORG, sst: 1_000_250, email: 'old@x.com' },
        { userId: OTHER, orgId: ORG, sst: 1_000_300, email: undefined },
      ])
      expect(revoked.disconnect.calledOnceWith(true)).to.equal(true)
      expect(live.disconnect.called).to.equal(false)
    })

    it('leaves every socket up when the re-check fails', async () => {
      const socket = makeSocket({ userId: USER, orgId: ORG, sessionStart: 1_000_250 })
      const gateway = withSockets(
        makeGateway({ findSessionRefusals: sinon.stub().rejects(new Error('mongo down')) }),
        [socket],
      )

      await gateway.disconnectRevokedSessions()

      expect(socket.disconnect.called).to.equal(false)
      expect(gateway.sessionRecheckRunning).to.equal(false)
    })
  })
})
