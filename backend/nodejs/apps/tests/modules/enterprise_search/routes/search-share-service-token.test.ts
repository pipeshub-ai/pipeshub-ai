/** Service tokens are read-only, yet hold `semantic:write` to run searches: changing a saved search asks for more than the scope. */
import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import type { Handler, Router } from 'express'
import { createSemanticSearchRouter } from '../../../../src/modules/enterprise_search/routes/es.routes'
import { routeChains } from '../../../helpers/session-only-routes'
import { asksAsSaid, standInContainer } from '../../../helpers/token-access'

describe('sharing or archiving a search with a service token', () => {
  let router: Router
  before(function () {
    this.timeout(60000)
    router = createSemanticSearchRouter(standInContainer())
  })

  const refusal = (action: string, user: object) => {
    const chain = routeChains(router).find((r) => r.id === `PATCH /:searchId/${action}`)!.handlers as Handler[]
    const guard = chain.find((h) => h.name === 'refuseServiceTokens')
    const next = sinon.spy()
    void guard?.({ user } as never, {} as never, next)
    return next.firstCall?.args[0] as { statusCode: number } | undefined
  }

  for (const action of ['share', 'unshare', 'archive', 'unarchive']) {
    it(`${action}: refused, itself or exchanged for a person's`, () => {
      const service = { isOAuth: true, oauthClientId: 'svc-system:org', oauthScopes: ['semantic:write'] }
      expect(refusal(action, { ...service, principalKind: 'service_account' })?.statusCode).to.equal(403)
      expect(refusal(action, { ...service, principalKind: 'human', delegatedBy: 'svc' })?.statusCode).to.equal(403)
    })

    it(`${action}: the app's session, a personal token and an OAuth app's still pass, on the one scope`, () => {
      expect(refusal(action, {})).to.equal(undefined)
      expect(refusal(action, { isOAuth: true, oauthClientId: 'pat-system:org' })).to.equal(undefined)
      expect(refusal(action, { isOAuth: true, oauthClientId: 'client-1' })).to.equal(undefined)
      asksAsSaid(router, 'PATCH', `/:searchId/${action}`, ['semantic:write'])
    })
  }
})
