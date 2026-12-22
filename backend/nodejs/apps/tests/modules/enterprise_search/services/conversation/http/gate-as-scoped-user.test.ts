import 'reflect-metadata'
import { expect } from 'chai'
import { gateAsScopedUser } from '../../../../../../src/modules/enterprise_search/services/conversation/http/hydrate-scoped-user.middleware'

describe('gateAsScopedUser', () => {
  // The stand-in token lives a minute: an upload that takes longer must not forward the one minted before it.
  it('puts the request back once the gate has answered', async () => {
    const refusal = new Error('refused')
    const caller = { userId: 'u', orgId: 'o' }
    const req = { headers: { authorization: 'Bearer scoped' }, user: caller as unknown }
    const answered = new Promise<unknown>((resolve) => {
      void gateAsScopedUser(
        // Stands in for the hydration, which has nothing to add here.
        (_req, _res, done) => done(),
        (inner, _res, done) => {
          inner.headers.authorization = 'Bearer stand-in'
          ;(inner as { user?: unknown }).user = { userId: 'other', orgId: 'o' }
          done(refusal)
        },
      )(req as never, {} as never, resolve)
    })
    expect(await answered).to.equal(refusal)
    expect(req.headers.authorization).to.equal('Bearer scoped')
    expect(req.user).to.equal(caller)
  })
})
