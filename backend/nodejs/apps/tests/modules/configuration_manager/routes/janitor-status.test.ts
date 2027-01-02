import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import express from 'express'
import type { AddressInfo } from 'net'
import { Container } from 'inversify'
import { createConfigurationManagerRouter } from '../../../../src/modules/configuration_manager/routes/cm_routes'
import * as userAdminService from '../../../../src/modules/user_management/services/user-admin.service'

// Two orgs, each with its own admin. The janitor's saved task states hold org B's position (cursor) and install-wide
// counts. Org A's admin reads GET /platform/janitor through the real router.

const ORG_A = 'aaaaaaaaaaaaaaaaaaaaaaaa'
const ORG_B = 'bbbbbbbbbbbbbbbbbbbbbbbb'
const ADMIN_A = 'a00000000000000000000001'
const ADMIN_B = 'b00000000000000000000001'
const MEMBER_A = 'a00000000000000000000002'

const states: Record<string, unknown> = {
  '/services/janitor/orphanCodeBlocks/state': JSON.stringify({
    service: 'python', cursor: { org: ORG_B, after: ['rec-of-org-b', 'pkg.secret_module.fn'] },
    lastCounts: { processed: 1000, deleted: 37 }, dryRun: true, enabled: true,
  }),
  '/services/janitor/danglingGraphEdges/state': JSON.stringify({
    service: 'python', cursor: { orgId: ORG_B, after: 'records/edge-key-of-org-b' },
    lastCounts: { processed: 5000, deleted: 12 }, dryRun: false, enabled: true, backlog: 42,
  }),
  // A finished pass keeps a watermark cursor: point ids it suspects, carried to the next pass.
  '/services/janitor/orphanVectorPoints/state': JSON.stringify({
    service: 'python', lastOutcome: 'finished', cursor: { suspects: { 'point-of-org-b': 1 } },
    lastCounts: { processed: 9 }, dryRun: false, enabled: true,
  }),
  '/services/janitor/groupPurge/state': JSON.stringify({
    service: 'node', cursor: { org: ORG_B, after: 'group-of-org-b' },
    lastCounts: { processed: 3 }, dryRun: false, enabled: true,
  }),
}

describe('GET /platform/janitor, two orgs', function () {
  this.timeout(20000)
  let server: ReturnType<express.Express['listen']>
  let origin: string

  beforeEach(async () => {
    const container = new Container()
    const kv = {
      get: sinon.stub().callsFake(async (k: string) => states[k] ?? null),
      listKeysInDirectory: sinon.stub().resolves(Object.keys(states)),
      set: sinon.stub().resolves(), delete: sinon.stub().resolves(), compareAndSet: sinon.stub().resolves(true),
    }
    // The real authenticate is replaced by one that reads the caller from a header; everything after it is real.
    const auth = {
      authenticate: (req: any, _res: any, next: any) => {
        const [userId, orgId] = String(req.headers['x-as']).split(':')
        req.user = { userId, orgId }
        next()
      },
      scopedTokenValidator: sinon.stub().returns((_r: any, _s: any, n: any) => n()),
    }
    const producer = { start: sinon.stub().resolves(), publishEvent: sinon.stub().resolves(), stop: sinon.stub().resolves() }
    container.bind('AuthMiddleware').toConstantValue(auth as any)
    container.bind('KeyValueStoreService').toConstantValue(kv as any)
    container.bind('AppConfig').toConstantValue({ scopedJwtSecret: 's', storage: { type: 'local', config: {} } } as any)
    container.bind('EntitiesEventProducer').toConstantValue(producer as any)
    container.bind('AiConfigEventProducer').toConstantValue(producer as any)
    container.bind('SyncEventProducer').toConstantValue(producer as any)
    container.bind('ConfigService').toConstantValue({ updateConfig: sinon.stub().resolves(), getConfig: sinon.stub().resolves({}) } as any)
    // Each admin is admin of their own org only.
    sinon.stub(userAdminService, 'isUserOrgAdmin').callsFake(async (u: string, o: string) =>
      (u === ADMIN_A && o === ORG_A) || (u === ADMIN_B && o === ORG_B))

    const app = express()
    app.use('/api/v1/configurationManager', createConfigurationManagerRouter(container))
    // Four parameters make it Express's error handler.
    // eslint-disable-next-line @typescript-eslint/no-unused-vars
    app.use((err: any, _req: any, res: any, _next: any) => res.status(err.statusCode ?? 500).json({ error: err.message }))
    server = app.listen(0)
    origin = `http://127.0.0.1:${(server.address() as AddressInfo).port}`
  })
  afterEach(async () => {
    sinon.restore()
    await new Promise((r) => server.close(r))
  })

  const get = async (as: string) => {
    const res = await fetch(`${origin}/api/v1/configurationManager/platform/janitor`, { headers: { 'x-as': as } })
    return { status: res.status, body: (await res.json()) as any }
  }

  it("org A's admin gets no org B id, item key or symbol, and keeps the counts", async () => {
    const { status, body } = await get(`${ADMIN_A}:${ORG_A}`)
    expect(status).to.equal(200)
    const text = JSON.stringify(body)
    for (const leak of [ORG_B, 'rec-of-org-b', 'pkg.secret_module.fn', 'edge-key-of-org-b', 'group-of-org-b', 'point-of-org-b'])
      expect(text).to.not.include(leak)
    for (const t of body.tasks) expect(t).to.not.have.any.keys('cursor', 'attempts')
    const byName = Object.fromEntries(body.tasks.map((t: any) => [t.name, t]))
    expect(byName.danglingGraphEdges.backlog).to.equal(42)
    expect(byName.orphanCodeBlocks.lastCounts).to.deep.include({ processed: 1000, deleted: 37 })
  })

  it("a member of org A is refused (403)", async () => {
    const { status } = await get(`${MEMBER_A}:${ORG_A}`)
    expect(status).to.equal(403)
  })
})
