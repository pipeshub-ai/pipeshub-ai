import 'reflect-metadata'
import http from 'http'
import { expect } from 'chai'
import sinon from 'sinon'
import {
  MEMBER,
  ADMIN,
  MEMBER_ID,
  ORG_A,
  ORG_B,
  Harness,
  call,
  errorMessage,
  oauthToken,
  sessionToken,
  single,
  startHarness,
} from './connectors-http-harness'
import { VECTOR_STORE_REBUILD_AVAILABLE } from '../../../../src/edition'
import { SERVICE_UNAVAILABLE_MESSAGE } from '../../../../src/libs/errors/backend-error'
import { RESYNC_NOT_QUEUED_MESSAGE } from '../../../../src/modules/knowledge_base/services/kb.relation.service'

const admin = ADMIN
const member = MEMBER

const CONNECTOR_ID = '3f2c9e7a-1b4d-4c8e-9a6f-2d5e8b7c1a90'

describe('Connector routes over HTTP', () => {
  let h: Harness

  beforeEach(async () => {
    h = await startHarness()
  })

  afterEach(async () => {
    sinon.restore()
    await h.close()
  })

  describe('what an off connector\'s records do: the toggle\'s scope', () => {
    for (const path of [`/${CONNECTOR_ID}/records-when-off`, `/${CONNECTOR_ID}/toggle`] as const) {
      it(`refuses a write-only token on ${path} before it reaches the connector service`, async () => {
        const method = path.endsWith('toggle') ? 'POST' : 'PUT'
        const body = path.endsWith('toggle') ? { type: 'sync', enabled: false } : { recordsWhenOff: 'keep' }

        const r = await call(h, method, path, oauthToken(h, admin, 'connector:write'), body)

        expect(r.status).to.equal(403)
        expect(h.backend.calls).to.have.length(0)
      })
    }

    it('lets a connector:sync token set it, and sends it on', async () => {
      h.backend.on('PUT', `/api/v1/connectors/${CONNECTOR_ID}/records-when-off`, {
        status: 200,
        body: { success: true, connector: { _key: CONNECTOR_ID, recordsWhenOff: 'keep' } },
      })

      const r = await call(h, 'PUT', `/${CONNECTOR_ID}/records-when-off`, oauthToken(h, admin, 'connector:sync'), { recordsWhenOff: 'keep' })

      expect(r.status).to.equal(200)
      expect(single(h.backend.callsTo('PUT', `/api/v1/connectors/${CONNECTOR_ID}/records-when-off`)).body).to.deep.equal({ recordsWhenOff: 'keep' })
    })
  })

  describe('admin-only vector store jobs', () => {
    for (const operation of ['cleanup', 'reindex'] as const) {
      it(`refuses a member's ${operation} before it reaches the connector service`, async () => {
        const r = await call(h, 'POST', `/vector-store/${operation}`, sessionToken(h, member))

        expect(r.status).to.equal(403)
        expect(errorMessage(r)).to.equal(
          VECTOR_STORE_REBUILD_AVAILABLE
            ? 'You need admin access to do this. Ask an admin in your organisation.'
            : 'Rebuilding the vector store is not available on this deployment.',
        )
        expect(h.backend.calls).to.have.length(0)
      })

      it(`forwards an admin's ${operation} with the admin's own credentials`, async () => {
        h.backend.on('POST', `/api/v1/connectors/vector-store/${operation}`, {
          status: 202,
          body: { success: true, jobId: 'job-1' },
        })
        const token = sessionToken(h, admin)

        const r = await call(h, 'POST', `/vector-store/${operation}`, token)

        // A deployment that does not offer the rebuild refuses it before the connector service.
        if (!VECTOR_STORE_REBUILD_AVAILABLE) {
          expect(r.status).to.equal(403)
          expect(h.backend.calls).to.have.length(0)
          return
        }
        expect(r.status).to.equal(202)
        expect(r.body).to.deep.equal({ success: true, jobId: 'job-1' })
        const forwarded = single(h.backend.callsTo('POST', `/api/v1/connectors/vector-store/${operation}`))
        expect(forwarded.headers.authorization).to.equal(`Bearer ${token}`)
      })
    }

    // A-11: a 2xx without a usable body is relayed, not turned into "not found".
    it('relays an empty 204 from the connector service as 204', async () => {
      h.backend.on('POST', '/api/v1/connectors/vector-store/cleanup', { status: 204, raw: '' })

      const r = await call(h, 'POST', '/vector-store/cleanup', sessionToken(h, admin))

      expect(r.status).to.equal(204)
      expect(r.body).to.deep.equal({})
    })

    it('relays a JSON `false` from the connector service as 200 false', async () => {
      h.backend.on('POST', '/api/v1/connectors/vector-store/cleanup', { status: 200, body: false })

      const r = await call(h, 'POST', '/vector-store/cleanup', sessionToken(h, admin))

      expect(r.status).to.equal(200)
      expect(r.body).to.equal(false)
    })

    it('still answers 404 for a 200 whose JSON is null', async () => {
      h.backend.on('POST', '/api/v1/connectors/vector-store/cleanup', { status: 200, body: null })

      const r = await call(h, 'POST', '/vector-store/cleanup', sessionToken(h, admin))

      expect(r.status).to.equal(404)
    })

    it('refuses an admin OAuth app token that lacks the connector:sync scope', async () => {
      const r = await call(h, 'POST', '/vector-store/cleanup', oauthToken(h, admin, 'connector:read'))

      expect(r.status).to.equal(403)
      expect(h.backend.calls).to.have.length(0)
    })

    it('lets an admin OAuth app token with connector:sync through', async () => {
      h.backend.on('POST', '/api/v1/connectors/vector-store/cleanup', { status: 202, body: { success: true } })

      const r = await call(h, 'POST', '/vector-store/cleanup', oauthToken(h, admin, 'connector:sync'))

      expect(r.status).to.equal(VECTOR_STORE_REBUILD_AVAILABLE ? 202 : 403)
    })

    it('treats a token for a user in another org as unknown', async () => {
      const stranger = { ...admin, orgId: ORG_B }

      const r = await call(h, 'POST', '/vector-store/cleanup', oauthToken(h, stranger, 'connector:sync'))

      expect(r.status).to.equal(401)
      expect(h.backend.calls).to.have.length(0)
    })

    it('rejects a request with no token', async () => {
      const r = await call(h, 'POST', '/vector-store/cleanup')

      expect(r.status).to.equal(401)
      expect(h.backend.calls).to.have.length(0)
    })
  })

  describe('GET /:connectorId/stats', () => {
    it('asks the connector service for that connector only', async () => {
      h.backend.on('GET', '/api/v1/stats', { status: 200, body: { indexed: 12, failed: 1 } })

      const r = await call(h, 'GET', `/${CONNECTOR_ID}/stats`, sessionToken(h, member))

      expect(r.status).to.equal(200)
      expect(r.body).to.deep.equal({ indexed: 12, failed: 1 })
      const forwarded = single(h.backend.callsTo('GET', '/api/v1/stats'))
      expect(forwarded.query.getAll('connector_id')).to.deep.equal([CONNECTOR_ID])
    })

    it("passes on the connector service's own 404 wording", async () => {
      h.backend.on('GET', '/api/v1/stats', { status: 404, body: { detail: 'Connector not found' } })

      const r = await call(h, 'GET', `/${CONNECTOR_ID}/stats`, sessionToken(h, member))

      expect(r.status).to.equal(404)
      expect(errorMessage(r)).to.equal('Connector not found')
    })

    it('tells the user to try again later when the connector service is down', async () => {
      h.backend.on('GET', '/api/v1/stats', 'drop')

      const r = await call(h, 'GET', `/${CONNECTOR_ID}/stats`, sessionToken(h, member))

      expect(r.status).to.equal(503)
      expect(errorMessage(r)).to.equal(SERVICE_UNAVAILABLE_MESSAGE)
    })
  })

  describe('GET /:connectorId/permissions/status', () => {
    const PATH = `/api/v1/connectors/${CONNECTOR_ID}/permissions/status`

    it('forwards the call with the caller\'s own token and returns the status as it comes', async () => {
      h.backend.on('GET', PATH, { status: 200, body: { state: 'healthy' } })

      const r = await call(h, 'GET', `/${CONNECTOR_ID}/permissions/status`, sessionToken(h, admin))

      expect(r.status).to.equal(200)
      expect(r.body).to.deep.equal({ state: 'healthy' })
      expect(single(h.backend.callsTo('GET', PATH)).headers.authorization).to.match(/^Bearer /)
    })

    it('passes on the 404 the connector service gives a non-admin', async () => {
      h.backend.on('GET', PATH, { status: 404, body: { detail: 'This connector was removed, or you no longer have access.' } })

      const r = await call(h, 'GET', `/${CONNECTOR_ID}/permissions/status`, sessionToken(h, member))

      expect(r.status).to.equal(404)
    })

    it('rejects a request with no token without asking the connector service', async () => {
      const r = await call(h, 'GET', `/${CONNECTOR_ID}/permissions/status`)

      expect(r.status).to.equal(401)
      expect(h.backend.calls).to.have.length(0)
    })

    it('tells the user to try again later when the connector service is down', async () => {
      h.backend.on('GET', PATH, 'drop')

      const r = await call(h, 'GET', `/${CONNECTOR_ID}/permissions/status`, sessionToken(h, admin))

      expect(r.status).to.equal(503)
      expect(errorMessage(r)).to.equal(SERVICE_UNAVAILABLE_MESSAGE)
    })
  })

  describe('GET /:connectorId/deletion', () => {
    const PATH = `/api/v1/connectors/${CONNECTOR_ID}/deletion`

    it('forwards the call with the caller\'s own token and returns the progress as it comes', async () => {
      const progress = { connectorId: CONNECTOR_ID, status: 'DELETING', startedAt: 1, recordsLeft: 40, retry: null }
      h.backend.on('GET', PATH, { status: 200, body: progress })

      const r = await call(h, 'GET', `/${CONNECTOR_ID}/deletion`, sessionToken(h, admin))

      expect(r.status).to.equal(200)
      expect(r.body).to.deep.equal(progress)
      expect(single(h.backend.callsTo('GET', PATH)).headers.authorization).to.match(/^Bearer /)
    })

    it('passes on the 404 of a connector that is gone', async () => {
      h.backend.on('GET', PATH, { status: 404, body: { detail: 'This connector was removed, or you no longer have access.' } })

      const r = await call(h, 'GET', `/${CONNECTOR_ID}/deletion`, sessionToken(h, member))

      expect(r.status).to.equal(404)
    })

    it('rejects a request with no token without asking the connector service', async () => {
      const r = await call(h, 'GET', `/${CONNECTOR_ID}/deletion`)

      expect(r.status).to.equal(401)
      expect(h.backend.calls).to.have.length(0)
    })
  })

  describe('PATCH /:connectorId/permissions/filter', () => {
    const PATH = `/api/v1/connectors/${CONNECTOR_ID}/permissions/filter`

    it('forwards only the mode with the caller\'s own token and returns the status as it comes', async () => {
      h.backend.on('PATCH', PATH, { status: 200, body: { filter: { mode: 'legacy' } } })

      const r = await call(h, 'PATCH', `/${CONNECTOR_ID}/permissions/filter`, sessionToken(h, admin), { mode: 'legacy' })

      expect(r.status).to.equal(200)
      expect(r.body).to.deep.equal({ filter: { mode: 'legacy' } })
      const sent = single(h.backend.callsTo('PATCH', PATH))
      expect(sent.headers.authorization).to.match(/^Bearer /)
      expect(sent.body).to.deep.equal({ mode: 'legacy' })
    })

    it('passes on the refusal of scopes with its blockers', async () => {
      h.backend.on('PATCH', PATH, { status: 409, body: { detail: { error: 'not_switchable', blockers: ['serving_off'] } } })

      const r = await call(h, 'PATCH', `/${CONNECTOR_ID}/permissions/filter`, sessionToken(h, admin), { mode: 'scopes' })

      expect(r.status).to.equal(409)
      expect(r.body).to.deep.equal({ error: 'not_switchable', blockers: ['serving_off'] })
    })

    it('passes on the 404 the connector service gives a non-admin', async () => {
      h.backend.on('PATCH', PATH, { status: 404, body: { detail: 'This connector was removed, or you no longer have access.' } })

      const r = await call(h, 'PATCH', `/${CONNECTOR_ID}/permissions/filter`, sessionToken(h, member), { mode: 'legacy' })

      expect(r.status).to.equal(404)
    })

    for (const body of [{ mode: 'shadow' }, {}, { mode: 'legacy', extra: 1 }]) {
      it(`refuses ${JSON.stringify(body)} without asking the connector service`, async () => {
        const r = await call(h, 'PATCH', `/${CONNECTOR_ID}/permissions/filter`, sessionToken(h, admin), body)

        expect(r.status).to.equal(400)
        expect(h.backend.calls).to.have.length(0)
      })
    }

    it('rejects a request with no token without asking the connector service', async () => {
      const r = await call(h, 'PATCH', `/${CONNECTOR_ID}/permissions/filter`, undefined, { mode: 'legacy' })

      expect(r.status).to.equal(401)
      expect(h.backend.calls).to.have.length(0)
    })
  })

  describe('GET /record/:recordId/content', () => {
    it('returns the parsed content for a record', async () => {
      h.backend.on('GET', `/api/v1/records/${CONNECTOR_ID}/content`, { status: 200, body: { content: 'hello' } })

      const r = await call(h, 'GET', `/record/${CONNECTOR_ID}/content`, sessionToken(h, member))

      expect(r.status).to.equal(200)
      expect(r.body).to.deep.equal({ content: 'hello' })
    })

    it('refuses a token with only kb:read before it reaches the connector service', async () => {
      const r = await call(h, 'GET', `/record/${CONNECTOR_ID}/content`, oauthToken(h, member, 'kb:read'))

      expect(r.status).to.equal(403)
      expect(errorMessage(r)).to.equal('Insufficient scope. Required: connector:read')
      expect(h.backend.calls).to.have.length(0)
    })

    it('lets a token with both scopes through', async () => {
      h.backend.on('GET', `/api/v1/records/${CONNECTOR_ID}/content`, { status: 200, body: { content: 'hello' } })

      const r = await call(h, 'GET', `/record/${CONNECTOR_ID}/content`, oauthToken(h, member, 'kb:read connector:read'))

      expect(r.status).to.equal(200)
    })

    it('refuses a record id containing a slash, which no record key can hold', async () => {
      const r = await call(h, 'GET', '/record/a%2Fb/content', sessionToken(h, member))

      expect(r.status).to.equal(400)
      expect(h.backend.calls).to.have.length(0)
    })

    it('answers 404 when the connector service returns no body', async () => {
      h.backend.on('GET', `/api/v1/records/${CONNECTOR_ID}/content`, { status: 200, body: null })

      const r = await call(h, 'GET', `/record/${CONNECTOR_ID}/content`, sessionToken(h, member))

      expect(r.status).to.equal(404)
    })
  })

  describe('POST /:connectorId/reindex', () => {
    it('forwards status filters when the user picked some', async () => {
      h.backend.on('POST', `/api/v1/connectors/${CONNECTOR_ID}/reindex`, { status: 200, body: { success: true } })

      const r = await call(h, 'POST', `/${CONNECTOR_ID}/reindex`, sessionToken(h, member), {
        statusFilters: ['FAILED', 'NOT_STARTED'],
      })

      expect(r.status).to.equal(200)
      const forwarded = single(h.backend.callsTo('POST', `/api/v1/connectors/${CONNECTOR_ID}/reindex`))
      expect(forwarded.body).to.deep.equal({ statusFilters: ['FAILED', 'NOT_STARTED'] })
    })

    it('sends an empty body for "reindex everything"', async () => {
      h.backend.on('POST', `/api/v1/connectors/${CONNECTOR_ID}/reindex`, { status: 200, body: { success: true } })

      await call(h, 'POST', `/${CONNECTOR_ID}/reindex`, sessionToken(h, member), { statusFilters: [] })

      const forwarded = single(h.backend.callsTo('POST', `/api/v1/connectors/${CONNECTOR_ID}/reindex`))
      expect(forwarded.body).to.deep.equal({})
    })

    it('rejects status filters that are not a list of strings', async () => {
      const r = await call(h, 'POST', `/${CONNECTOR_ID}/reindex`, sessionToken(h, member), {
        statusFilters: 'FAILED',
      })

      expect(r.status).to.equal(400)
      expect(h.backend.calls).to.have.length(0)
    })
  })

  describe('POST /:connectorId/resync', () => {
    const activeWith = (...keys: string[]) => ({ status: 200, body: { success: true, connectors: keys.map((k) => ({ _key: k })) } })
    const instance = (fields: Record<string, unknown>) => ({
      status: 200,
      body: { connector: { _key: CONNECTOR_ID, type: 'Google Drive', ...fields } },
    })

    it('publishes a resync event for the caller, ignoring any org or user named in the body', async () => {
      h.backend.on('GET', '/api/v1/connectors/active', activeWith('other', CONNECTOR_ID))
      h.backend.on('GET', `/api/v1/connectors/${CONNECTOR_ID}`, instance({ isLocked: false }))

      const r = await call(h, 'POST', `/${CONNECTOR_ID}/resync`, sessionToken(h, member), {
        connectorName: 'Google Drive',
        fullSync: true,
        orgId: ORG_B,
        userId: 'someone-else',
      })

      expect(r.status).to.equal(200)
      expect(h.syncEvents.published).to.have.length(1)
      const event = single(h.syncEvents.published)
      expect(event.eventType).to.equal('googledrive.resync')
      expect(event.payload).to.include({
        orgId: ORG_A,
        syncedBy: MEMBER_ID,
        connectorId: CONNECTOR_ID,
        connector: 'googledrive',
        fullSync: true,
      })
    })

    it('refuses a connector the caller has no active instance of', async () => {
      h.backend.on('GET', '/api/v1/connectors/active', activeWith('something-else'))

      const r = await call(h, 'POST', `/${CONNECTOR_ID}/resync`, sessionToken(h, member), {
        connectorName: 'Google Drive',
      })

      expect(r.status).to.equal(400)
      expect(h.syncEvents.published).to.have.length(0)
      expect(h.backend.callsTo('GET', `/api/v1/connectors/${CONNECTOR_ID}`)).to.have.length(0)
    })

    it('says a full sync is already running instead of queueing another', async () => {
      h.backend.on('GET', '/api/v1/connectors/active', activeWith(CONNECTOR_ID))
      h.backend.on('GET', `/api/v1/connectors/${CONNECTOR_ID}`, instance({ isLocked: true, status: 'FULL_SYNCING' }))

      const r = await call(h, 'POST', `/${CONNECTOR_ID}/resync`, sessionToken(h, member), {
        connectorName: 'Google Drive',
      })

      expect(r.status).to.equal(409)
      expect(errorMessage(r)).to.equal('A full sync is in progress. Please wait and try again.')
      expect(h.syncEvents.published).to.have.length(0)
    })

    it('uses a generic "in progress" message for any other lock', async () => {
      h.backend.on('GET', '/api/v1/connectors/active', activeWith(CONNECTOR_ID))
      h.backend.on('GET', `/api/v1/connectors/${CONNECTOR_ID}`, instance({ isLocked: true, status: 'IDLE' }))

      const r = await call(h, 'POST', `/${CONNECTOR_ID}/resync`, sessionToken(h, member), {
        connectorName: 'Google Drive',
      })

      expect(r.status).to.equal(409)
      expect(errorMessage(r)).to.equal('Another operation is in progress. Please wait and try again.')
    })

    it('says the connector is being deleted, locked or not', async () => {
      h.backend.on('GET', '/api/v1/connectors/active', activeWith(CONNECTOR_ID))
      h.backend.on('GET', `/api/v1/connectors/${CONNECTOR_ID}`, instance({ isLocked: false, status: 'DELETING' }))

      const r = await call(h, 'POST', `/${CONNECTOR_ID}/resync`, sessionToken(h, member), {
        connectorName: 'Google Drive',
      })

      expect(r.status).to.equal(409)
      expect(errorMessage(r)).to.equal('This connector is being deleted.')
      expect(h.syncEvents.published).to.have.length(0)
    })

    it('does not publish when the connector state cannot be read', async () => {
      h.backend.on('GET', '/api/v1/connectors/active', activeWith(CONNECTOR_ID))
      h.backend.on('GET', `/api/v1/connectors/${CONNECTOR_ID}`, { status: 500, body: { detail: 'boom' } })

      const r = await call(h, 'POST', `/${CONNECTOR_ID}/resync`, sessionToken(h, member), {
        connectorName: 'Google Drive',
      })

      expect(r.status).to.equal(502)
      expect(h.syncEvents.published).to.have.length(0)
    })

    it('tells the user to try again later when the connector service is down, like every other connector action', async () => {
      h.backend.on('GET', '/api/v1/connectors/active', 'drop')

      const r = await call(h, 'POST', `/${CONNECTOR_ID}/resync`, sessionToken(h, member), {
        connectorName: 'Google Drive',
      })

      expect(r.status).to.equal(503)
      expect(errorMessage(r)).to.equal(SERVICE_UNAVAILABLE_MESSAGE)
      expect(h.syncEvents.published).to.have.length(0)
    })

    it('answers 503, not a 200 with success false, when the sync cannot be queued', async () => {
      h.backend.on('GET', '/api/v1/connectors/active', activeWith(CONNECTOR_ID))
      h.backend.on('GET', `/api/v1/connectors/${CONNECTOR_ID}`, instance({ isLocked: false }))
      h.syncEvents.failWith = new Error('broker unreachable at kafka-0:9092')

      const r = await call(h, 'POST', `/${CONNECTOR_ID}/resync`, sessionToken(h, member), {
        connectorName: 'Google Drive',
      })

      expect(r.status).to.equal(503)
      expect(errorMessage(r)).to.equal(RESYNC_NOT_QUEUED_MESSAGE)
      expect(JSON.stringify(r.body)).not.to.contain('kafka-0')
    })

    it('requires the connector name', async () => {
      const r = await call(h, 'POST', `/${CONNECTOR_ID}/resync`, sessionToken(h, member), {})

      expect(r.status).to.equal(400)
      expect(h.backend.calls).to.have.length(0)
    })
  })

  describe('GET /active and GET /inactive', () => {
    const getWithHeaders = (path: string, headers: Record<string, string>): Promise<number> =>
      new Promise((resolve, reject) => {
        const req = http.request(
          { host: '127.0.0.1', port: Number(new URL(h.origin).port), path: `${new URL(h.baseUrl).pathname}${path}`, method: 'GET', headers },
          (res) => {
            res.resume()
            res.on('end', () => resolve(res.statusCode ?? 0))
          },
        )
        req.on('error', reject)
        req.end()
      })

    for (const path of ['/active', '/inactive']) {
      it(`${path} forwards only the allowlisted headers to the connector service`, async () => {
        h.backend.on('GET', `/api/v1/connectors${path}`, { status: 200, body: { success: true, connectors: [] } })
        const token = sessionToken(h, member)

        const status = await getWithHeaders(path, {
          authorization: `Bearer ${token}`,
          cookie: 'session=browser-cookie',
          host: 'attacker.example',
          'client-name': 'desktop',
          'x-request-id': 'req-123',
        })

        expect(status).to.equal(200)
        const forwarded = single(h.backend.callsTo('GET', `/api/v1/connectors${path}`))
        expect(forwarded.headers.authorization).to.equal(`Bearer ${token}`)
        expect(forwarded.headers.cookie).to.equal(undefined)
        expect(forwarded.headers.host).to.equal(new URL(h.backend.url).host)
        expect(forwarded.headers['client-name']).to.equal(undefined)
        expect(forwarded.headers['x-request-id']).to.equal('req-123')
      })
    }
  })

  describe('GET /:connectorId/filters/:filterKey/options', () => {
    it('forwards a single context group path as one repeated parameter', async () => {
      h.backend.on('GET', `/api/v1/connectors/${CONNECTOR_ID}/filters/folders/options`, {
        status: 200,
        body: { options: [] },
      })

      const r = await call(
        h,
        'GET',
        `/${CONNECTOR_ID}/filters/folders/options?contextGroupPath=Shared%2FTeam&excludeContextGroupPath=Archive&excludeContextGroupPath=Old&page=2&limit=50`,
        sessionToken(h, member),
      )

      expect(r.status).to.equal(200)
      const forwarded = single(h.backend.calls)
      expect(forwarded.query.getAll('contextGroupPath')).to.deep.equal(['Shared/Team'])
      expect(forwarded.query.getAll('excludeContextGroupPath')).to.deep.equal(['Archive', 'Old'])
      expect(forwarded.query.get('page')).to.equal('2')
      expect(forwarded.query.get('limit')).to.equal('50')
    })

    it('forwards saved values to look up as repeated ids, one or many', async () => {
      h.backend.on('GET', `/api/v1/connectors/${CONNECTOR_ID}/filters/folders/options`, {
        status: 200,
        body: { options: [], missing: ['9'] },
      })

      const one = await call(h, 'GET', `/${CONNECTOR_ID}/filters/folders/options?ids=101`, sessionToken(h, member))
      const many = await call(
        h,
        'GET',
        `/${CONNECTOR_ID}/filters/folders/options?ids=101&ids=a%40b.test&ids=`,
        sessionToken(h, member),
      )

      expect([one.status, many.status]).to.deep.equal([200, 200])
      const [first, second] = h.backend.calls
      expect(first.query.getAll('ids')).to.deep.equal(['101'])
      expect(second.query.getAll('ids')).to.deep.equal(['101', 'a@b.test'])
    })

    // Express's query parser gives an object keyed by index, not an array, for more than 20 values of one key.
    for (const form of ['repeated', 'bracketed']) {
      for (const n of [20, 21, 100]) {
        it(`forwards ${n} ${form} ids in order (the documented limit is 100)`, async () => {
          h.backend.on('GET', `/api/v1/connectors/${CONNECTOR_ID}/filters/folders/options`, {
            status: 200,
            body: { options: [], missing: [] },
          })
          const key = form === 'bracketed' ? 'ids%5B%5D' : 'ids'
          const sent = Array.from({ length: n }, (_, i) => String(1000 + i))
          const q = sent.map((id) => `${key}=${id}`).join('&')

          const r = await call(h, 'GET', `/${CONNECTOR_ID}/filters/folders/options?${q}`, sessionToken(h, member))

          expect(r.status, JSON.stringify(r.body)).to.equal(200)
          expect(single(h.backend.calls).query.getAll('ids')).to.deep.equal(sent)
        })
      }
    }

    it('refuses more than 100 ids, or ids keyed by anything but an index, and forwards nothing', async () => {
      const tooMany = Array.from({ length: 101 }, (_, i) => `ids=${i + 1}`).join('&')
      const over = await call(h, 'GET', `/${CONNECTOR_ID}/filters/folders/options?${tooMany}`, sessionToken(h, member))
      const named = await call(h, 'GET', `/${CONNECTOR_ID}/filters/folders/options?ids%5Ba%5D=1`, sessionToken(h, member))

      expect([over.status, named.status]).to.deep.equal([400, 400])
      expect(h.backend.calls).to.have.length(0)
    })

    it('refuses a page size above 100, which the connector service would not accept, with a clear message', async () => {
      const r = await call(h, 'GET', `/${CONNECTOR_ID}/filters/folders/options?limit=150`, sessionToken(h, member))

      expect(r.status).to.equal(400)
      expect(errorMessage(r)).to.equal('Limit must be between 1 and 100.')
      expect(h.backend.calls).to.have.length(0)
    })

    it('rejects a page size above 200', async () => {
      const r = await call(h, 'GET', `/${CONNECTOR_ID}/filters/folders/options?limit=500`, sessionToken(h, member))

      expect(r.status).to.equal(400)
      expect(h.backend.calls).to.have.length(0)
    })
  })

  describe('GET /oauth/callback', () => {
    it("passes the connector service's failed-sign-in details back for the page to show", async () => {
      h.backend.on('GET', '/api/v1/connectors/oauth/callback', {
        status: 200,
        body: {
          redirect_url: 'https://app.acme.test/connectors/done',
          success: false,
          error: 'invalid_state',
          error_message: 'The sign-in link expired. Start connecting again.',
        },
      })

      const r = await call(h, 'GET', '/oauth/callback?code=c1&state=s1&baseUrl=https%3A%2F%2Fapp.acme.test', sessionToken(h, member))

      expect(r.status).to.equal(400)
      expect(r.body).to.deep.equal({
        redirectUrl: 'https://app.acme.test/connectors/done',
        success: false,
        error: 'invalid_state',
        errorMessage: 'The sign-in link expired. Start connecting again.',
        message: 'The sign-in link expired. Start connecting again.',
      })
      const forwarded = single(h.backend.calls)
      expect(forwarded.query.get('code')).to.equal('c1')
      expect(forwarded.query.get('state')).to.equal('s1')
      expect(forwarded.query.get('base_url')).to.equal('https://app.acme.test')
    })

    for (const [error, status] of [['server_error', 400], ['temporarily_unavailable', 503]] as const) {
      it(`answers ${status}, not 200, when the connector service reports ${error}`, async () => {
        h.backend.on('GET', '/api/v1/connectors/oauth/callback', {
          status: 200,
          body: {
            redirect_url: 'https://app.acme.test/connectors/oauth/callback?oauth_error=' + error,
            success: false,
            error,
            error_message: 'The sign-in could not be completed.',
          },
        })

        const r = await call(h, 'GET', '/oauth/callback?code=c1&state=s1', sessionToken(h, member))

        expect(r.status).to.equal(status)
        expect(r.body).to.include({ success: false, error, message: 'The sign-in could not be completed.' })
      })
    }

    it('marks a successful sign-in', async () => {
      h.backend.on('GET', '/api/v1/connectors/oauth/callback', {
        status: 200,
        body: { redirect_url: 'https://app.acme.test/connectors/done', success: true },
      })

      const r = await call(h, 'GET', '/oauth/callback?code=c1&state=s1', sessionToken(h, member))

      expect(r.body).to.deep.equal({ redirectUrl: 'https://app.acme.test/connectors/done', success: true })
    })

    it('does not call the connector service without both code and state', async () => {
      const r = await call(h, 'GET', '/oauth/callback?code=c1', sessionToken(h, member))

      expect(r.status).to.equal(400)
      expect(h.backend.calls).to.have.length(0)
    })
  })

  describe('GET /navigate', () => {
    it('forwards one node type given as a plain string', async () => {
      h.backend.on('GET', '/api/v1/knowledge-graph/navigate', { status: 200, body: { rows: [] } })

      const r = await call(h, 'GET', '/navigate?nodeTypes=record&limit=50&depth=1', sessionToken(h, member))

      expect(r.status).to.equal(200)
      const forwarded = single(h.backend.calls)
      expect(forwarded.query.getAll('node_types')).to.deep.equal(['record'])
    })

    it('forwards the cursor of a previous page', async () => {
      h.backend.on('GET', '/api/v1/knowledge-graph/navigate', { status: 200, body: { rows: [] } })

      const r = await call(h, 'GET', '/navigate?nodeId=grp-1&cursor=eyJ2IjoyfQ.c2ln', sessionToken(h, member))

      expect(r.status).to.equal(200)
      expect(single(h.backend.calls).query.get('cursor')).to.equal('eyJ2IjoyfQ.c2ln')
    })

    it('rejects a cursor longer than any it hands out', async () => {
      const r = await call(h, 'GET', `/navigate?cursor=${'a'.repeat(4097)}`, sessionToken(h, member))

      expect(r.status).to.equal(400)
      expect(h.backend.calls).to.have.length(0)
    })
  })

  describe('GET / list filters', () => {
    it('rejects an isActive value that is not true or false', async () => {
      const r = await call(h, 'GET', '/?isActive=yes', sessionToken(h, member))

      expect(r.status).to.equal(400)
      expect(h.backend.calls).to.have.length(0)
    })
  })

  it('keeps the org of the token, not of the request, on every forwarded call', async () => {
    h.backend.on('GET', '/api/v1/stats', { status: 200, body: { indexed: 0 } })
    const token = sessionToken(h, member)

    await call(h, 'GET', `/${CONNECTOR_ID}/stats?orgId=${ORG_B}`, token)

    const forwarded = single(h.backend.calls)
    expect(forwarded.headers.authorization).to.equal(`Bearer ${token}`)
    expect(forwarded.query.has('orgId')).to.equal(false)
    expect(forwarded.headers).to.not.have.property('x-org-id')
  })
})
