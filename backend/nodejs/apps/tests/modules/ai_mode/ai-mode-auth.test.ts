import { expect } from 'chai'
import sinon from 'sinon'
import * as userAdminService from '../../../src/modules/user_management/services/user-admin.service'
import { OAuthScopeNames } from '../../../src/libs/enums/oauth-scopes.enum'
import { configPaths } from '../../../src/modules/configuration_manager/paths/paths'
import { envGuard } from '../../helpers/env-guard'
import { FakeBackend } from '../tokens_manager/routes/connectors-http-harness'
import { ADMIN, MemoryKvStore, call, localEntry, seedModels, serve, withSecretKey, type Served } from './support/ai-mode-http'

// Who may read and change the AI mode: reading is for admins, in a session or with a token that may read settings;
// previewing and saving are for an admin in a browser session only, like the other AI model writes. A token, even
// an admin's with config write, cannot change the mode.

describe('AI mode routes: who may call them', function () {
  this.timeout(30000)
  withSecretKey()
  const env = envGuard()
  const backend = new FakeBackend()
  let kv: MemoryKvStore
  let s: Served

  before(() => backend.start())
  after(() => backend.stop())
  beforeEach(async () => {
    env.snapshot()
    process.env.PIPESHUB_PRIVATE_AI_MODES = 'true'
    delete process.env.PIPESHUB_AI_MODE
    sinon.stub(userAdminService, 'isUserOrgAdmin').callsFake(async (userId: unknown) => String(userId) === ADMIN)
    kv = new MemoryKvStore()
    seedModels(kv, { llm: [localEntry('mk-local', true)], embedding: [], aiMode: { mode: 'cloud', overrides: {}, contractVersion: 1 } })
    s = await serve(kv, backend.url)
  })
  afterEach(async () => {
    await s.close()
    sinon.restore()
    env.restore()
  })

  const READ = `pat:${OAuthScopeNames.CONFIG_READ}`
  const WRITE = `pat:${OAuthScopeNames.CONFIG_READ},${OAuthScopeNames.CONFIG_WRITE}`
  const NONE = `pat:${OAuthScopeNames.USER_READ}`
  const body = { mode: 'cloud', overrides: { 'indexing.classify': false }, contractVersion: 1 }

  const GET_CASES: Array<[string, string, number]> = [
    ['an admin in a session', 'admin', 200],
    ['an admin token that may read settings', READ, 200],
    ['an admin token that may not read settings', NONE, 403],
    ['a member in a session', 'member', 403],
  ]
  for (const [who, caller, status] of GET_CASES) {
    it(`GET /ai-mode: ${who} -> ${status}`, async () => {
      const r = await call(s, 'GET', '/ai-mode', undefined, caller)
      expect(r.status, r.text).to.equal(status)
    })
  }

  const WRITE_CASES: Array<[string, string, number]> = [
    ['an admin token with config write', WRITE, 403],
    ['an admin token that may only read', READ, 403],
    ['a member in a session', 'member', 403],
  ]
  for (const [who, caller, status] of WRITE_CASES) {
    it(`POST /ai-mode/preview and PUT /ai-mode: ${who} -> ${status}, nothing written`, async () => {
      const before = kv.values.get(configPaths.aiModels)
      const p = await call(s, 'POST', '/ai-mode/preview', body, caller)
      expect(p.status, p.text).to.equal(status)
      const u = await call(s, 'PUT', '/ai-mode', { ...body, confirmDiffHash: 'sha256:x' }, caller)
      expect(u.status, u.text).to.equal(status)
      expect(kv.values.get(configPaths.aiModels)).to.equal(before)
    })
  }

  it('an admin in a session may preview and save', async () => {
    const p = await call(s, 'POST', '/ai-mode/preview', body)
    expect(p.status, p.text).to.equal(200)
    const u = await call(s, 'PUT', '/ai-mode', { ...body, confirmDiffHash: p.json.diffHash })
    expect(u.status, u.text).to.equal(200)
    expect(u.type).to.match(/^text\/event-stream/)
  })
})
