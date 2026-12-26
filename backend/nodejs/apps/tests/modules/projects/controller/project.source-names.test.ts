import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import jwt from 'jsonwebtoken'
import {
  archiveProject,
  createProject,
  getProjectById,
  listProjects,
  pinProject,
  unarchiveProject,
  unpinProject,
  updateProject,
} from '../../../../src/modules/projects/controller/project.controller'
import { ConflictError } from '../../../../src/libs/errors/http.errors'
import { getProjectRepository } from '../../../../src/libs/repositories/project'
import { ProjectService } from '../../../../src/modules/projects/services/project.service'
import { ProjectKnowledgeBaseService } from '../../../../src/modules/projects/services/project-kb.service'
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command'
import { setConversationContext } from '../../../../src/modules/enterprise_search/services/conversation/http/conversation-context'
import { accessCheckBreakers } from '../../../../src/modules/enterprise_search/utils/access-check-breaker'
import { keepSavedSourceNames } from '../../../../src/modules/projects/utils/saved-source-names'
import { forgetSourceVerdicts, sourceHandle } from '../../../../src/modules/projects/utils/source-names'
import { updateProjectSchema, createProjectSchema } from '../../../../src/modules/projects/validators/project.validators'

/**
 * A project member is sent a project source only when they can open it, and a stand-in that says nothing otherwise. "Q4 Launch" lists two
 * collections, Launch Notes (everyone can open it) and Board Only (only Ben, the owner, and Asha, an editor, can),
 * plus a team-shared record group and a record shared with the whole org. Chen is a reader who can open neither
 * Board Only nor the team's group. The access check is the query service's (`/api/v1/chat/records/access`), faked
 * here as one table of who opens what, and asked once per answer.
 */

const ORG = 'bbbbbbbbbbbbbbbbbbbbbbbb'
const BEN = 'aaaaaaaaaaaaaaaaaaaaaaa1'
const ASHA = 'aaaaaaaaaaaaaaaaaaaaaaa2'
const CHEN = 'aaaaaaaaaaaaaaaaaaaaaaa3'
const DANA = 'aaaaaaaaaaaaaaaaaaaaaaa4'
const PROJECT_ID = 'cccccccccccccccccccccccc'

const appConfig: any = {
  aiBackend: 'http://localhost:8000',
  connectorBackend: 'http://localhost:8088',
  jwtSecret: 'test-jwt-secret',
  scopedJwtSecret: 'test-scoped-secret',
}

/** What the project's answers send for a source the caller can't open. */
const standIn = (id: string): string => sourceHandle(appConfig, PROJECT_ID, id)

/** Who opens what: the graph's answer, through their own grants, their team's or the org's. */
const OPENS: Record<string, string[]> = {
  [BEN]: ['kb-notes', 'kb-board', 'rg-team', 'rec-org'],
  [ASHA]: ['kb-notes', 'kb-board', 'rg-team', 'rec-org'],
  // Dana is in the team the group is shared with; she can't open Board Only.
  [DANA]: ['kb-notes', 'rg-team', 'rec-org'],
  [CHEN]: ['kb-notes', 'rec-org'],
}
const NAMES: Record<string, string> = {
  'kb-notes': 'Launch Notes',
  'kb-board': 'Board Only',
  'rg-team': 'Field Ops plans',
  'rec-org': 'Holiday calendar',
}

function makeProject(overrides: Record<string, unknown> = {}): any {
  return {
    _id: PROJECT_ID,
    orgId: ORG,
    userId: BEN,
    name: 'Q4 Launch',
    tools: [],
    members: [],
    visibility: 'org',
    chatSharing: 'members',
    isPinned: false,
    pinnedBy: [],
    isArchived: false,
    isDeleted: false,
    lastActivityAt: 1,
    knowledgeScope: { kb: ['kb-notes', 'kb-board'], recordGroups: ['rg-team'], records: ['rec-org'] },
    appliedFilters: {
      apps: [],
      kb: [
        { id: 'kb-notes', name: 'Launch Notes', nodeType: 'app', connector: 'KB' },
        { id: 'kb-board', name: 'Board Only', nodeType: 'app', connector: 'KB' },
      ],
      recordGroups: [{ id: 'rg-team', name: 'Field Ops plans', nodeType: 'recordGroup', connector: 'DRIVE' }],
      records: [{ id: 'rec-org', name: 'Holiday calendar', nodeType: 'record', connector: 'DRIVE' }],
    },
    ...overrides,
  }
}

const req = (userId: string, extra: Record<string, unknown> = {}): any => ({
  headers: { authorization: 'Bearer t' },
  body: {},
  params: { projectId: PROJECT_ID },
  query: {},
  user: { userId, orgId: ORG },
  ...extra,
})

function res(): any {
  const r: any = { status: sinon.stub(), json: sinon.stub() }
  r.status.returns(r)
  r.json.returns(r)
  return r
}

interface AccessCall {
  userId: string
  orgId: string
  recordIds: string[]
  includePlaceholders?: boolean
}

/** The query service: teams for the role, and the access check read from the token it is sent. */
function fakeServices(opts: { access?: 'answers' | 'fails' | 'hangs'; validForMs?: number } = {}): AccessCall[] {
  const calls: AccessCall[] = []
  sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (this: any) {
    const uri: string = this.uri
    if (uri.includes('/entity/user/teams')) return { statusCode: 200, data: { teams: [] } } as any
    if (!uri.endsWith('/api/v1/chat/records/access')) throw new Error(`unexpected call ${uri}`)
    const token = String(this.headers.authorization).replace(/^Bearer /, '')
    const claims = jwt.verify(token, appConfig.scopedJwtSecret) as Record<string, string>
    const body = typeof this.body === 'string' ? JSON.parse(this.body) : this.body
    const { recordIds, includePlaceholders } = body as Pick<AccessCall, 'recordIds' | 'includePlaceholders'>
    calls.push({ userId: claims.userId!, orgId: claims.orgId!, recordIds, includePlaceholders })
    if (opts.access === 'fails') return { statusCode: 503, data: { detail: 'Access check unavailable' } } as any
    if (opts.access === 'hangs') return new Promise(() => {})
    const opens = new Set(claims.orgId === ORG ? (OPENS[claims.userId!] ?? []) : [])
    const accessible = recordIds.filter((id) => opens.has(id))
    return {
      statusCode: 200,
      data: {
        accessible,
        accessibleUrls: [],
        unmatchedUrls: [],
        names: Object.fromEntries(accessible.map((id) => [id, NAMES[id]])),
        deleted: [],
        ...(opts.validForMs !== undefined && { validUntil: Date.now() + opts.validForMs }),
      },
    } as any
  })
  return calls
}

const sources = (project: any) =>
  Object.fromEntries(
    (['apps', 'kb', 'recordGroups', 'records'] as const).flatMap((key) =>
      (project.appliedFilters?.[key] ?? []).map((n: any) => [n.id, n]),
    ),
  )

describe('project answers name only the sources the caller can open', () => {
  beforeEach(() => {
    accessCheckBreakers.reset()
    forgetSourceVerdicts()
  })
  afterEach(() => {
    sinon.restore()
    accessCheckBreakers.reset()
    forgetSourceVerdicts()
  })

  it("a reader who can't open a source gets a stand-in and that it is closed to them, never what it is", async () => {
    const calls = fakeServices()
    sinon.stub(ProjectService, 'assertAccess').resolves({ role: 'viewer', project: makeProject() })
    const r = res()
    await getProjectById(appConfig)(req(CHEN), r, sinon.stub() as never)

    const project = r.json.firstCall.args[0].project
    const byId = sources(project)
    expect(byId[standIn('kb-board')]).to.deep.equal({ id: standIn('kb-board'), name: '', nodeType: 'hidden', connector: '', unavailable: true })
    expect(byId[standIn('rg-team')]).to.deep.equal({ id: standIn('rg-team'), name: '', nodeType: 'hidden', connector: '', unavailable: true })
    expect(byId['kb-notes']).to.deep.equal({ id: 'kb-notes', name: 'Launch Notes', nodeType: 'app', connector: 'KB' })
    // Shared with the whole org: Chen opens it, so it keeps its name.
    expect(byId['rec-org'].name).to.equal('Holiday calendar')
    // Nowhere in the answer, whatever the field.
    const body = JSON.stringify(r.json.firstCall.args[0])
    expect(body).to.not.include('Board Only')
    expect(body).to.not.include('Field Ops plans')
    expect(body).to.not.include('kb-board')
    expect(body).to.not.include('rg-team')
    // Both still show (and can be removed), in one list whatever list they are stored in.
    expect(project.knowledgeScope).to.deep.equal({
      kb: ['kb-notes'],
      recordGroups: [],
      records: ['rec-org', ...[standIn('kb-board'), standIn('rg-team')].sort()],
    })
    // One check for every source, as Chen, in his org.
    expect(calls).to.have.length(1)
    expect(calls[0]!.userId).to.equal(CHEN)
    expect(calls[0]!.orgId).to.equal(ORG)
    expect([...calls[0]!.recordIds].sort()).to.deep.equal(['kb-board', 'kb-notes', 'rec-org', 'rg-team'])
    // A placeholder folder counts as open to someone who may browse it.
    expect(calls[0]!.includePlaceholders).to.equal(true)
  })

  for (const [who, userId, role] of [
    ['the owner', BEN, 'owner'],
    ['an editor who can open them', ASHA, 'editor'],
  ] as const) {
    it(`${who} gets every name`, async () => {
      fakeServices()
      sinon.stub(ProjectService, 'assertAccess').resolves({ role, project: makeProject() })
      const r = res()
      await getProjectById(appConfig)(req(userId), r, sinon.stub() as never)
      const byId = sources(r.json.firstCall.args[0].project)
      expect(Object.values(byId).map((n: any) => n.name).sort()).to.deep.equal(
        ['Board Only', 'Field Ops plans', 'Holiday calendar', 'Launch Notes'],
      )
      expect(Object.values(byId).some((n: any) => 'unavailable' in n)).to.equal(false)
    })
  }

  it('a team member gets the name of the group shared with their team, and not of one they cannot open', async () => {
    fakeServices()
    sinon.stub(ProjectService, 'assertAccess').resolves({ role: 'editor', project: makeProject() })
    const r = res()
    await getProjectById(appConfig)(req(DANA), r, sinon.stub() as never)
    const byId = sources(r.json.firstCall.args[0].project)
    expect(byId['rg-team'].name).to.equal('Field Ops plans')
    expect(byId[standIn('kb-board')]).to.include({ name: '', unavailable: true })
  })

  it('the owner who lost access to a source they added is not sent its name either', async () => {
    fakeServices()
    sinon.stub(ProjectService, 'assertAccess').resolves({ role: 'owner', project: makeProject({ userId: CHEN }) })
    const r = res()
    await getProjectById(appConfig)(req(CHEN), r, sinon.stub() as never)
    expect(JSON.stringify(r.json.firstCall.args[0])).to.not.include('Board Only')
  })

  for (const access of ['fails', 'hangs'] as const) {
    it(`when the check ${access === 'fails' ? 'fails' : 'does not answer in time'}, no name is sent and none is said closed`, async function () {
      this.timeout(10_000)
      const clock = access === 'hangs' ? sinon.useFakeTimers({ shouldAdvanceTime: true, toFake: ['setTimeout', 'clearTimeout', 'Date'] }) : null
      fakeServices({ access })
      sinon.stub(ProjectService, 'assertAccess').resolves({ role: 'owner', project: makeProject() })
      const r = res()
      const done = getProjectById(appConfig)(req(BEN), r, sinon.stub() as never)
      if (clock) await clock.tickAsync(3_500)
      await done
      expect(r.status.calledWith(200)).to.equal(true)
      const byId = sources(r.json.firstCall.args[0].project)
      for (const node of Object.values(byId) as any[]) {
        expect(node.name).to.equal('')
        expect(node).to.not.have.property('unavailable')
      }
    })
  }

  it('a source listed only by id is checked and hidden too', async () => {
    fakeServices()
    sinon.stub(ProjectService, 'assertAccess').resolves({ role: 'viewer', project: makeProject({ appliedFilters: undefined }) })
    const r = res()
    await getProjectById(appConfig)(req(CHEN), r, sinon.stub() as never)
    const { project } = r.json.firstCall.args[0]
    expect(project.knowledgeScope.kb).to.deep.equal(['kb-notes'])
    expect(project.appliedFilters.records.map((n: any) => n.id)).to.have.members([standIn('kb-board'), standIn('rg-team')])
  })

  it('a project with no source asks nothing', async () => {
    const calls = fakeServices()
    sinon.stub(ProjectService, 'assertAccess').resolves({ role: 'viewer', project: makeProject({ appliedFilters: undefined, knowledgeScope: undefined }) })
    const r = res()
    await getProjectById(appConfig)(req(CHEN), r, sinon.stub() as never)
    expect(calls).to.have.length(0)
    expect(r.status.calledWith(200)).to.equal(true)
  })

  it('the list asks once for every source of every project on the page', async () => {
    const calls = fakeServices()
    const other = makeProject({
      _id: 'dddddddddddddddddddddddd',
      appliedFilters: { apps: [], kb: [{ id: 'kb-board', name: 'Board Only', nodeType: 'app', connector: 'KB' }] },
    })
    sinon.stub(ProjectService, 'list').resolves({
      projects: [{ ...makeProject(), role: 'viewer', conversationCount: 0 }, { ...other, role: 'viewer', conversationCount: 0 }] as any,
      totalCount: 2,
    })
    const r = res()
    const listReq = req(CHEN, { query: { page: 1, limit: 20, scope: 'all', includeArchived: false } })
    // Either form of the list guard's answer: the list itself is stubbed.
    setConversationContext(listReq, { caller: { userId: CHEN, orgId: ORG, teamIds: [] }, listFilter: { $and: [] }, listScope: { $and: [] } } as any)
    const next = sinon.stub()
    await listProjects(appConfig)(listReq, r, next)
    expect(next.called, String(next.firstCall?.args[0])).to.equal(false)
    expect(calls).to.have.length(1)
    expect(JSON.stringify(r.json.firstCall.args[0])).to.not.include('Board Only')
    expect(r.json.firstCall.args[0].projects[0].appliedFilters.kb[0].name).to.equal('Launch Notes')
  })

  it('every answer that carries the project leaves the name out: update, archive, unarchive, pin, unpin', async () => {
    fakeServices()
    const project = makeProject({ members: [{ principalType: 'user', principalId: CHEN, role: 'editor' }] })
    sinon.stub(ProjectService, 'update').resolves(project)
    sinon.stub(ProjectService, 'setArchived').resolves(project)
    sinon.stub(ProjectService, 'setPinned').resolves(project)
    sinon.stub(ProjectService, 'computeRole').returns('editor')
    const handlers = [
      updateProject(appConfig),
      archiveProject(appConfig),
      unarchiveProject(appConfig),
      pinProject(appConfig),
      unpinProject(appConfig),
    ]
    for (const handler of handlers) {
      const r = res()
      const next = sinon.stub()
      await handler(req(CHEN, { body: { name: 'Q4 Launch' } }), r, next)
      expect(next.called, String(next.firstCall?.args[0])).to.equal(false)
      expect(JSON.stringify(r.json.firstCall.args[0])).to.not.include('Board Only')
      expect(sources(r.json.firstCall.args[0].project)[standIn('kb-board')]).to.include({ unavailable: true })
    }
  })
})

describe("a reader's verdicts stand while the access answer holds", () => {
  beforeEach(() => {
    accessCheckBreakers.reset()
    forgetSourceVerdicts()
  })
  afterEach(() => {
    sinon.restore()
    accessCheckBreakers.reset()
    forgetSourceVerdicts()
  })

  const read = async (userId: string, extra: Record<string, unknown> = {}) => {
    const r = res()
    const next = sinon.stub()
    await getProjectById(appConfig)(req(userId, extra), r, next)
    expect(next.called, String(next.firstCall?.args[0])).to.equal(false)
    return sources(r.json.firstCall.args[0].project)
  }

  it('a second read inside the window asks nothing and still leaves the name out', async () => {
    const calls = fakeServices({ validForMs: 30_000 })
    sinon.stub(ProjectService, 'assertAccess').resolves({ role: 'viewer', project: makeProject() })
    await read(CHEN)
    const again = await read(CHEN)
    expect(calls).to.have.length(1)
    expect(again[standIn('kb-board')]).to.deep.include({ name: '', unavailable: true })
    expect(again['kb-notes'].name).to.equal('Launch Notes')
  })

  it('once the answer no longer holds, the next read asks again', async () => {
    const clock = sinon.useFakeTimers({ now: 1_000_000, shouldAdvanceTime: true, toFake: ['Date'] })
    const calls = fakeServices({ validForMs: 5_000 })
    sinon.stub(ProjectService, 'assertAccess').resolves({ role: 'viewer', project: makeProject() })
    await read(CHEN)
    clock.tick(4_000)
    await read(CHEN)
    expect(calls).to.have.length(1)
    clock.tick(1_500)
    await read(CHEN)
    expect(calls).to.have.length(2)
  })

  it('a source not yet answered for the reader is asked alone', async () => {
    const calls = fakeServices({ validForMs: 30_000 })
    const assertAccess = sinon.stub(ProjectService, 'assertAccess')
    assertAccess.onFirstCall().resolves({ role: 'viewer', project: makeProject() })
    const more = makeProject()
    more.appliedFilters.records.push({ id: 'rec-new', name: 'Board minutes', nodeType: 'record', connector: 'DRIVE' })
    assertAccess.onSecondCall().resolves({ role: 'viewer', project: more })
    await read(CHEN)
    const byId = await read(CHEN)
    expect(calls.map((c) => c.recordIds)).to.deep.equal([calls[0]!.recordIds, ['rec-new']])
    expect(byId[standIn('rec-new')]).to.deep.include({ name: '', unavailable: true })
    expect(byId[standIn('kb-board')]).to.deep.include({ name: '', unavailable: true })
  })

  it("another reader is never answered from Chen's verdicts", async () => {
    const calls = fakeServices({ validForMs: 30_000 })
    sinon.stub(ProjectService, 'assertAccess').resolves({ role: 'owner', project: makeProject() })
    await read(CHEN)
    const ben = await read(BEN)
    expect(calls.map((c) => c.userId)).to.deep.equal([CHEN, BEN])
    expect(ben['kb-board'].name).to.equal('Board Only')
  })

  it('the same user in another org is never answered from the first org\'s verdicts', async () => {
    const OTHER_ORG = 'eeeeeeeeeeeeeeeeeeeeeeee'
    const calls = fakeServices({ validForMs: 30_000 })
    sinon.stub(ProjectService, 'assertAccess').resolves({ role: 'viewer', project: makeProject() })
    const home = await read(CHEN)
    expect(home['kb-notes'].name).to.equal('Launch Notes')
    const away = await read(CHEN, { user: { userId: CHEN, orgId: OTHER_ORG } })
    expect(calls.map((c) => c.orgId)).to.deep.equal([ORG, OTHER_ORG])
    for (const node of Object.values(away) as any[]) expect(node).to.deep.include({ name: '', unavailable: true })
  })

  it('a later answer about a new source does not stretch the earlier verdicts past their own window', async () => {
    const clock = sinon.useFakeTimers({ now: 1_000_000, shouldAdvanceTime: true, toFake: ['Date'] })
    const calls = fakeServices({ validForMs: 30_000 })
    const assertAccess = sinon.stub(ProjectService, 'assertAccess')
    const more = makeProject()
    more.appliedFilters.records.push({ id: 'rec-new', name: 'Board minutes', nodeType: 'record', connector: 'DRIVE' })
    assertAccess.onFirstCall().resolves({ role: 'viewer', project: makeProject() })
    assertAccess.resolves({ role: 'viewer', project: more })
    const had = OPENS[CHEN] ?? []
    try {
      await read(CHEN)
      clock.tick(20_000)
      await read(CHEN)
      expect(calls.map((c) => c.recordIds)).to.deep.equal([calls[0]?.recordIds, ['rec-new']])
      // Chen loses Launch Notes; the first answer held for 30 s, so the read just after it ends asks again.
      OPENS[CHEN] = ['rec-org']
      clock.tick(10_500)
      const after = await read(CHEN)
      expect(calls).to.have.length(3)
      expect(after[standIn('kb-notes')]).to.deep.include({ name: '', unavailable: true })
    } finally {
      OPENS[CHEN] = had
    }
  })

  it('a check that failed keeps nothing: the next read asks again', async () => {
    let asked = 0
    sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (this: any) {
      if (String(this.uri).includes('/entity/user/teams')) return { statusCode: 200, data: { teams: [] } } as any
      asked += 1
      return asked === 1
        ? ({ statusCode: 503, data: { detail: 'Access check unavailable' } } as any)
        : ({
            statusCode: 200,
            data: { accessible: ['kb-notes', 'rec-org'], accessibleUrls: [], unmatchedUrls: [], names: {}, deleted: [] },
          } as any)
    })
    sinon.stub(ProjectService, 'assertAccess').resolves({ role: 'viewer', project: makeProject() })
    const first = await read(CHEN)
    // Not answered, so not said to be closed: every source is a stand-in, without `unavailable`.
    expect(first[standIn('kb-board')]).to.deep.equal({ id: standIn('kb-board'), name: '', nodeType: 'hidden', connector: '' })
    accessCheckBreakers.reset()
    const second = await read(CHEN)
    expect(asked).to.equal(2)
    expect(second[standIn('kb-board')]).to.deep.include({ name: '', unavailable: true })
  })

  it('a token limited to some sources is asked every time, and its answer is not kept for the reader', async () => {
    const calls = fakeServices({ validForMs: 30_000 })
    sinon.stub(ProjectService, 'assertAccess').resolves({ role: 'viewer', project: makeProject() })
    const limited = { user: { userId: CHEN, orgId: ORG, knowledgeLimit: { apps: [], recordGroups: [], records: ['rec-org'] } } }
    await read(CHEN, limited)
    await read(CHEN, limited)
    await read(CHEN)
    expect(calls).to.have.length(3)
  })
})

describe('a save by someone who cannot open every source', () => {
  beforeEach(() => {
    accessCheckBreakers.reset()
    forgetSourceVerdicts()
  })
  afterEach(() => {
    sinon.restore()
    accessCheckBreakers.reset()
    forgetSourceVerdicts()
  })

  const node = (id: string) => ({ id, name: NAMES[id] ?? id, nodeType: 'app', connector: 'KB' })
  const hiddenNode = (id: string) => ({ id: standIn(id), name: '', nodeType: 'hidden', connector: '' })

  /** Saves as this person; what was stored (`patch`, with what it was compared to), the answer, and the error. */
  async function save(userId: string, body: Record<string, unknown>, extra: Record<string, unknown> = {}, stored = makeProject()) {
    sinon.stub(ProjectService, 'assertAccess').resolves({ role: 'editor', project: stored })
    sinon.stub(ProjectService, 'computeRole').returns('editor')
    const update = sinon.stub(ProjectService, 'update').callsFake(async (_o, _u, _p, patch) => ({ ...stored, ...patch }) as any)
    const r = res()
    const next = sinon.stub()
    await updateProject(appConfig)(req(userId, { body, ...extra }), r, next)
    return {
      patch: update.firstCall?.args[3] as any,
      expected: update.firstCall?.args[6] as any,
      answer: r.json.firstCall?.args[0],
      error: next.firstCall?.args[0],
    }
  }

  it('what they were sent can be sent back: everything stored stays, where it was', async () => {
    fakeServices()
    const { patch, answer } = await save(CHEN, {
      knowledgeScope: { kb: ['kb-notes'], recordGroups: [], records: ['rec-org', standIn('kb-board'), standIn('rg-team')] },
      appliedFilters: { kb: [node('kb-notes')], records: [node('rec-org'), hiddenNode('kb-board'), hiddenNode('rg-team')] },
    })
    expect(patch.knowledgeScope).to.deep.equal({ kb: ['kb-notes', 'kb-board'], recordGroups: ['rg-team'], records: ['rec-org'] })
    expect(patch.appliedFilters.kb[1]).to.deep.equal({ id: 'kb-board', name: 'Board Only', nodeType: 'app', connector: 'KB' })
    expect(patch.appliedFilters.recordGroups[0].name).to.equal('Field Ops plans')
    expect(answer).to.not.have.property('ignoredSources')
  })

  it('a list without the closed sources removes only what they can open', async () => {
    fakeServices()
    const { patch } = await save(CHEN, { knowledgeScope: { kb: [], records: [] }, appliedFilters: { kb: [], records: [] } })
    expect(patch.knowledgeScope).to.deep.equal({ kb: ['kb-board'], records: [], recordGroups: ['rg-team'] })
  })

  it('an id they can\'t open is answered the same whether the project holds it, it exists or it is made up', async () => {
    const answers = []
    for (const guess of ['kb-board', 'kb-elsewhere']) {
      fakeServices()
      const { patch, answer, error } = await save(CHEN, {
        knowledgeScope: { kb: ['kb-notes', guess], records: ['rec-org'] },
        appliedFilters: { kb: [node('kb-notes'), { ...node('kb-notes'), id: guess, name: '' }], records: [node('rec-org')] },
      })
      expect(error).to.equal(undefined)
      expect(patch.knowledgeScope.kb).to.deep.equal(['kb-notes', 'kb-board'])
      expect(answer.ignoredSources).to.deep.equal([guess])
      answers.push(JSON.stringify(answer).split(guess).join('GUESS'))
      sinon.restore()
      forgetSourceVerdicts()
    }
    expect(answers[0]).to.equal(answers[1])
  })

  it('every id of a save is asked, also one answered a moment ago', async () => {
    const calls = fakeServices({ validForMs: 30_000 })
    await save(CHEN, { knowledgeScope: { kb: ['kb-notes'] } })
    sinon.restore()
    const again = fakeServices({ validForMs: 30_000 })
    await save(CHEN, { knowledgeScope: { kb: ['kb-notes', 'kb-board'] } })
    expect(calls[0]!.recordIds).to.have.members(['kb-notes', 'kb-board', 'rg-team', 'rec-org'])
    expect(again[0]!.recordIds).to.have.members(['kb-notes', 'kb-board', 'rg-team', 'rec-org'])
  })

  it('a source that opened since the page was read is kept by its stand-in', async () => {
    fakeServices()
    // Asha can open everything now; her page is from before.
    const { patch } = await save(ASHA, {
      knowledgeScope: { kb: ['kb-notes'], records: ['rec-org', standIn('kb-board'), standIn('rg-team')] },
    })
    expect(patch.knowledgeScope).to.deep.equal({ kb: ['kb-notes', 'kb-board'], recordGroups: ['rg-team'], records: ['rec-org'] })
  })

  it('removes only the closed source that was named', async () => {
    fakeServices()
    const { patch } = await save(CHEN, { removeSources: [standIn('kb-board')] })
    expect(patch.knowledgeScope).to.deep.equal({ kb: ['kb-notes'], recordGroups: ['rg-team'], records: ['rec-org'] })
    expect(patch.appliedFilters.kb.map((n: any) => n.id)).to.deep.equal(['kb-notes'])
    expect(patch).to.not.have.property('removeSources')
  })

  it('removes the only source by its stand-in while access cannot be checked, but adds none then', async () => {
    const only = () =>
      makeProject({ knowledgeScope: { kb: ['kb-board'] }, appliedFilters: { kb: [node('kb-board')] } })
    const removeSources = [standIn('kb-board')]
    fakeServices({ access: 'fails' })
    const emptied = { knowledgeScope: { kb: [] }, appliedFilters: { kb: [] }, removeSources }
    const { patch, error } = await save(CHEN, emptied, {}, only())
    expect(error).to.equal(undefined)
    expect(patch.knowledgeScope).to.deep.equal({ kb: [] })
    expect(patch.appliedFilters).to.deep.equal({ kb: [] })
    sinon.restore()
    fakeServices({ access: 'fails' })
    const added = await save(CHEN, { knowledgeScope: { kb: ['kb-notes'] }, removeSources }, {}, only())
    expect(added.error).to.have.property('statusCode', 503)
    expect(added.patch).to.equal(undefined)
  })

  it('a token limited to some sources removes none, and loses none it does not reach', async () => {
    fakeServices()
    const limited = { user: { userId: BEN, orgId: ORG, knowledgeLimit: { apps: [], recordGroups: [], records: ['rec-org'] } } }
    const refused = await save(BEN, { removeSources: [standIn('kb-board')] }, limited)
    expect(refused.error).to.have.property('statusCode', 403)
    expect(refused.patch).to.equal(undefined)
  })

  it('stores nothing when access could not be checked', async () => {
    fakeServices({ access: 'fails' })
    const { error, patch } = await save(BEN, { knowledgeScope: { kb: [] }, appliedFilters: { kb: [] } })
    expect(error).to.have.property('statusCode', 503)
    expect(patch).to.equal(undefined)
  })

  it('a save of tools while the MCP servers cannot be listed is refused before anything is changed', async () => {
    fakeServices()
    const revoke = sinon.stub(ProjectKnowledgeBaseService, 'revokeOrgVisibility').resolves()
    const stored = makeProject({ tools: ['mcp_github_list'], linkedKnowledgeBaseId: 'kb-files' })
    const { patch, error } = await save(BEN, { visibility: 'private', tools: ['slack.send'] }, {}, stored)
    expect(error.statusCode).to.equal(503)
    expect(patch).to.equal(undefined)
    expect(revoke.called).to.equal(false)
  })

  it("a new project stores a tool of the creator's personal server with that server's id, and none that is not theirs", async () => {
    sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
      statusCode: 200,
      data: { instances: [{ _id: 'srv-mine', scope: 'personal', tools: [{ namespacedName: 'mcp_mine_list' }] }] },
    } as never)
    const create = sinon.stub(ProjectService, 'create').resolves(makeProject())
    const body = { name: 'P', tools: ['slack.send', 'mcp_mine_list', 'mcp_other_list'] }
    await createProject(appConfig)(req(CHEN, { body }), res(), sinon.stub() as never)
    expect(create.firstCall.args[2]).to.deep.equal({ name: 'P', tools: ['slack.send', 'srv-mine:mcp_mine_list'] })
  })

  it('a new project with MCP tools is refused while the servers cannot be listed', async () => {
    fakeServices()
    const create = sinon.stub(ProjectService, 'create').resolves(makeProject())
    const next = sinon.stub()
    await createProject(appConfig)(req(CHEN, { body: { name: 'P', tools: ['mcp_mine_list'] } }), res(), next)
    expect(next.firstCall.args[0].statusCode).to.equal(503)
    expect(create.called).to.equal(false)
  })

  it('removes a tool named by its stand-in, and nothing else', async () => {
    fakeServices()
    const stored = makeProject({ tools: ['slack.send', 'mcp_github_list'] })
    const { patch, expected } = await save(CHEN, { removeTools: [standIn('mcp_github_list')] }, {}, stored)
    expect(patch).to.deep.equal({ tools: ['slack.send'] })
    expect(expected).to.deep.equal({ tools: ['slack.send', 'mcp_github_list'] })
  })

  it('hands the store what it read, for the lists it writes only', async () => {
    fakeServices()
    const stored = makeProject()
    const { expected } = await save(BEN, { knowledgeScope: { kb: ['kb-notes'] } }, {}, stored)
    expect(expected).to.deep.equal({ knowledgeScope: stored.knowledgeScope })
  })

  it('passes on that another save came first', async () => {
    fakeServices()
    const stored = makeProject()
    sinon.stub(ProjectService, 'assertAccess').resolves({ role: 'editor', project: stored })
    const conflict = new ConflictError('changed')
    const write = sinon.stub(getProjectRepository(), 'update').rejects(conflict)
    const next = sinon.stub()
    await updateProject(appConfig)(req(BEN, { body: { knowledgeScope: { kb: [] } } }), res(), next)
    expect(next.firstCall.args[0]).to.equal(conflict)
    expect(write.firstCall.args[2]).to.deep.equal({ knowledgeScope: stored.knowledgeScope })
  })

  it('a new project asks about every source, also one answered a moment ago', async () => {
    fakeServices({ validForMs: 30_000 })
    sinon.stub(ProjectService, 'assertAccess').resolves({ role: 'viewer', project: makeProject() })
    await getProjectById(appConfig)(req(CHEN), res(), sinon.stub() as never)
    sinon.restore()
    const calls = fakeServices({ validForMs: 30_000 })
    const next = sinon.stub()
    await createProject(appConfig)(req(CHEN, { body: { name: 'Mine', knowledgeScope: { kb: ['kb-board'] } } }), res(), next)
    expect(calls.map((call) => call.recordIds)).to.deep.equal([['kb-board']])
    expect(next.firstCall.args[0].message).to.equal('Source(s) not found: kb-board')
  })

  it('a new project takes only sources its creator can open, and says missing for any other', async () => {
    fakeServices()
    const create = sinon.stub(ProjectService, 'create').resolves(makeProject())
    const refused = []
    for (const id of ['kb-board', 'kb-made-up']) {
      const next = sinon.stub()
      await createProject(appConfig)(req(CHEN, { body: { name: 'P', knowledgeScope: { kb: ['kb-notes', id] } } }), res(), next)
      const error = next.firstCall.args[0]
      refused.push([error.statusCode, String(error.message).replace(id, 'ID')])
    }
    expect(refused[0]).to.deep.equal([400, 'Source(s) not found: ID'])
    expect(refused[1]).to.deep.equal(refused[0])
    expect(create.called).to.equal(false)
    const r = res()
    await createProject(appConfig)(req(CHEN, { body: { name: 'P', knowledgeScope: { kb: ['kb-notes'] } } }), r, sinon.stub() as never)
    expect(r.status.calledWith(201)).to.equal(true)
  })
})

describe('an edit by someone sent a source without its name', () => {
  it('accepts the empty name on update, and still refuses it on create', () => {
    const node = { id: 'kb-board', name: '', nodeType: 'app', connector: 'KB', unavailable: true }
    const update = updateProjectSchema.safeParse({ params: { projectId: PROJECT_ID }, body: { appliedFilters: { kb: [node] } } })
    expect(update.success).to.equal(true)
    // The flag is the server's to say: it is not stored.
    expect((update as any).data.body.appliedFilters.kb[0]).to.not.have.property('unavailable')
    const create = createProjectSchema.safeParse({ body: { name: 'P', appliedFilters: { kb: [node] } } })
    expect(create.success).to.equal(false)
  })

  it('keeps the saved name for that id, in whichever list it is sent, and refuses a new one without a name', () => {
    const saved = { kb: [{ id: 'kb-board', name: 'Board Only', nodeType: 'app', connector: 'KB' }] }
    const kept = keepSavedSourceNames(
      { kb: [{ id: 'kb-board', name: '', nodeType: 'app', connector: 'KB' }], apps: [] },
      saved,
    )
    expect(kept).to.deep.equal({
      appliedFilters: { kb: [{ id: 'kb-board', name: 'Board Only', nodeType: 'app', connector: 'KB' }], apps: [] },
    })
    // A name sent is the name saved: an editor who renames keeps their rename.
    expect(
      keepSavedSourceNames({ kb: [{ id: 'kb-board', name: 'Board', nodeType: 'app', connector: 'KB' }] }, saved),
    ).to.deep.equal({ appliedFilters: { kb: [{ id: 'kb-board', name: 'Board', nodeType: 'app', connector: 'KB' }] } })
    expect(
      keepSavedSourceNames({ records: [{ id: 'r-new', name: '', nodeType: 'record', connector: '' }] }, saved),
    ).to.deep.equal({ missingName: 'r-new' })
  })
})

describe('the spec says what a project answer and an update carry', () => {
  // eslint-disable-next-line @typescript-eslint/no-require-imports
  const yaml = require('js-yaml') as { load: (s: string) => any }
  // eslint-disable-next-line @typescript-eslint/no-require-imports
  const { readFileSync } = require('fs') as typeof import('fs')
  const spec = yaml.load(
    readFileSync(require.resolve('../../../../src/modules/api-docs/pipeshub-openapi.yaml'), 'utf8'),
  )
  const schemas = spec.components.schemas
  const refOf = (s: any) => String(s.$ref).split('/').pop() as string

  it('a project answer: a name may be empty, `unavailable` is said, and every key the server sends is described', async () => {
    const shown = schemas[refOf(schemas.Project.properties.appliedFilters)]
    const node = schemas[refOf(shown.properties.kb.items)]
    expect(node.properties.name.minLength).to.equal(undefined)
    expect(node.properties.unavailable.type).to.equal('boolean')
    fakeServices()
    sinon.stub(ProjectService, 'assertAccess').resolves({ role: 'viewer', project: makeProject() })
    const r = res()
    await getProjectById(appConfig)(req(CHEN), r, sinon.stub() as never)
    accessCheckBreakers.reset()
    sinon.restore()
    for (const n of Object.values(sources(r.json.firstCall.args[0].project)) as any[]) {
      for (const key of Object.keys(n)) expect(Object.keys(node.properties), key).to.include(key)
      for (const key of node.required) expect(n, key).to.have.property(key)
    }
  })

  it('an update may send a saved source back without its name; a create may not', () => {
    const update = schemas[refOf(schemas.UpdateProjectRequest.properties.appliedFilters)]
    expect(schemas[refOf(update.properties.kb.items)].properties.name.minLength).to.equal(undefined)
    const create = schemas[refOf(schemas.CreateProjectRequest.properties.appliedFilters)]
    expect(schemas[refOf(create.properties.kb.items)].properties.name.minLength).to.equal(1)
  })
})
