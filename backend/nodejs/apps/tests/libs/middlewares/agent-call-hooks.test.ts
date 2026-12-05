import 'reflect-metadata'
import express from 'express'
import type { Server } from 'http'
import { expect } from 'chai'
import sinon from 'sinon'
import jwt from 'jsonwebtoken'
import rateLimit from 'express-rate-limit'
import { AuthMiddleware } from '../../../src/libs/middlewares/auth.middleware'
import { requireScopes } from '../../../src/libs/middlewares/require-scopes.middleware'
import {
  eraseAgentCallsForUser,
  markScopeDenied,
  recordAgentCall,
  setAgentCallEraser,
  setAgentCallRecorder,
  wasScopeDenied,
} from '../../../src/libs/middlewares/agent-call-hooks'
import { AuthTokenService } from '../../../src/libs/services/authtoken.service'
import { Logger } from '../../../src/libs/services/logger.service'
import { Users } from '../../../src/modules/user_management/schema/users.schema'
import { OAuthScopeNames } from '../../../src/libs/enums/oauth-scopes.enum'

const query = (value: unknown) => {
  const q: any = { select: sinon.stub(), lean: sinon.stub(), sort: sinon.stub(), exec: sinon.stub().resolves(value) }
  q.select.returns(q)
  q.lean.returns(q)
  q.sort.returns(q)
  return q
}

describe('Agent call hooks', () => {
  let server: Server | undefined

  afterEach(async () => {
    sinon.restore()
    setAgentCallRecorder()
    setAgentCallEraser()
    if (server) await new Promise<void>((r) => server!.close(() => r()))
    server = undefined
  })

  const fakeResponse = () => ({ on: sinon.spy(), once: sinon.spy() }) as any
  const bearerRequest = () => ({ user: { isOAuth: true, tokenId: 'tok-1', orgId: 'org1', userId: 'u1' } }) as any

  describe('with no recorder installed (the default)', () => {
    it('records nothing: no listener on the response and nothing thrown', () => {
      const res = fakeResponse()
      expect(() => recordAgentCall(bearerRequest(), res)).to.not.throw()
      expect(res.on.called).to.equal(false)
      expect(res.once.called).to.equal(false)
    })
  })

  describe('setAgentCallRecorder', () => {
    it('hands each call to the installed recorder, and uninstalling it goes back to recording nothing', () => {
      const recorder = sinon.spy()
      const req = bearerRequest()
      const res = fakeResponse()
      setAgentCallRecorder(recorder)
      recordAgentCall(req, res)
      expect(recorder.calledOnceWithExactly(req, res)).to.equal(true)

      setAgentCallRecorder()
      recordAgentCall(req, res)
      expect(recorder.callCount).to.equal(1)
    })

    it('a recorder that throws is logged, and the caller goes on', () => {
      const warn = sinon.stub(Logger.prototype, 'warn')
      setAgentCallRecorder(() => {
        throw new Error('store is down')
      })
      expect(() => recordAgentCall(bearerRequest(), fakeResponse())).to.not.throw()
      expect(warn.calledOnce).to.equal(true)
    })
  })

  describe('setAgentCallEraser', () => {
    it('erases nothing by default, and hands the org and person to an installed eraser', async () => {
      await eraseAgentCallsForUser('org1', 'u1')
      const erase = sinon.stub().resolves(2)
      setAgentCallEraser(erase)
      await eraseAgentCallsForUser('org1', 'u1')
      expect(erase.calledOnceWithExactly('org1', 'u1')).to.equal(true)
    })

    it('a failing eraser rejects, so the purge that called it retries', async () => {
      setAgentCallEraser(() => Promise.reject(new Error('store is down')))
      let failed = false
      try {
        await eraseAgentCallsForUser('org1', 'u1')
      } catch {
        failed = true
      }
      expect(failed).to.equal(true)
    })
  })

  describe('markScopeDenied', () => {
    it('flags only the request it was given', () => {
      const denied = {}
      const other = {}
      markScopeDenied(denied)
      expect(wasScopeDenied(denied)).to.equal(true)
      expect(wasScopeDenied(other)).to.equal(false)
    })
  })

  describe('through AuthMiddleware', () => {
    async function start(verifyAccessToken: sinon.SinonStub): Promise<string> {
      const auth = new AuthMiddleware(
        { debug() {}, info() {}, error() {}, warn() {} } as unknown as Logger,
        sinon.createStubInstance(AuthTokenService) as unknown as AuthTokenService,
        () => ({ verifyAccessToken }) as any,
      )
      const app = express()
      app.use(rateLimit({ windowMs: 60_000, limit: 10_000 })) // test server only; satisfies the missing-rate-limiting check
      const kb = express.Router()
      kb.use(auth.authenticate)
      kb.get('/:kbId/records', requireScopes(OAuthScopeNames.KB_READ), (_q, s) => s.json({ ok: true }))
      kb.post('/:kbId/records', requireScopes(OAuthScopeNames.KB_WRITE), (_q, s) => s.status(201).json({}))
      app.use('/api/v1/knowledgeBase', kb)
      app.use((err: any, _req: any, res: any, _next: any) => res.status(err?.statusCode ?? 500).json({})) // eslint-disable-line @typescript-eslint/no-unused-vars
      await new Promise<void>((r) => {
        server = app.listen(0, () => r())
      })
      return `http://127.0.0.1:${(server!.address() as { port: number }).port}`
    }

    function asBearer(): sinon.SinonStub {
      sinon.stub(Users, 'findOne').returns(query({ email: 'someone@example.com', fullName: 'A', role: 'member' }))
      sinon.stub(jwt, 'decode').returns({ tokenType: 'oauth', client_id: 'app-1', iss: 'x' })
      return sinon.stub().resolves({ userId: 'u1', orgId: 'org1', client_id: 'app-1', jti: 'jti-1', tokenRowId: 'tok-1', scope: 'kb:read' })
    }

    const call = (url: string, init: RequestInit = {}) =>
      fetch(url, { ...init, headers: { authorization: 'Bearer secret-token-value-123', 'content-type': 'application/json' } })

    it('a call made with a bearer token still succeeds with nothing installed', async () => {
      const base = await start(asBearer())
      expect((await call(`${base}/api/v1/knowledgeBase/kb1/records`)).status).to.equal(200)
    })

    it('hands an accepted bearer call to the recorder, with the stored token id on the user', async () => {
      const seen: { tokenId?: unknown; isOAuth?: unknown }[] = []
      setAgentCallRecorder((req) => seen.push({ tokenId: req.user?.tokenId, isOAuth: req.user?.isOAuth }))
      const base = await start(asBearer())
      await call(`${base}/api/v1/knowledgeBase/kb1/records`)
      expect(seen).to.deep.equal([{ tokenId: 'tok-1', isOAuth: true }])
    })

    it('a call refused for a missing scope is flagged on its request by the time the response ends', async () => {
      const flags: boolean[] = []
      setAgentCallRecorder((req, res) => res.on('finish', () => flags.push(wasScopeDenied(req))))
      const base = await start(asBearer())
      expect((await call(`${base}/api/v1/knowledgeBase/kb1/records`, { method: 'POST', body: '{}' })).status).to.equal(403)
      expect((await call(`${base}/api/v1/knowledgeBase/kb1/records`)).status).to.equal(200)
      await new Promise((r) => setTimeout(r, 20))
      expect(flags).to.deep.equal([true, false])
    })
  })
})
