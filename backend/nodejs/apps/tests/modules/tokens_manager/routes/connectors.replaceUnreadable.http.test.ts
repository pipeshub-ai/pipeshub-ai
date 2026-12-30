import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import {
  ADMIN,
  Harness,
  call,
  oauthToken,
  sessionToken,
  single,
  startHarness,
} from './connectors-http-harness'
import { answerScheduleRepairs, scheduleRepairsRead } from '../../../helpers/schedule-repairs'

const CONNECTOR_ID = '3f2c9e7a-1b4d-4c8e-9a6f-2d5e8b7c1a90'

/**
 * Explicit replacement of stored connector settings that cannot be read: the Node routes only carry the request's
 * `replaceUnreadable: true` to the connector service, with the caller's own token. The service decides (admin session
 * only, all required secrets fresh, one compare-and-set); a PAT/OAuth/service token is refused there because the token it
 * sees is the caller's own.
 */
describe('Connector config routes: replaceUnreadable', () => {
  let h: Harness

  beforeEach(async () => {
    h = await startHarness()
    answerScheduleRepairs(ADMIN.orgId)
  })

  afterEach(async () => {
    await scheduleRepairsRead()
    sinon.restore()
    await h.close()
  })

  for (const [route, extra] of [
    ['config/auth', {}],
    ['config', { sync: { x: 1 } }],
  ] as const) {
    describe(`PUT /:id/${route}`, () => {
      const path = `/${CONNECTOR_ID}/${route}`
      const upstream = `/api/v1/connectors/${CONNECTOR_ID}/${route}`

      it('passes the flag through validation and forwards it with the caller token', async () => {
        h.backend.on('PUT', upstream, { status: 200, body: { success: true } })
        const token = sessionToken(h, ADMIN)

        const r = await call(h, 'PUT', path, token, { auth: { apiToken: 'fresh' }, replaceUnreadable: true, ...extra })

        expect(r.status).to.equal(200)
        const forwarded = single(h.backend.callsTo('PUT', upstream))
        expect(forwarded.body).to.deep.include({ replaceUnreadable: true })
        expect(forwarded.headers.authorization).to.equal(`Bearer ${token}`)
      })

      it('forwards no flag when the request had none', async () => {
        h.backend.on('PUT', upstream, { status: 200, body: { success: true } })

        await call(h, 'PUT', path, sessionToken(h, ADMIN), { auth: { apiToken: 'fresh' }, ...extra })

        expect(single(h.backend.callsTo('PUT', upstream)).body).to.not.have.property('replaceUnreadable')
      })

      it('refuses a flag that is not the boolean true and sends nothing upstream', async () => {
        const r = await call(h, 'PUT', path, sessionToken(h, ADMIN), {
          auth: { apiToken: 'fresh' },
          replaceUnreadable: 'true',
          ...extra,
        })

        expect(r.status).to.equal(400)
        expect(h.backend.calls).to.have.length(0)
      })

      it('refuses an OAuth app token: this save takes a signed-in session, so nothing reaches the service', async () => {
        h.backend.on('PUT', upstream, { status: 503, body: { detail: { code: 'CONFIG_UNREADABLE' } } })
        const token = oauthToken(h, ADMIN, 'connector:write')

        const r = await call(h, 'PUT', path, token, { auth: { apiToken: 'fresh' }, replaceUnreadable: true, ...extra })

        expect(r.status).to.equal(403)
        expect(h.backend.calls).to.have.length(0)
      })
    })
  }
})
