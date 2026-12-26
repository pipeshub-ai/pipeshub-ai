import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import * as controller from '../../../../src/modules/enterprise_search/controller/es_controller'
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command'
import { ProjectService } from '../../../../src/modules/projects/services/project.service'
import { ProjectsFeature } from '../../../../src/modules/projects/utils/projects-feature'
import {
  ConflictError,
  ForbiddenError,
  NotFoundError,
} from '../../../../src/libs/errors/http.errors'
import { oid } from './chat-test-harness'

/**
 * `POST /search` with a `projectId` searches only the project's sources, as a chat in the project
 * does. The caller's access to the project is checked as for a chat (same errors), and the request's filters can
 * only narrow the project's scope. Without a `projectId` the search is sent as before.
 */

const appConfig: any = { aiBackend: 'http://ai.test', jwtSecret: 'x', scopedJwtSecret: 'y' }
const USER = String(oid())
const ORG = String(oid())
const ALPHA = String(oid())

const ALPHA_APP = '0b9f8d4e-1111-4a2b-9c3d-000000000001'
const ALPHA_KB = '0b9f8d4e-2222-4a2b-9c3d-000000000002'
const ALPHA_GROUP = '0b9f8d4e-3333-4a2b-9c3d-000000000003'
const ALPHA_FILES = '0b9f8d4e-5555-4a2b-9c3d-000000000005'
const BETA_FILES = '0b9f8d4e-6666-4a2b-9c3d-000000000006'
const BOX = '0b9f8d4e-7777-4a2b-9c3d-000000000007'
const OUTSIDE_FOLDER = '0b9f8d4e-8888-4a2b-9c3d-000000000008'

const alpha = (overrides: Record<string, unknown> = {}): any => ({
  _id: ALPHA,
  orgId: ORG,
  userId: USER,
  knowledgeScope: { apps: [ALPHA_APP], kb: [ALPHA_KB], recordGroups: [ALPHA_GROUP] },
  tools: [],
  linkedKnowledgeBaseId: ALPHA_FILES,
  chatSharing: 'private',
  ...overrides,
})

const req = (body: Record<string, unknown>): any => ({
  headers: { authorization: 'Bearer t' },
  body: { query: 'GRANITE-5528', limit: 50, saveHistory: false, ...body },
  params: {},
  query: {},
  user: { userId: USER, orgId: ORG },
  context: { requestId: 'r-project-search' },
  on: sinon.stub(),
})
const res = (): any => {
  const r: any = { status: sinon.stub(), json: sinon.stub() }
  r.status.returns(r)
  return r
}

describe('POST /search inside a project', () => {
  let sent: Array<{ uri: string; body: Record<string, any> }>
  let access: sinon.SinonStub

  beforeEach(() => {
    sent = []
    sinon.stub(ProjectsFeature, 'isEnabled').resolves(true)
    access = sinon.stub(ProjectService, 'assertAccess').resolves({ role: 'viewer', project: alpha() })
    sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (this: any) {
      // The caller's teams, read for the project's access check as for a chat.
      if (String(this.uri).includes('/entity/user/teams')) {
        return { statusCode: 200, data: { teams: [], pagination: { pages: 1 } } } as any
      }
      // The command holds its body as the JSON it sends.
      sent.push({ uri: this.uri, body: JSON.parse(this.body) })
      return { statusCode: 200, data: { searchResults: [], records: [] } } as any
    })
  })
  afterEach(() => {
    sinon.restore()
  })

  async function run(body: Record<string, unknown>): Promise<{ next: sinon.SinonStub; r: any }> {
    const r = res()
    const next = sinon.stub()
    await controller.search(appConfig)(req(body), r, next)
    return { next, r }
  }

  it("with the composer's empty filters, searches the whole project and its files, strictly", async () => {
    const { next } = await run({ projectId: ALPHA, filters: { apps: [], kb: [] } })

    sinon.assert.notCalled(next)
    expect(sent).to.have.length(1)
    expect(sent[0]!.body.filters).to.deep.equal({
      recordGroups: [ALPHA_GROUP],
      apps: [ALPHA_APP],
      kb: [ALPHA_KB, ALPHA_FILES],
      strictScope: true,
    })
  })

  it('with every source turned off, searches only the project\'s own files', async () => {
    await run({ projectId: ALPHA, filters: { apps: [], kb: [] }, noSources: true })

    expect(sent[0]!.body.filters).to.deep.equal({ apps: [], kb: [ALPHA_FILES], strictScope: true })
  })

  it("with only a source the caller can't open picked, searches nothing and says so", async () => {
    const { next } = await run({ projectId: ALPHA, filters: { apps: [], kb: [], records: [`hidden-${'0'.repeat(32)}`] } })

    expect(sent).to.have.length(0)
    const error = next.firstCall.args[0]
    expect(error).to.be.instanceOf(NotFoundError)
    expect(error.message).to.match(/^Nothing in your selection is available to search/)
    // The app shows a search that found nothing, not one that failed.
    expect(error.metadata.accessNotices).to.deep.equal([])
  })

  it('checks access as a chat in the project does, with the project id the request named', async () => {
    await run({ projectId: ALPHA })

    sinon.assert.calledOnce(access)
    expect(access.firstCall.args.slice(0, 4)).to.deep.equal([ORG, USER, ALPHA, 'viewer'])
  })

  it("filters can only narrow: another project's files and org-wide sources are dropped", async () => {
    await run({ projectId: ALPHA, filters: { apps: [ALPHA_APP, BOX], kb: [BETA_FILES] } })

    const filters = sent[0]!.body.filters
    expect(filters.apps).to.deep.equal([ALPHA_APP])
    expect(filters.kb).to.deep.equal([ALPHA_FILES])
    expect(filters.strictScope).to.equal(true)
  })

  it('a folder the project does not list is never sent; one it lists is kept', async () => {
    await run({ projectId: ALPHA, filters: { apps: [], kb: [], recordGroups: [ALPHA_GROUP], records: [OUTSIDE_FOLDER] } })

    const filters = sent[0]!.body.filters
    expect(filters.recordGroups).to.deep.equal([ALPHA_GROUP])
    expect(filters).to.not.have.property('records')
    expect(filters.apps).to.deep.equal([])
    expect(filters.kb).to.deep.equal([ALPHA_FILES])
  })

  it('a project with no sources yet searches nothing outside it', async () => {
    access.resolves({ role: 'viewer', project: alpha({ knowledgeScope: undefined, linkedKnowledgeBaseId: null }) })

    await run({ projectId: ALPHA, filters: { apps: [BOX], kb: [] } })

    expect(sent[0]!.body.filters).to.deep.equal({ apps: [], kb: [], strictScope: true })
  })

  it('a project the caller cannot see is refused before anything is searched', async () => {
    access.rejects(new NotFoundError('Project not found'))

    const { next } = await run({ projectId: ALPHA })

    expect(next.firstCall.args[0]).to.be.instanceOf(NotFoundError)
    expect(sent).to.deep.equal([])
  })

  it('an archived project is refused as a new chat in it is', async () => {
    access.resolves({ role: 'owner', project: alpha({ isArchived: true }) })

    const { next } = await run({ projectId: ALPHA })

    expect(next.firstCall.args[0]).to.be.instanceOf(ConflictError)
    expect(sent).to.deep.equal([])
  })

  it('a token without project:read is refused before the project is read', async () => {
    const r = res()
    const next = sinon.stub()
    const request = req({ projectId: ALPHA })
    request.user = { ...request.user, isOAuth: true, oauthScopes: ['semantic:read'] }

    await controller.search(appConfig)(request, r, next)

    expect(next.firstCall.args[0]).to.be.instanceOf(ForbiddenError)
    sinon.assert.notCalled(access)
    expect(sent).to.deep.equal([])
  })

  it('without a projectId the filters are sent as the request gave them', async () => {
    await run({ filters: { apps: [BOX], kb: [] } })

    sinon.assert.notCalled(access)
    expect(sent[0]!.body.filters).to.deep.equal({ apps: [BOX], kb: [] })
  })
})
