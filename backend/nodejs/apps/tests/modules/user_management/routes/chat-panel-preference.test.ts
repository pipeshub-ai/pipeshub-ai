import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { Container } from 'inversify'
import { createUserRouter } from '../../../../src/modules/user_management/routes/users.routes'
import { makeOrgContext, runWithOrgContext } from '../../../../src/libs/context/orgContext'

/** A key-value store in a Map, with the KeyValueStoreService calls the preference makes; like it, strings only. */
function fakeKv() {
  const keys = new Map<string, unknown>()
  return {
    keys,
    get: async (key: string) => (keys.has(key) ? keys.get(key) : null),
    set: async (key: string, value: unknown) => {
      // KeyValueStoreService serializes with Buffer.from, which refuses an object.
      if (typeof value !== 'string') throw new TypeError('The store keeps strings only')
      // As a store does for a key it keeps encrypted: never a plain overwrite.
      if (keys.has(key)) throw new Error('PlainWriteRefused')
      keys.set(key, value)
    },
    compareAndSet: async (key: string, expected: unknown, value: unknown) => {
      if (typeof value !== 'string') throw new TypeError('The store keeps strings only')
      if ((keys.has(key) ? keys.get(key) : null) !== expected) return false
      keys.set(key, value)
      return true
    },
    delete: async (key: string) => {
      keys.delete(key)
    },
  }
}

describe('GET/PATCH /users/me/chat-panel', () => {
  const orgId = '507f1f77bcf86cd799439012'
  const alice = '507f1f77bcf86cd799439011'
  const bob = '507f1f77bcf86cd799439013'
  let kv: ReturnType<typeof fakeKv>
  let router: any

  beforeEach(() => {
    kv = fakeKv()
    const container = new Container()
    container.bind('AuthMiddleware').toConstantValue({
      authenticate: (_req: any, _res: any, next: any) => next(),
      scopedTokenValidator: () => (_req: any, _res: any, next: any) => next(),
    } as any)
    container.bind('Logger').toConstantValue({ debug() {}, info() {}, warn() {}, error() {} } as any)
    container.bind('AppConfig').toConstantValue({} as any)
    container.bind('KeyValueStoreService').toConstantValue(kv as any)
    router = createUserRouter(container)
  })

  afterEach(() => sinon.restore())

  const route = (method: string) =>
    router.stack.find((l: any) => l.route?.path === '/me/chat-panel' && l.route.methods[method]).route.stack
  const call = async (method: 'get' | 'patch', userId: string, body?: unknown) => {
    const stack = route(method)
    const res: any = { status: sinon.stub().returnsThis(), json: sinon.stub().returnsThis() }
    const next = sinon.stub()
    // authenticate binds the caller's org; the handler reads it from there.
    await runWithOrgContext(makeOrgContext({ orgId, userId, kind: 'user', source: 'test' }), () =>
      stack[stack.length - 1].handle({ user: { orgId, userId }, body }, res, next),
    )
    expect(next.called, String(next.firstCall?.args[0])).to.be.false
    return res.json.firstCall.args[0]
  }

  it('is off and unseen for someone who never chose', async () => {
    expect(await call('get', alice)).to.deep.equal({ openByDefault: false, introSeen: false })
  })

  it('turns the setting on and off again, for that person only', async () => {
    expect(await call('patch', alice, { openByDefault: true })).to.deep.equal({ openByDefault: true, introSeen: false })
    expect(await call('get', bob)).to.deep.equal({ openByDefault: false, introSeen: false })
    expect(await call('patch', alice, { openByDefault: false })).to.deep.equal({ openByDefault: false, introSeen: false })
    // Off is the default, so nothing is kept for it.
    expect([...kv.keys.keys()]).to.deep.equal([])
  })

  it('takes the same choice twice, as two tabs may send it', async () => {
    await call('patch', alice, { openByDefault: true, introSeen: true })
    expect(await call('patch', alice, { openByDefault: true, introSeen: true })).to.deep.equal({ openByDefault: true, introSeen: true })
    await call('patch', alice, { openByDefault: false })
    expect(await call('patch', alice, { openByDefault: false })).to.deep.equal({ openByDefault: false, introSeen: true })
  })

  it('records the intro once, and the setting leaves it seen', async () => {
    expect(await call('patch', alice, { introSeen: true })).to.deep.equal({ openByDefault: false, introSeen: true })
    expect(await call('patch', alice, { openByDefault: false })).to.deep.equal({ openByDefault: false, introSeen: true })
    expect([...kv.keys.keys()]).to.deep.equal([`/services/chatPanel/${orgId}/users/${alice}/introSeen`])
  })

  it('refuses an empty change, an unseen intro and unknown fields', async () => {
    // authenticate, scopes, then the body's validation.
    const validate = route('patch')[2].handle
    const run = async (body: unknown) => {
      const next = sinon.stub()
      await validate({ body, query: {}, params: {}, headers: {} }, {}, next)
      return next.firstCall.args[0]
    }
    for (const body of [{}, { introSeen: false }, { openByDefault: 'yes' }, { openByDefault: true, other: 1 }]) {
      expect(await run(body), JSON.stringify(body)).to.be.an('error')
    }
    expect(await run({ openByDefault: true, introSeen: true })).to.equal(undefined)
  })
})
