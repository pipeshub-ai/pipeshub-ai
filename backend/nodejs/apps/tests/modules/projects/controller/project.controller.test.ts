import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import mongoose from 'mongoose'
import { editionListContext } from '../../../support/edition-stores'
import {
  createProject,
  listProjects,
  getProjectById,
  updateProject,
  deleteProject,
  archiveProject,
  unarchiveProject,
  pinProject,
  unpinProject,
  getProjectConversations,
  listProjectMembers,
  upsertProjectMembers,
  removeProjectMember,
  ensureProjectKnowledgeBase,
} from '../../../../src/modules/projects/controller/project.controller'
import { MongoProjectRepository } from '../../../../src/libs/repositories/project/mongo'
import * as connectorUtils from '../../../../src/modules/tokens_manager/utils/connector.utils'
import { HttpMethod } from '../../../../src/libs/enums/http-methods.enum'
import { ProjectService } from '../../../../src/modules/projects/services/project.service'
import {
  ProjectKnowledgeBaseService,
  ProjectSharingChangedError,
} from '../../../../src/modules/projects/services/project-kb.service'
import * as accessMark from '../../../../src/modules/projects/services/project-access-mark'
import { runWithRequestContext } from '../../../../src/libs/context/request-context'
import { asRequestUser } from '../../../helpers/request-org-context'
import { setConversationContext } from '../../../../src/modules/enterprise_search/services/conversation/http/conversation-context'
import { ChatSession } from '../../../../src/modules/enterprise_search/schema/chat.session.schema'
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command'
import { BadRequestError, ConflictError, ForbiddenError, NotFoundError } from '../../../../src/libs/errors/http.errors'
import { classifyError } from '../../../../src/libs/utils/error-class'

const VALID_OID = 'aaaaaaaaaaaaaaaaaaaaaaaa'
const VALID_OID2 = 'bbbbbbbbbbbbbbbbbbbbbbbb'
const PROJECT_ID = 'cccccccccccccccccccccccc'

function createMockAppConfig(): any {
  return {
    aiBackend: 'http://localhost:8000',
    connectorBackend: 'http://localhost:8088',
    jwtSecret: 'test-jwt-secret',
    scopedJwtSecret: 'test-scoped-secret',
    cmBackend: 'http://localhost:3001',
    iamBackend: 'http://localhost:3001',
    frontendUrl: 'http://localhost:3000',
  }
}

function createMockRequest(overrides: Record<string, any> = {}): any {
  return {
    headers: { authorization: 'Bearer test-token' },
    body: {},
    params: {},
    query: {},
    user: { userId: VALID_OID, orgId: VALID_OID2, email: 'test@test.com', fullName: 'Test User' },
    ...overrides,
  }
}

function createMockResponse(): any {
  const res: any = {
    status: sinon.stub(),
    json: sinon.stub(),
  }
  res.status.returns(res)
  res.json.returns(res)
  return res
}

function createMockNext(): sinon.SinonStub {
  return sinon.stub()
}

function makeProjectDoc(overrides: Record<string, any> = {}): any {
  const base = {
    orgId: new mongoose.Types.ObjectId(VALID_OID2),
    userId: new mongoose.Types.ObjectId(VALID_OID),
    name: 'Q3 Plan',
    tools: [] as string[],
    linkedKnowledgeBaseId: null,
    members: [] as any[],
    visibility: 'private',
    chatSharing: 'private',
    isPinned: false,
    isArchived: false,
    isDeleted: false,
    lastActivityAt: Date.now(),
    ...overrides,
  }
  return {
    ...base,
    toObject: () => ({ ...base }),
  }
}

/** `resolveCallerTeamIds` (team-membership.ts) hits this same class for `entity/user/teams` — stub it so route handlers under test never issue a real HTTP call. */
function stubExistingUsers(...ids: string[]): sinon.SinonStub {
  sinon.stub(ProjectService, 'withMemberNames').callsFake(async (_org, members) => members as any)
  return sinon.stub(ProjectService, 'findExistingUserIds').resolves(new Set(ids))
}

function stubNoTeamMemberships(): sinon.SinonStub {
  return sinon
    .stub(AIServiceCommand.prototype, 'execute')
    .resolves({ statusCode: 200, data: { teams: [] } } as any)
}

describe('project.controller', () => {
  // Inside the describe: at file level, mocha applies them to every file in a serial (--no-parallel) run.
  let markStub: sinon.SinonStub
  beforeEach(() => {
    // Every change of the sharing reads the stored project again.
    sinon.stub(MongoProjectRepository.prototype, 'getLive').resolves(null)
    markStub = sinon.stub(accessMark, 'markAccess').resolves()
    sinon.stub(accessMark, 'whenNotChecked').resolves(null)
  })
  afterEach(() => {
    sinon.restore()
  })

  describe('createProject', () => {
    it('creates a project and returns 201', async () => {
      const project = makeProjectDoc({ name: 'New Project' })
      sinon.stub(ProjectService, 'create').resolves(project)

      const req = createMockRequest({ body: { name: 'New Project' } })
      const res = createMockResponse()
      const next = createMockNext()

      await createProject(createMockAppConfig())(req, res, next)

      expect(next.called).to.be.false
      expect(res.status.calledWith(201)).to.be.true
      const body = res.json.firstCall.args[0]
      expect(body.project).to.deep.include({ ...project.toObject(), role: 'owner' })
    })

    it('forwards service errors to next', async () => {
      const error = new Error('validation failed')
      sinon.stub(ProjectService, 'create').rejects(error)

      const req = createMockRequest({ body: {} })
      const res = createMockResponse()
      const next = createMockNext()

      await createProject(createMockAppConfig())(req, res, next)

      expect(next.calledWith(error)).to.be.true
      expect(res.status.called).to.be.false
    })
  })

  describe('listProjects', () => {
    const LIST_FILTER = { $and: [{ marker: 'from-guard' }] }

    it('paginates and returns totalPages computed from totalCount/limit', async () => {
      stubNoTeamMemberships()
      const rows = [makeProjectDoc()]
      sinon.stub(ProjectService, 'list').resolves({ projects: rows as any, totalCount: 25 })
      const reconcile = sinon.stub(ProjectKnowledgeBaseService, 'reconcileOwnedOnce').resolves()

      const req = createMockRequest({
        query: { page: 1, limit: 10, scope: 'mine', includeArchived: false },
      })
      setConversationContext(req, { caller: { userId: VALID_OID, orgId: VALID_OID2, teamIds: [] }, listFilter: LIST_FILTER })
      const res = createMockResponse()
      const next = createMockNext()

      await listProjects(createMockAppConfig())(req, res, next)

      expect(next.called).to.be.false
      expect(res.status.calledWith(200)).to.be.true
      const body = res.json.firstCall.args[0]
      expect(body.projects).to.equal(rows)
      expect(body.pagination).to.deep.equal({ page: 1, limit: 10, totalCount: 25, totalPages: 3 })
      expect(reconcile.firstCall.args.slice(2)).to.deep.equal([VALID_OID2, VALID_OID])
    })

    it('passes the exact archive filter and the guard list filter through to ProjectService.list', async () => {
      stubNoTeamMemberships()
      const listStub = sinon.stub(ProjectService, 'list').resolves({
        projects: [],
        totalCount: 0,
      })

      const req = createMockRequest({
        query: {
          page: 1,
          limit: 10,
          scope: 'all',
          includeArchived: false,
          isArchived: true,
        },
      })
      setConversationContext(req, { caller: { userId: VALID_OID, orgId: VALID_OID2, teamIds: [] }, listFilter: LIST_FILTER })
      const res = createMockResponse()
      const next = createMockNext()

      await listProjects(createMockAppConfig())(req, res, next)

      expect(next.called).to.be.false
      expect(listStub.firstCall.args[2]).to.deep.include({
        includeArchived: false,
        isArchived: true,
        visibleConversations: { editionFilter: LIST_FILTER },
      })
    })

    it('forwards service errors to next', async () => {
      stubNoTeamMemberships()
      const error = new Error('db down')
      sinon.stub(ProjectService, 'list').rejects(error)

      const req = createMockRequest({ query: { page: 1, limit: 10, scope: 'mine', includeArchived: false } })
      setConversationContext(req, { caller: { userId: VALID_OID, orgId: VALID_OID2, teamIds: [] }, listFilter: LIST_FILTER })
      const res = createMockResponse()
      const next = createMockNext()

      await listProjects(createMockAppConfig())(req, res, next)

      expect(next.calledWith(error)).to.be.true
    })

    it('passes the resolved caller team ids through to ProjectService.list', async () => {
      sinon
        .stub(AIServiceCommand.prototype, 'execute')
        .resolves({ statusCode: 200, data: { teams: [{ id: 'team-1' }] } } as any)
      const listStub = sinon.stub(ProjectService, 'list').resolves({ projects: [], totalCount: 0 })

      const req = createMockRequest({
        query: { page: 1, limit: 10, scope: 'all', includeArchived: false },
      })
      setConversationContext(req, { caller: { userId: VALID_OID, orgId: VALID_OID2, teamIds: [] }, listFilter: LIST_FILTER })
      const res = createMockResponse()
      const next = createMockNext()

      await listProjects(createMockAppConfig())(req, res, next)

      expect(listStub.firstCall.args[3]).to.deep.equal(['team-1'])
    })
  })

  describe('getProjectById', () => {
    it('merges the computed role onto the plain project object', async () => {
      stubNoTeamMemberships()
      const project = makeProjectDoc({ name: 'Shared Project' })
      sinon.stub(ProjectService, 'assertAccess').resolves({ role: 'editor', project })

      const req = createMockRequest({ params: { projectId: PROJECT_ID } })
      const res = createMockResponse()
      const next = createMockNext()

      await getProjectById(createMockAppConfig())(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      const body = res.json.firstCall.args[0]
      expect(body.project.role).to.equal('editor')
      expect(body.project.name).to.equal('Shared Project')
    })

    for (const [role, calls] of [['owner', 1], ['editor', 0]] as const) {
      it(`${calls ? 'brings' : 'does not bring'} the access to the files up to date when the ${role} opens the project`, async () => {
        stubNoTeamMemberships()
        sinon.stub(ProjectService, 'assertAccess').resolves({ role, project: makeProjectDoc({ linkedKnowledgeBaseId: 'kb-1' }) })
        const syncStub = sinon.stub(ProjectKnowledgeBaseService, 'syncMemberPermissions').rejects(new Error('refused'))

        await getProjectById(createMockAppConfig())(
          createMockRequest({ params: { projectId: PROJECT_ID } }), createMockResponse(), createMockNext(),
        )

        expect(syncStub.callCount).to.equal(calls)
        // Opening a page is no save: it only takes access away.
        if (calls) expect(syncStub.firstCall.args[3]).to.equal('nothing')
      })
    }

    it('answers a member only after the teams of the project got their level on its files', async () => {
      stubNoTeamMemberships()
      const project = makeProjectDoc({ linkedKnowledgeBaseId: 'kb-1' })
      sinon.stub(ProjectService, 'assertAccess').resolves({ role: 'viewer', project })
      const res = createMockResponse()
      let answered: boolean | undefined
      const levels = sinon.stub(ProjectKnowledgeBaseService, 'giveTeamsTheirLevel').callsFake(async () => {
        await new Promise((resolve) => setImmediate(resolve))
        answered = res.status.called
      })

      await getProjectById(createMockAppConfig())(createMockRequest({ params: { projectId: PROJECT_ID } }), res, createMockNext())

      expect(levels.firstCall.args[1]).to.equal(project)
      expect(answered).to.equal(false)
      expect(res.status.calledWith(200)).to.be.true
    })

    it('forwards NotFoundError/ForbiddenError from assertAccess to next', async () => {
      stubNoTeamMemberships()
      const error = new Error('Project not found')
      sinon.stub(ProjectService, 'assertAccess').rejects(error)

      const req = createMockRequest({ params: { projectId: PROJECT_ID } })
      const res = createMockResponse()
      const next = createMockNext()

      await getProjectById(createMockAppConfig())(req, res, next)

      expect(next.calledWith(error)).to.be.true
    })
  })

  describe('updateProject: a save to private that is stored although its answer is lost', () => {
    for (const syncFails of [false, true]) {
      it(`closes the files to the org, and answers the save's own error${syncFails ? ', also when closing them fails' : ''}`, async () => {
        stubNoTeamMemberships()
        const allOrg = `all_${VALID_OID2}`
        const shared = makeProjectDoc({ _id: PROJECT_ID, orgId: VALID_OID2, userId: VALID_OID, visibility: 'org', linkedKnowledgeBaseId: 'kb-1' })
        let stored = shared
        const teams = new Set([allOrg])
        sinon.stub(ProjectService, 'assertAccess').resolves({ role: 'owner', project: shared })
        ;(MongoProjectRepository.prototype.getLive as sinon.SinonStub).callsFake(async () => stored)
        sinon.stub(ProjectService, 'update').callsFake(async () => {
          stored = { ...shared, visibility: 'private' }
          // The owner's other device gave the access again after it was taken away.
          teams.add(allOrg)
          throw new Error('connection lost')
        })
        let revokes = 0
        const connector = sinon.stub(connectorUtils, 'executeConnectorCommand').callsFake((async (_uri: string, method: string, _headers: unknown, body: any) => {
          if (method === HttpMethod.GET) {
            return {
              statusCode: 200,
              data: { permissions: [{ id: 'k', userId: VALID_OID, role: 'OWNER' }, ...[...teams].map((id) => ({ id }))] },
            }
          }
          revokes += 1
          if (syncFails && revokes > 1) return { statusCode: 503 }
          body.teamIds.forEach((id: string) => teams.delete(id))
          return { statusCode: 200 }
        }) as never)
        const next = createMockNext()

        const user = { orgId: VALID_OID2, userId: VALID_OID }
        await runWithRequestContext({ rootId: 'test', ...user }, () => asRequestUser(user, () =>
          updateProject(createMockAppConfig())(
            createMockRequest({ params: { projectId: PROJECT_ID }, body: { visibility: 'private' } }),
            createMockResponse(),
            next,
          )))

        expect(teams.has(allOrg)).to.equal(syncFails)
        expect(connector.getCalls().some((call) => call.args[1] === HttpMethod.POST), 'gives nothing').to.be.false
        expect(next.firstCall.args[0].message).to.match(/^The sharing change could not be completed\. Your organization may not be able to open /)
      })
    }
  })

  describe('updateProject', () => {
    it('applies the patch and returns the updated project with role', async () => {
      stubNoTeamMemberships()
      const updated = makeProjectDoc({ name: 'Renamed' })
      sinon.stub(ProjectService, 'update').resolves(updated)
      sinon.stub(ProjectService, 'computeRole').returns('editor')

      const req = createMockRequest({ params: { projectId: PROJECT_ID }, body: { name: 'Renamed' } })
      const res = createMockResponse()
      const next = createMockNext()

      await updateProject(createMockAppConfig())(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      const body = res.json.firstCall.args[0]
      expect(body.project).to.deep.include({ ...updated.toObject(), role: 'editor' })
    })

    it('grants the org team KB permission when visibility changes to org', async () => {
      stubNoTeamMemberships()
      const updated = makeProjectDoc({ visibility: 'org', linkedKnowledgeBaseId: 'kb-1' })
      sinon.stub(ProjectService, 'update').resolves(updated)
      const syncStub = sinon.stub(ProjectKnowledgeBaseService, 'syncMemberPermissions').resolves()
      const revokeStub = sinon.stub(ProjectKnowledgeBaseService, 'revokeOrgVisibility').resolves()

      const req = createMockRequest({
        params: { projectId: PROJECT_ID },
        body: { visibility: 'org' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await updateProject(createMockAppConfig())(req, res, next)

      expect(syncStub.calledWith(sinon.match.any, sinon.match.any, updated)).to.be.true
      expect(revokeStub.called).to.be.false
    })

    it('revokes the org team KB permission when visibility changes to private', async () => {
      stubNoTeamMemberships()
      const current = makeProjectDoc({ visibility: 'org', linkedKnowledgeBaseId: 'kb-1' })
      const updated = makeProjectDoc({ visibility: 'private', linkedKnowledgeBaseId: 'kb-1' })
      sinon.stub(ProjectService, 'assertAccess').resolves({ role: 'owner', project: current })
      const updateStub = sinon.stub(ProjectService, 'update').resolves(updated)
      sinon.stub(ProjectService, 'computeRole').returns('owner')
      const syncStub = sinon.stub(ProjectKnowledgeBaseService, 'syncMemberPermissions').resolves()
      const revokeStub = sinon.stub(ProjectKnowledgeBaseService, 'revokeOrgVisibility').resolves()

      const req = createMockRequest({
        params: { projectId: PROJECT_ID },
        body: { visibility: 'private' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await updateProject(createMockAppConfig())(req, res, next)

      expect(revokeStub.calledWith(sinon.match.any, sinon.match.any, current)).to.be.true
      expect(revokeStub.calledBefore(updateStub)).to.be.true
      expect(syncStub.calledOnceWith(sinon.match.any, sinon.match.any, updated)).to.be.true
      expect(syncStub.calledAfter(updateStub)).to.be.true
    })

    it('notes that access is about to shrink before private is stored, also before a collection is linked, or stores nothing', async () => {
      stubNoTeamMemberships()
      const project = makeProjectDoc({ visibility: 'org', linkedKnowledgeBaseId: null })
      sinon.stub(ProjectService, 'assertAccess').resolves({ role: 'owner', project })
      const updateStub = sinon.stub(ProjectService, 'update').resolves(project)
      sinon.stub(ProjectKnowledgeBaseService, 'syncMemberPermissions').resolves()
      const save = async () => {
        const next = createMockNext()
        await updateProject(createMockAppConfig())(
          createMockRequest({ params: { projectId: PROJECT_ID }, body: { visibility: 'private' } }),
          createMockResponse(),
          next,
        )
        return next
      }

      await save()
      expect(markStub.calledOnceWith(PROJECT_ID)).to.be.true
      expect(markStub.calledBefore(updateStub)).to.be.true

      const down = new Error('store down')
      markStub.rejects(down)
      expect((await save()).calledOnceWith(down)).to.be.true
      expect(updateStub.calledOnce).to.be.true
    })

    it("closes the files again when another save gave the org's access back before private was stored", async () => {
      stubNoTeamMemberships()
      let stored: 'org' | 'private' = 'org'
      let orgCanOpen = true
      const project = () => makeProjectDoc({ visibility: stored, linkedKnowledgeBaseId: 'kb-1' })
      sinon.stub(ProjectService, 'assertAccess').callsFake(async () => ({ role: 'owner', project: project() }))
      sinon.stub(ProjectKnowledgeBaseService, 'revokeOrgVisibility').callsFake(async () => {
        orgCanOpen = false
      })
      sinon.stub(ProjectService, 'update').callsFake(async () => {
        // The other save was refused and still finds the project open to the org.
        if (stored === 'org') orgCanOpen = true
        stored = 'private'
        return project()
      })
      sinon.stub(ProjectKnowledgeBaseService, 'syncMemberPermissions').callsFake(async () => {
        orgCanOpen = stored === 'org'
      })

      const res = createMockResponse()
      await updateProject(createMockAppConfig())(
        createMockRequest({ params: { projectId: PROJECT_ID }, body: { visibility: 'private' } }),
        res,
        createMockNext(),
      )

      expect(res.status.calledWith(200)).to.be.true
      expect(orgCanOpen).to.be.false
    })

    it('answers the error of the access update, and saving the same again runs it again', async () => {
      stubNoTeamMemberships()
      const project = makeProjectDoc({ visibility: 'private', linkedKnowledgeBaseId: 'kb-1' })
      sinon.stub(ProjectService, 'assertAccess').resolves({ role: 'owner', project })
      sinon.stub(ProjectService, 'update').resolves(project)
      const failure = new Error('KB service unavailable')
      const syncStub = sinon.stub(ProjectKnowledgeBaseService, 'syncMemberPermissions').resolves()
      syncStub.onFirstCall().rejects(failure)
      const save = async () => {
        const res = createMockResponse()
        const next = createMockNext()
        await updateProject(createMockAppConfig())(
          createMockRequest({ params: { projectId: PROJECT_ID }, body: { visibility: 'private' } }),
          res,
          next,
        )
        return { res, next }
      }

      const failed = await save()
      expect(failed.next.calledOnceWith(failure)).to.be.true
      expect(failed.res.status.called).to.be.false

      expect((await save()).res.status.calledWith(200)).to.be.true
      expect(syncStub.calledTwice).to.be.true
    })

    it('skips visibility sync when the patch does not touch visibility', async () => {
      stubNoTeamMemberships()
      const updated = makeProjectDoc({ linkedKnowledgeBaseId: 'kb-1' })
      sinon.stub(ProjectService, 'update').resolves(updated)
      const syncStub = sinon.stub(ProjectKnowledgeBaseService, 'syncMemberPermissions').resolves()
      const revokeStub = sinon.stub(ProjectKnowledgeBaseService, 'revokeOrgVisibility').resolves()

      const req = createMockRequest({ params: { projectId: PROJECT_ID }, body: { name: 'Renamed' } })
      const res = createMockResponse()
      const next = createMockNext()

      await updateProject(createMockAppConfig())(req, res, next)

      expect(syncStub.called).to.be.false
      expect(revokeStub.called).to.be.false
    })

    it('syncs also when the saved project carries no linked KB: one may have been linked meanwhile', async () => {
      stubNoTeamMemberships()
      const updated = makeProjectDoc({ visibility: 'org', linkedKnowledgeBaseId: null })
      sinon.stub(ProjectService, 'update').resolves(updated)
      const syncStub = sinon.stub(ProjectKnowledgeBaseService, 'syncMemberPermissions').resolves()
      const revokeStub = sinon.stub(ProjectKnowledgeBaseService, 'revokeOrgVisibility').resolves()

      const req = createMockRequest({ params: { projectId: PROJECT_ID }, body: { visibility: 'org' } })
      const res = createMockResponse()
      const next = createMockNext()

      await updateProject(createMockAppConfig())(req, res, next)

      expect(syncStub.calledOnce).to.be.true
      expect(revokeStub.called).to.be.false
      expect(res.status.calledWith(200)).to.be.true
    })

    it('forwards a service error to next without syncing or responding', async () => {
      stubNoTeamMemberships()
      const error = new ForbiddenError('Only the project owner can change sharing settings')
      sinon.stub(ProjectService, 'update').rejects(error)
      const syncStub = sinon.stub(ProjectKnowledgeBaseService, 'syncMemberPermissions').resolves()

      const req = createMockRequest({ params: { projectId: PROJECT_ID }, body: { visibility: 'org' } })
      const res = createMockResponse()
      const next = createMockNext()

      await updateProject(createMockAppConfig())(req, res, next)

      expect(next.calledOnceWith(error)).to.be.true
      expect(syncStub.called).to.be.false
      expect(res.status.called).to.be.false
    })

    it('does not save private visibility when the org-visibility revoke fails', async () => {
      stubNoTeamMemberships()
      const current = makeProjectDoc({ visibility: 'org', linkedKnowledgeBaseId: 'kb-1' })
      sinon.stub(ProjectService, 'assertAccess').resolves({ role: 'owner', project: current })
      const updateStub = sinon.stub(ProjectService, 'update')
      const error = new Error('KB service unavailable')
      sinon.stub(ProjectKnowledgeBaseService, 'revokeOrgVisibility').rejects(error)

      const req = createMockRequest({ params: { projectId: PROJECT_ID }, body: { visibility: 'private' } })
      const res = createMockResponse()
      const next = createMockNext()

      await updateProject(createMockAppConfig())(req, res, next)

      expect(updateStub.called).to.be.false
      expect(next.calledOnceWith(error)).to.be.true
      expect(res.status.called).to.be.false
    })

    it("keeps the files closed to the org, and says so, when the save fails after its access was taken", async () => {
      stubNoTeamMemberships()
      const current = makeProjectDoc({ visibility: 'org', linkedKnowledgeBaseId: 'kb-1' })
      sinon.stub(ProjectService, 'assertAccess').resolves({ role: 'owner', project: current })
      const updateStub = sinon.stub(ProjectService, 'update')
      const revokeStub = sinon.stub(ProjectKnowledgeBaseService, 'revokeOrgVisibility').resolves()
      // Another save may have made the project private by now: nothing here may open its files.
      const syncStub = sinon.stub(ProjectKnowledgeBaseService, 'syncMemberPermissions').resolves()

      for (const [failure, status, message] of [
        [new ConflictError('The project was changed. Reload it.'), 409, 'The project was changed. Reload it.'],
        [new Error('database gone'), 503, 'The sharing change could not be completed.'],
        // Theirs no more: they can't share it again, so they are not told to.
        [new NotFoundError('Project not found'), 404, ''],
      ] as const) {
        updateStub.rejects(failure)
        revokeStub.resetHistory()
        const next = createMockNext()
        await updateProject(createMockAppConfig())(
          createMockRequest({ params: { projectId: PROJECT_ID }, body: { visibility: 'private' } }),
          createMockResponse(),
          next,
        )
        const error = next.firstCall.args[0]
        expect(error).to.have.property('statusCode', status)
        expect(error.message).to.equal(
          message
            ? `${message} Your organization may not be able to open the project's files now. To set this right, limit the project to the people it's shared with, then share it with your organization again if they should open it.`
            : failure.message,
        )
        expect(revokeStub.calledOnce).to.be.true
      }
      expect(syncStub.getCalls().every((call) => call.args[3] === 'nothing')).to.be.true
    })

    it("leaves the org's access alone when a list was changed since it was read", async () => {
      stubNoTeamMemberships()
      const read = makeProjectDoc({ visibility: 'org', linkedKnowledgeBaseId: 'kb-1', tools: ['slack.send'] })
      const assertAccess = sinon.stub(ProjectService, 'assertAccess')
      assertAccess.onFirstCall().resolves({ role: 'owner', project: read })
      assertAccess.resolves({ role: 'owner', project: { ...read, tools: ['jira.search'] } })
      const updateStub = sinon.stub(ProjectService, 'update')
      const revokeStub = sinon.stub(ProjectKnowledgeBaseService, 'revokeOrgVisibility').resolves()
      const next = createMockNext()

      await updateProject(createMockAppConfig())(
        createMockRequest({ params: { projectId: PROJECT_ID }, body: { visibility: 'private', tools: ['slack.read'] } }),
        createMockResponse(),
        next,
      )

      expect(revokeStub.called).to.be.false
      expect(updateStub.called).to.be.false
      expect(next.firstCall.args[0]).to.be.instanceOf(ConflictError)
    })

    it('does not revoke org visibility on an archived project', async () => {
      stubNoTeamMemberships()
      const current = makeProjectDoc({
        visibility: 'org',
        linkedKnowledgeBaseId: 'kb-1',
        isArchived: true,
      })
      sinon.stub(ProjectService, 'assertAccess').resolves({ role: 'owner', project: current })
      const updateStub = sinon.stub(ProjectService, 'update')
      const revokeStub = sinon.stub(ProjectKnowledgeBaseService, 'revokeOrgVisibility').resolves()

      const req = createMockRequest({ params: { projectId: PROJECT_ID }, body: { visibility: 'private' } })
      const res = createMockResponse()
      const next = createMockNext()

      await updateProject(createMockAppConfig())(req, res, next)

      expect(revokeStub.called).to.be.false
      expect(updateStub.called).to.be.false
      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0]).to.be.instanceOf(ConflictError)
    })

    it('refuses a non-owner visibility change before touching the knowledge base', async () => {
      stubNoTeamMemberships()
      const current = makeProjectDoc({ visibility: 'org', linkedKnowledgeBaseId: 'kb-1' })
      sinon.stub(ProjectService, 'assertAccess').resolves({ role: 'editor', project: current })
      const updateStub = sinon.stub(ProjectService, 'update')
      const revokeStub = sinon.stub(ProjectKnowledgeBaseService, 'revokeOrgVisibility').resolves()

      const req = createMockRequest({ params: { projectId: PROJECT_ID }, body: { visibility: 'private' } })
      const res = createMockResponse()
      const next = createMockNext()

      await updateProject(createMockAppConfig())(req, res, next)

      expect(revokeStub.called).to.be.false
      expect(updateStub.called).to.be.false
      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0]).to.be.instanceOf(ForbiddenError)
    })

    it('passes the resolved caller team ids to both the update and the role computation', async () => {
      sinon
        .stub(AIServiceCommand.prototype, 'execute')
        .resolves({ statusCode: 200, data: { teams: [{ id: 'team-1' }] } } as any)
      const updated = makeProjectDoc()
      const updateStub = sinon.stub(ProjectService, 'update').resolves(updated)
      const roleStub = sinon.stub(ProjectService, 'computeRole').returns('editor')

      const req = createMockRequest({ params: { projectId: PROJECT_ID }, body: { name: 'Renamed' } })

      await updateProject(createMockAppConfig())(req, createMockResponse(), createMockNext())

      expect(updateStub.firstCall.args[4]).to.deep.equal(['team-1'])
      expect(roleStub.firstCall.args).to.deep.equal([updated, VALID_OID, VALID_OID2, ['team-1']])
    })
  })

  describe('deleteProject', () => {
    it('answers a repeated delete by the owner with success, touching nothing', async () => {
      sinon.stub(ProjectService, 'isDeletedByOwner').resolves(true)
      const assertAccessStub = sinon.stub(ProjectService, 'assertAccess')
      const deleteLinkedKbStub = sinon.stub(ProjectKnowledgeBaseService, 'deleteLinkedKb').resolves()
      const softDeleteStub = sinon.stub(ProjectService, 'softDelete').resolves()

      const req = createMockRequest({ params: { projectId: PROJECT_ID } })
      const res = createMockResponse()
      const next = createMockNext()

      await deleteProject(createMockAppConfig())(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.calledWith({ message: 'Project deleted successfully' })).to.be.true
      expect(assertAccessStub.called).to.be.false
      expect(deleteLinkedKbStub.called).to.be.false
      expect(softDeleteStub.called).to.be.false
      expect(next.called).to.be.false
    })

    it('answers success when another delete lands between the two lookups', async () => {
      const isDeletedStub = sinon.stub(ProjectService, 'isDeletedByOwner')
      isDeletedStub.onFirstCall().resolves(false)
      isDeletedStub.onSecondCall().resolves(true)
      sinon.stub(ProjectService, 'assertAccess').rejects(new NotFoundError('Project not found'))
      const deleteLinkedKbStub = sinon.stub(ProjectKnowledgeBaseService, 'deleteLinkedKb').resolves()
      const softDeleteStub = sinon.stub(ProjectService, 'softDelete').resolves()

      const req = createMockRequest({ params: { projectId: PROJECT_ID } })
      const res = createMockResponse()
      const next = createMockNext()

      await deleteProject(createMockAppConfig())(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(next.called).to.be.false
      expect(deleteLinkedKbStub.called).to.be.false
      expect(softDeleteStub.called).to.be.false
    })

    it('still answers 404 when the project is gone and was not deleted by the caller', async () => {
      sinon.stub(ProjectService, 'isDeletedByOwner').resolves(false)
      const error = new NotFoundError('Project not found')
      sinon.stub(ProjectService, 'assertAccess').rejects(error)

      const req = createMockRequest({ params: { projectId: PROJECT_ID } })
      const res = createMockResponse()
      const next = createMockNext()

      await deleteProject(createMockAppConfig())(req, res, next)

      expect(next.calledWith(error)).to.be.true
      expect(res.status.called).to.be.false
    })

    it('deletes the linked KB before soft-deleting and returns a success message', async () => {
      const project = makeProjectDoc({ linkedKnowledgeBaseId: 'kb-1' })
      sinon.stub(ProjectService, 'isDeletedByOwner').resolves(false)
      sinon.stub(ProjectService, 'assertAccess').resolves({ role: 'owner', project })
      const deleteLinkedKbStub = sinon.stub(ProjectKnowledgeBaseService, 'deleteLinkedKb').resolves()
      const softDeleteStub = sinon.stub(ProjectService, 'softDelete').resolves()

      const req = createMockRequest({ params: { projectId: PROJECT_ID } })
      const res = createMockResponse()
      const next = createMockNext()

      await deleteProject(createMockAppConfig())(req, res, next)

      expect(deleteLinkedKbStub.calledBefore(softDeleteStub)).to.be.true
      expect(deleteLinkedKbStub.firstCall.args[2]).to.equal(project)
      expect(softDeleteStub.calledWith(VALID_OID2, VALID_OID, PROJECT_ID)).to.be.true
      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.calledWith({ message: 'Project deleted successfully' })).to.be.true
    })

    it('forwards ForbiddenError when the caller is not the owner, without touching the KB or Mongo', async () => {
      const project = makeProjectDoc()
      sinon.stub(ProjectService, 'isDeletedByOwner').resolves(false)
      sinon.stub(ProjectService, 'assertAccess').resolves({ role: 'editor', project })
      const deleteLinkedKbStub = sinon.stub(ProjectKnowledgeBaseService, 'deleteLinkedKb').resolves()
      const softDeleteStub = sinon.stub(ProjectService, 'softDelete').resolves()

      const req = createMockRequest({ params: { projectId: PROJECT_ID } })
      const res = createMockResponse()
      const next = createMockNext()

      await deleteProject(createMockAppConfig())(req, res, next)

      expect(next.called).to.be.true
      expect(next.firstCall.args[0].message).to.include('Only the project owner')
      expect(deleteLinkedKbStub.called).to.be.false
      expect(softDeleteStub.called).to.be.false
    })

    it('propagates a KB deletion failure instead of soft-deleting anyway', async () => {
      const project = makeProjectDoc({ linkedKnowledgeBaseId: 'kb-1' })
      sinon.stub(ProjectService, 'isDeletedByOwner').resolves(false)
      sinon.stub(ProjectService, 'assertAccess').resolves({ role: 'owner', project })
      const error = new Error('connector service unavailable')
      sinon.stub(ProjectKnowledgeBaseService, 'deleteLinkedKb').rejects(error)
      const softDeleteStub = sinon.stub(ProjectService, 'softDelete').resolves()

      const req = createMockRequest({ params: { projectId: PROJECT_ID } })
      const res = createMockResponse()
      const next = createMockNext()

      await deleteProject(createMockAppConfig())(req, res, next)

      expect(next.calledWith(error)).to.be.true
      expect(softDeleteStub.called).to.be.false
    })
  })

  describe('archive / unarchive / pin / unpin', () => {
    it('archiveProject calls setArchived(true) and includes role', async () => {
      stubNoTeamMemberships()
      const project = makeProjectDoc({ isArchived: true })
      const stub = sinon.stub(ProjectService, 'setArchived').resolves(project)
      sinon.stub(ProjectService, 'computeRole').returns('owner')

      const req = createMockRequest({ params: { projectId: PROJECT_ID } })
      const res = createMockResponse()
      const next = createMockNext()

      await archiveProject(createMockAppConfig())(req, res, next)

      expect(stub.calledWith(VALID_OID2, VALID_OID, PROJECT_ID, true)).to.be.true
      const body = res.json.firstCall.args[0]
      expect(body.project).to.deep.include({ ...project.toObject(), role: 'owner' })
    })

    it('unarchiveProject calls setArchived(false)', async () => {
      stubNoTeamMemberships()
      const project = makeProjectDoc({ isArchived: false })
      const stub = sinon.stub(ProjectService, 'setArchived').resolves(project)

      const req = createMockRequest({ params: { projectId: PROJECT_ID } })
      const res = createMockResponse()
      const next = createMockNext()

      await unarchiveProject(createMockAppConfig())(req, res, next)

      expect(stub.calledWith(VALID_OID2, VALID_OID, PROJECT_ID, false)).to.be.true
    })

    it('pinProject calls setPinned(true)', async () => {
      stubNoTeamMemberships()
      const project = makeProjectDoc({ isPinned: true })
      const stub = sinon.stub(ProjectService, 'setPinned').resolves(project)

      const req = createMockRequest({ params: { projectId: PROJECT_ID } })
      const res = createMockResponse()
      const next = createMockNext()

      await pinProject(createMockAppConfig())(req, res, next)

      expect(stub.calledWith(VALID_OID2, VALID_OID, PROJECT_ID, true)).to.be.true
    })

    it('unpinProject calls setPinned(false)', async () => {
      stubNoTeamMemberships()
      const project = makeProjectDoc({ isPinned: false })
      const stub = sinon.stub(ProjectService, 'setPinned').resolves(project)

      const req = createMockRequest({ params: { projectId: PROJECT_ID } })
      const res = createMockResponse()
      const next = createMockNext()

      await unpinProject(createMockAppConfig())(req, res, next)

      expect(stub.calledWith(VALID_OID2, VALID_OID, PROJECT_ID, false)).to.be.true
    })

    const toggles = [
      { name: 'archiveProject', handler: archiveProject, method: 'setArchived' as const },
      { name: 'unarchiveProject', handler: unarchiveProject, method: 'setArchived' as const },
      { name: 'pinProject', handler: pinProject, method: 'setPinned' as const },
      { name: 'unpinProject', handler: unpinProject, method: 'setPinned' as const },
    ]

    for (const { name, handler, method } of toggles) {
      it(`${name} answers 200 with the caller's role computed from their team memberships`, async () => {
        sinon
          .stub(AIServiceCommand.prototype, 'execute')
          .resolves({ statusCode: 200, data: { teams: [{ id: 'team-1' }] } } as any)
        const project = makeProjectDoc()
        const serviceStub = sinon.stub(ProjectService, method).resolves(project)
        const roleStub = sinon.stub(ProjectService, 'computeRole').returns('editor')

        const req = createMockRequest({ params: { projectId: PROJECT_ID } })
        const res = createMockResponse()
        const next = createMockNext()

        await handler(createMockAppConfig())(req, res, next)

        expect(next.called).to.be.false
        expect(serviceStub.firstCall.args[4]).to.deep.equal(['team-1'])
        expect(roleStub.firstCall.args[3]).to.deep.equal(['team-1'])
        expect(res.status.calledOnceWith(200)).to.be.true
        expect(res.json.firstCall.args[0].project.role).to.equal('editor')
      })

      it(`${name} forwards a viewer's ForbiddenError to next without responding`, async () => {
        stubNoTeamMemberships()
        const error = new ForbiddenError('This action needs the editor role on the project')
        sinon.stub(ProjectService, method).rejects(error)
        const roleStub = sinon.stub(ProjectService, 'computeRole')

        const req = createMockRequest({ params: { projectId: PROJECT_ID } })
        const res = createMockResponse()
        const next = createMockNext()

        await handler(createMockAppConfig())(req, res, next)

        expect(next.calledOnceWith(error)).to.be.true
        expect(roleStub.called).to.be.false
        expect(res.status.called).to.be.false
      })
    }
  })

  describe('getProjectConversations', () => {
    function makeFindChain(result: any[]) {
      return {
        sort: sinon.stub().returnsThis(),
        skip: sinon.stub().returnsThis(),
        limit: sinon.stub().returnsThis(),
        select: sinon.stub().returnsThis(),
        lean: sinon.stub().returnsThis(),
        exec: sinon.stub().resolves(result),
      }
    }

    it("drops owner-only fields from other members' conversations", async () => {
      stubNoTeamMemberships()
      sinon.stub(ProjectService, 'assertAccess').resolves({ role: 'viewer', project: makeProjectDoc() })
      const ownerOnly = { conversationErrors: [{ message: 'f', stack: 'at y', requestedBy: VALID_OID }], failReason: 'f', compactedSummary: 's' }
      sinon.stub(ChatSession, 'find').returns(makeFindChain([
        { _id: 'mine', userId: VALID_OID, ...ownerOnly },
        { _id: 'theirs', userId: VALID_OID2, title: 't', ...ownerOnly },
      ]) as any)
      sinon.stub(ChatSession, 'countDocuments').resolves(2)

      const req = createMockRequest({ params: { projectId: PROJECT_ID }, query: { page: 1, limit: 20 } })
      setConversationContext(req, { caller: { userId: VALID_OID, orgId: VALID_OID2, teamIds: [] }, listFilter: { $and: [] } })
      const res = createMockResponse()
      await getProjectConversations(createMockAppConfig())(req, res, createMockNext())

      const [mine, theirs] = res.json.firstCall.args[0].conversations
      expect(mine).to.include.keys('conversationErrors', 'failReason', 'compactedSummary')
      expect(theirs).to.deep.equal({ _id: 'theirs', userId: VALID_OID2, title: 't' })
    })

    it('asserts at least viewer access before querying sessions', async () => {
      stubNoTeamMemberships()
      const assertAccessStub = sinon
        .stub(ProjectService, 'assertAccess')
        .resolves({ role: 'viewer', project: makeProjectDoc() })
      sinon.stub(ChatSession, 'find').returns(makeFindChain([]) as any)
      sinon.stub(ChatSession, 'countDocuments').resolves(0)

      const req = createMockRequest({ params: { projectId: PROJECT_ID }, query: { page: 1, limit: 20 } })
      setConversationContext(req, { caller: { userId: VALID_OID, orgId: VALID_OID2, teamIds: [] }, listFilter: { $and: [] } })
      const res = createMockResponse()
      const next = createMockNext()

      await getProjectConversations(createMockAppConfig())(req, res, next)

      expect(assertAccessStub.calledWith(VALID_OID2, VALID_OID, PROJECT_ID, 'viewer')).to.be.true
      expect(res.status.calledWith(200)).to.be.true
      const body = res.json.firstCall.args[0]
      expect(body.conversations).to.deep.equal([])
      expect(body.pagination).to.deep.equal({ page: 1, limit: 20, totalCount: 0, totalPages: 0 })
    })

    it('leaves archived chats out, so one archived from the project rail does not come back when the rail reloads', async () => {
      stubNoTeamMemberships()
      sinon.stub(ProjectService, 'assertAccess').resolves({ role: 'viewer', project: makeProjectDoc() })
      const findStub = sinon.stub(ChatSession, 'find').returns(makeFindChain([]) as any)
      sinon.stub(ChatSession, 'countDocuments').resolves(0)

      const req = createMockRequest({ params: { projectId: PROJECT_ID }, query: { page: 1, limit: 20 } })
      setConversationContext(req, { caller: { userId: VALID_OID, orgId: VALID_OID2, teamIds: [] }, listFilter: { $and: [] } })
      await getProjectConversations(createMockAppConfig())(req, createMockResponse(), createMockNext())

      const members = (findStub.firstCall.args[0] as any).$and as Array<Record<string, unknown>>
      expect(members.filter((member) => member.isArchived === false)).to.have.length(1)
    })

    it('ANDs the guard\'s list filter with the project id instead of building its own access predicate', async () => {
      stubNoTeamMemberships()
      sinon.stub(ProjectService, 'assertAccess').resolves({ role: 'viewer', project: makeProjectDoc() })
      const findStub = sinon.stub(ChatSession, 'find').returns(makeFindChain([]) as any)
      const countStub = sinon.stub(ChatSession, 'countDocuments').resolves(0)
      const listFilter = { $and: [{ marker: 'from-guard' }] }

      const req = createMockRequest({ params: { projectId: PROJECT_ID }, query: { page: 1, limit: 20 } })
      setConversationContext(req, { caller: { userId: VALID_OID, orgId: VALID_OID2, teamIds: [] }, listFilter })
      await getProjectConversations(createMockAppConfig())(req, createMockResponse(), createMockNext())

      const filter = findStub.firstCall.args[0] as any
      expect(Object.keys(filter)).to.deep.equal(['$and'])
      expect(filter.$and[0]).to.deep.equal({ $and: [listFilter, { isTemporary: { $ne: true } }] })
      const scoped = (filter.$and as Array<Record<string, any>>).find((member) => member.projectId)
      expect(scoped?.projectId.toString()).to.equal(PROJECT_ID)
      expect(countStub.firstCall.args[0]).to.equal(filter)
    })

    it('lists one section of the sidebar when asked, and both when not', async () => {
      stubNoTeamMemberships()
      sinon.stub(ProjectService, 'assertAccess').resolves({ role: 'viewer', project: makeProjectDoc() })
      const findStub = sinon.stub(ChatSession, 'find').callsFake(() => makeFindChain([]) as any)
      sinon.stub(ChatSession, 'countDocuments').resolves(0)
      const run = async (query: Record<string, unknown>) => {
        const req = createMockRequest({ params: { projectId: PROJECT_ID }, query: { page: 1, limit: 20, ...query } })
        const caller = { userId: VALID_OID, orgId: VALID_OID2 }
        setConversationContext(req, { caller: { ...caller, teamIds: [] }, ...editionListContext(caller) })
        await getProjectConversations(createMockAppConfig())(req, createMockResponse(), createMockNext())
        return JSON.stringify(findStub.lastCall.args[0])
      }
      const own = `{"userId":"${VALID_OID}","isShared":{"$ne":true},"projectVisibility":{"$ne":"project"}}`
      // The shared section is one branch per way a chat is someone else's to read: shared, readable by the project, or
      // someone else's chat with share rows.
      const shared = `{"sharedWith.0":{"$type":"object"},"userId":{"$ne":"${VALID_OID}"}}`

      const ownFilter = await run({ section: 'own' })
      expect(ownFilter).to.include(own)
      expect(ownFilter).to.not.include(shared)
      const sharedFilter = await run({ section: 'shared' })
      for (const clause of ['{"isShared":true}', '{"projectVisibility":"project"}', shared]) expect(sharedFilter).to.include(clause)
      expect(sharedFilter).to.not.include(own)
      const both = await run({})
      expect(both).to.not.include(own)
      expect(both).to.not.include(shared)
      expect(findStub.callCount).to.equal(3)
    })

    it('fails closed when the list guard is not mounted', async () => {
      stubNoTeamMemberships()
      sinon.stub(ProjectService, 'assertAccess').resolves({ role: 'viewer', project: makeProjectDoc() })
      const find = sinon.stub(ChatSession, 'find')

      const req = createMockRequest({ params: { projectId: PROJECT_ID }, query: { page: 1, limit: 20 } })
      const next = createMockNext()
      await getProjectConversations(createMockAppConfig())(req, createMockResponse(), next)

      expect(next.firstCall.args[0]).to.be.instanceOf(Error)
      expect(find.called).to.equal(false)
    })

    it('rejects with the access error when the caller has no access', async () => {
      stubNoTeamMemberships()
      const error = new Error('Project not found')
      sinon.stub(ProjectService, 'assertAccess').rejects(error)

      const req = createMockRequest({ params: { projectId: PROJECT_ID }, query: { page: 1, limit: 20 } })
      setConversationContext(req, { caller: { userId: VALID_OID, orgId: VALID_OID2, teamIds: [] }, listFilter: { $and: [] } })
      const res = createMockResponse()
      const next = createMockNext()

      await getProjectConversations(createMockAppConfig())(req, res, next)

      expect(next.calledWith(error)).to.be.true
    })
  })

  describe('listProjectMembers', () => {
    it('returns the member list', async () => {
      stubNoTeamMemberships()
      const members = [{ principalType: 'user', principalId: VALID_OID, role: 'viewer' }]
      sinon.stub(ProjectService, 'listMembers').resolves(members as any)

      const req = createMockRequest({ params: { projectId: PROJECT_ID } })
      const res = createMockResponse()
      const next = createMockNext()

      await listProjectMembers(createMockAppConfig())(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.calledWith({ members })).to.be.true
    })

    it('looks the members up as the caller, including their team memberships', async () => {
      sinon
        .stub(AIServiceCommand.prototype, 'execute')
        .resolves({ statusCode: 200, data: { teams: [{ id: 'team-1' }] } } as any)
      const listStub = sinon.stub(ProjectService, 'listMembers').resolves([])

      const req = createMockRequest({ params: { projectId: PROJECT_ID } })

      await listProjectMembers(createMockAppConfig())(req, createMockResponse(), createMockNext())

      expect(listStub.firstCall.args).to.deep.equal([VALID_OID2, VALID_OID, PROJECT_ID, ['team-1']])
    })

    it('forwards NotFoundError for a caller who cannot see the project, without responding', async () => {
      stubNoTeamMemberships()
      const error = new NotFoundError('Project not found')
      sinon.stub(ProjectService, 'listMembers').rejects(error)

      const req = createMockRequest({ params: { projectId: PROJECT_ID } })
      const res = createMockResponse()
      const next = createMockNext()

      await listProjectMembers(createMockAppConfig())(req, res, next)

      expect(next.calledOnceWith(error)).to.be.true
      expect(res.status.called).to.be.false
    })
  })

  describe('upsertProjectMembers', () => {
    it('rejects when a user member is not a live user of the org', async () => {
      sinon.stub(ProjectService, 'findExistingUserIds').resolves(new Set())

      const handler = upsertProjectMembers(createMockAppConfig())
      const req = createMockRequest({
        params: { projectId: PROJECT_ID },
        body: { members: [{ principalId: VALID_OID2, role: 'viewer' }] },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0].message).to.include('User not found')
    })

    it('rejects when a team member does not exist in the graph', async () => {
      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode: 404, data: null } as any)

      const handler = upsertProjectMembers(createMockAppConfig())
      const req = createMockRequest({
        params: { projectId: PROJECT_ID },
        body: { members: [{ principalId: VALID_OID2, principalType: 'team', role: 'viewer' }] },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0].message).to.include('Team not found')
    })

    it('upserts a validated user member and returns the updated member list', async () => {
      stubExistingUsers(VALID_OID2)
      const updated = makeProjectDoc({
        members: [{ principalType: 'user', principalId: new mongoose.Types.ObjectId(VALID_OID2), role: 'viewer' }],
      })
      const upsertStub = sinon.stub(ProjectService, 'upsertMembers').resolves(updated)

      const handler = upsertProjectMembers(createMockAppConfig())
      const members = [{ principalId: VALID_OID2, role: 'viewer' as const }]
      const req = createMockRequest({
        params: { projectId: PROJECT_ID },
        body: { members },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(upsertStub.calledWith(VALID_OID2, VALID_OID, PROJECT_ID, members)).to.be.true
      // Noted by the service once the caller may write and before it is stored: the files follow only after.
      expect(markStub.called).to.be.false
      await upsertStub.firstCall.args[4]!([])
      expect(markStub.calledOnceWith(PROJECT_ID)).to.be.true
      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0].members).to.deep.equal(updated.members)
    })

    it('upserts a team member whose id is a graph UUID, not an ObjectId', async () => {
      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode: 200, data: {} } as any)
      const lookupStub = sinon.stub(ProjectService, 'findExistingUserIds').resolves(new Set())
      sinon.stub(ProjectService, 'withMemberNames').callsFake(async (_org, members) => members as any)
      const updated = makeProjectDoc({
        members: [{ principalType: 'team', principalId: 'a3e8fa11-team', role: 'editor' }],
      })
      const upsertStub = sinon.stub(ProjectService, 'upsertMembers').resolves(updated)

      const handler = upsertProjectMembers(createMockAppConfig())
      const members = [{ principalId: 'a3e8fa11-team', principalType: 'team' as const, role: 'editor' as const }]
      const req = createMockRequest({
        params: { projectId: PROJECT_ID },
        body: { members },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(lookupStub.firstCall.args[1]).to.deep.equal([])
      expect(upsertStub.calledWith(VALID_OID2, VALID_OID, PROJECT_ID, members)).to.be.true
      expect(res.status.calledWith(200)).to.be.true
    })

    it('syncs KB permissions when the project has a linked KB', async () => {
      stubExistingUsers(VALID_OID2)
      const updated = makeProjectDoc({
        linkedKnowledgeBaseId: 'kb-1',
        members: [{ principalType: 'user', principalId: new mongoose.Types.ObjectId(VALID_OID2), role: 'viewer' }],
      })
      sinon.stub(ProjectService, 'upsertMembers').resolves(updated)
      const syncStub = sinon.stub(ProjectKnowledgeBaseService, 'syncMemberPermissions').resolves()

      const handler = upsertProjectMembers(createMockAppConfig())
      const req = createMockRequest({
        params: { projectId: PROJECT_ID },
        body: { members: [{ principalId: VALID_OID2, role: 'viewer' as const }] },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(syncStub.calledWith(sinon.match.any, sinon.match.any, updated)).to.be.true
      expect(res.status.calledWith(200)).to.be.true
    })

    it('syncs also when the saved project carries no linked KB: one may have been linked meanwhile', async () => {
      stubExistingUsers(VALID_OID2)
      const updated = makeProjectDoc({
        members: [{ principalType: 'user', principalId: new mongoose.Types.ObjectId(VALID_OID2), role: 'viewer' }],
      })
      sinon.stub(ProjectService, 'upsertMembers').resolves(updated)
      const syncStub = sinon.stub(ProjectKnowledgeBaseService, 'syncMemberPermissions').resolves()

      const handler = upsertProjectMembers(createMockAppConfig())
      const req = createMockRequest({
        params: { projectId: PROJECT_ID },
        body: { members: [{ principalId: VALID_OID2, role: 'viewer' as const }] },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(syncStub.calledOnce).to.be.true
    })

    it('forwards ForbiddenError from the service (non-owner caller) to next', async () => {
      stubExistingUsers(VALID_OID, VALID_OID2)
      const error = new Error('Only the project owner can manage members')
      sinon.stub(ProjectService, 'upsertMembers').rejects(error)

      const handler = upsertProjectMembers(createMockAppConfig())
      const req = createMockRequest({
        params: { projectId: PROJECT_ID },
        body: { members: [{ principalId: VALID_OID2, role: 'viewer' }] },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledWith(error)).to.be.true
    })

    it('checks users in the org without calling the IAM API with the caller token', async () => {
      const lookupStub = stubExistingUsers(VALID_OID2)
      sinon.stub(ProjectService, 'upsertMembers').resolves(makeProjectDoc())
      const req = createMockRequest({
        params: { projectId: PROJECT_ID },
        body: { members: [{ principalId: VALID_OID2, role: 'viewer' }] },
      })

      await upsertProjectMembers(createMockAppConfig())(req, createMockResponse(), createMockNext())

      expect(lookupStub.calledOnceWith(VALID_OID2, [VALID_OID2])).to.be.true
    })

    it('passes an unreachable team service on as itself, not as "Team not found", without upserting', async () => {
      const refused = Object.assign(new TypeError('fetch failed'), { cause: Object.assign(new Error('connect ECONNREFUSED'), { code: 'ECONNREFUSED' }) })
      sinon.stub(AIServiceCommand.prototype, 'execute').rejects(refused)
      const upsertStub = sinon.stub(ProjectService, 'upsertMembers')

      const req = createMockRequest({
        params: { projectId: PROJECT_ID },
        body: { members: [{ principalId: VALID_OID2, principalType: 'team', role: 'viewer' }] },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await upsertProjectMembers(createMockAppConfig())(req, res, next)

      // the error middleware maps it to a 503 `unavailable`
      const forwarded = next.firstCall.args[0]
      expect(forwarded).to.equal(refused)
      expect(classifyError(forwarded)).to.equal('unavailable')
      expect(upsertStub.called).to.be.false
    })

    const teamCheck = async (answer: () => Promise<unknown>) => {
      sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(answer as any)
      const upsertStub = sinon.stub(ProjectService, 'upsertMembers')
      const req = createMockRequest({
        params: { projectId: PROJECT_ID },
        body: { members: [{ principalId: VALID_OID2, principalType: 'team', role: 'viewer' }] },
      })
      const next = createMockNext()
      await upsertProjectMembers(createMockAppConfig())(req, createMockResponse(), next)
      expect(upsertStub.called).to.be.false
      return next.firstCall.args[0]
    }

    it('relays a 403 from the team service (a token without team:read) in its words, not "Team not found"', async () => {
      const forwarded = await teamCheck(async () => ({
        statusCode: 403,
        data: { detail: 'Insufficient scope. Required: team:read' },
      }))
      expect(forwarded).to.be.instanceOf(ForbiddenError)
      expect(forwarded.statusCode).to.equal(403)
      expect(forwarded.message).to.equal('Insufficient scope. Required: team:read')
    })

    it("relays a proxy's 401 with no JSON body as a 401, not \"Team not found\"", async () => {
      // A non-JSON error body reaches the command's caller as no data and the status text.
      const forwarded = await teamCheck(async () => ({ statusCode: 401, data: null, msg: 'Unauthorized' }))
      expect(forwarded.statusCode).to.equal(401)
      expect(forwarded.message).to.not.include('Team not found')
    })

    it('relays a 429 from the team service with its Retry-After', async () => {
      const forwarded = await teamCheck(async () => ({
        statusCode: 429,
        data: { detail: 'Too many requests' },
        headers: { 'retry-after': '3' },
      }))
      expect(forwarded.statusCode).to.equal(429)
      expect(forwarded.metadata?.retryAfter).to.equal('3')
    })

    it("relays a 400 from the team service in the service's words", async () => {
      const forwarded = await teamCheck(async () => ({ statusCode: 400, data: { detail: 'Invalid team id.' } }))
      expect(forwarded).to.be.instanceOf(BadRequestError)
      expect(forwarded.message).to.equal('Invalid team id.')
    })

    it('does not take a 2xx other than 200 (no team in the answer) as "the team exists"', async () => {
      const forwarded = await teamCheck(async () => ({ statusCode: 204, data: null }))
      expect(forwarded).to.be.instanceOf(Error)
      expect(forwarded.message).to.not.include('Team not found')
    })

    it('keeps "Team not found" (400) for a 404 with no JSON body', async () => {
      const forwarded = await teamCheck(async () => ({ statusCode: 404, data: null, msg: 'Not Found' }))
      expect(forwarded).to.be.instanceOf(BadRequestError)
      expect(forwarded.message).to.equal(`Team not found: ${VALID_OID2}`)
    })

    it('answers a team service 5xx as the outage it is (upstream_5xx), not "Team not found"', async () => {
      const forwarded = await teamCheck(async () => ({ statusCode: 500, data: { detail: 'graph down' } }))
      // mapped like every upstream 5xx: a 502, classed by its { status } cause
      expect(forwarded.statusCode).to.equal(502)
      expect(classifyError(forwarded)).to.equal('upstream_5xx')
      expect(forwarded.message).to.not.include('Team not found')
    })

    it('answers a non-JSON body (a proxy error page) as 502, never 500, without quoting it', async () => {
      const forwarded = await teamCheck(async () => {
        throw new SyntaxError('Unexpected token \'<\', "<html><h1>502 Bad Gateway" is not valid JSON')
      })
      expect(forwarded.statusCode).to.equal(502)
      expect(classifyError(forwarded)).to.equal('upstream_5xx')
      expect(JSON.stringify({ message: forwarded.message, cause: forwarded.cause })).to.not.include('<html>')
    })

    it('upserts nobody when one member of a mixed batch fails validation', async () => {
      stubExistingUsers(VALID_OID, VALID_OID2)
      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode: 404, data: null } as any)
      const upsertStub = sinon.stub(ProjectService, 'upsertMembers')

      const req = createMockRequest({
        params: { projectId: PROJECT_ID },
        body: {
          members: [
            { principalId: VALID_OID, role: 'editor' },
            { principalId: VALID_OID2, principalType: 'team', role: 'viewer' },
          ],
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await upsertProjectMembers(createMockAppConfig())(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0].message).to.equal(`Team not found: ${VALID_OID2}`)
      expect(upsertStub.called).to.be.false
      expect(res.status.called).to.be.false
    })

    it('reports a failed KB permission sync instead of answering 200', async () => {
      stubExistingUsers(VALID_OID, VALID_OID2)
      sinon.stub(ProjectService, 'upsertMembers').resolves(makeProjectDoc({ linkedKnowledgeBaseId: 'kb-1' }))
      const error = new Error('KB service unavailable')
      sinon.stub(ProjectKnowledgeBaseService, 'syncMemberPermissions').rejects(error)

      const req = createMockRequest({
        params: { projectId: PROJECT_ID },
        body: { members: [{ principalId: VALID_OID2, role: 'viewer' }] },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await upsertProjectMembers(createMockAppConfig())(req, res, next)

      expect(next.calledOnceWith(error)).to.be.true
      expect(res.status.called).to.be.false
    })
  })

  describe('removeProjectMember', () => {
    /** Stubs the service, running the controller's pre-save hook the way the service does when a row matched. */
    function stubRemoveMember(project: any, removed: boolean): sinon.SinonStub {
      return sinon.stub(ProjectService, 'removeMember').callsFake(async (...args: any[]) => {
        const beforeSave = args[6] as ((p: any) => Promise<void>) | undefined
        if (removed) await beforeSave?.(project)
        return { project, removed }
      })
    }

    it('removes a user member by default and returns the updated member list', async () => {
      const updated = makeProjectDoc({ members: [] })
      const removeMemberStub = stubRemoveMember(updated, true)

      stubNoTeamMemberships()
      const req = createMockRequest({ params: { projectId: PROJECT_ID, memberUserId: VALID_OID2 } })
      const res = createMockResponse()
      const next = createMockNext()

      await removeProjectMember(createMockAppConfig())(req, res, next)

      expect(removeMemberStub.calledWith(VALID_OID2, VALID_OID, PROJECT_ID, VALID_OID2, 'user', [])).to.be.true
      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0]).to.deep.equal({ members: [], removed: true })
    })

    it('skips the KB revoke and reports removed=false when nobody matched', async () => {
      stubNoTeamMemberships()
      stubRemoveMember(makeProjectDoc({ userId: VALID_OID, linkedKnowledgeBaseId: 'kb-1' }), false)
      const revokeStub = sinon.stub(ProjectKnowledgeBaseService, 'revokePrincipalPermission').resolves()
      const closeStub = sinon.stub(ProjectKnowledgeBaseService, 'closeToRemovedMember').resolves()
      const req = createMockRequest({ params: { projectId: PROJECT_ID, memberUserId: VALID_OID2 } })
      const res = createMockResponse()

      await removeProjectMember(createMockAppConfig())(req, res, createMockNext())

      expect(revokeStub.called).to.be.false
      // A repeat by the owner finishes what an earlier removal left.
      expect(closeStub.calledOnce).to.be.true
      expect(closeStub.firstCall.args.slice(3)).to.deep.equal([VALID_OID, VALID_OID2, 'user'])
      expect(res.json.firstCall.args[0].removed).to.equal(false)
    })

    it('removes a team member when principalType=team is passed as a query param', async () => {
      const updated = makeProjectDoc({ members: [] })
      const removeMemberStub = stubRemoveMember(updated, true)

      stubNoTeamMemberships()
      const req = createMockRequest({
        params: { projectId: PROJECT_ID, memberUserId: VALID_OID2 },
        query: { principalType: 'team' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await removeProjectMember(createMockAppConfig())(req, res, next)

      expect(removeMemberStub.calledWith(VALID_OID2, VALID_OID, PROJECT_ID, VALID_OID2, 'team', [])).to.be.true
    })

    it('revokes the KB permission when the project has a linked KB', async () => {
      const updated = makeProjectDoc({ members: [], linkedKnowledgeBaseId: 'kb-1' })
      stubRemoveMember(updated, true)
      const revokeStub = sinon.stub(ProjectKnowledgeBaseService, 'revokePrincipalPermission').resolves()
      const closeStub = sinon.stub(ProjectKnowledgeBaseService, 'closeToRemovedMember').resolves()

      stubNoTeamMemberships()
      const req = createMockRequest({
        params: { projectId: PROJECT_ID, memberUserId: VALID_OID2 },
        query: { principalType: 'team' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await removeProjectMember(createMockAppConfig())(req, res, next)

      expect(
        revokeStub.calledWith(sinon.match.any, sinon.match.any, updated, VALID_OID2, 'team'),
      ).to.be.true
      expect(closeStub.calledOnceWith(sinon.match.any, sinon.match.any, updated, VALID_OID)).to.be.true
      expect(closeStub.calledAfter(revokeStub)).to.be.true
      expect(res.status.calledWith(200)).to.be.true
    })

    it('answers the error when the access could not be closed after the removal was saved', async () => {
      stubNoTeamMemberships()
      stubRemoveMember(makeProjectDoc({ linkedKnowledgeBaseId: 'kb-1' }), true)
      sinon.stub(ProjectKnowledgeBaseService, 'revokePrincipalPermission').resolves()
      const error = new Error('KB service unavailable')
      sinon.stub(ProjectKnowledgeBaseService, 'closeToRemovedMember').rejects(error)
      const res = createMockResponse()
      const next = createMockNext()

      await removeProjectMember(createMockAppConfig())(
        createMockRequest({ params: { projectId: PROJECT_ID, memberUserId: VALID_OID2 } }),
        res,
        next,
      )

      expect(next.calledOnceWith(error)).to.be.true
      expect(res.status.called).to.be.false
    })

    it('touches no access when somebody who is not the owner was not a member', async () => {
      stubNoTeamMemberships()
      stubRemoveMember(makeProjectDoc({ userId: VALID_OID2, linkedKnowledgeBaseId: 'kb-1' }), false)
      const closeStub = sinon.stub(ProjectKnowledgeBaseService, 'closeToRemovedMember').resolves()

      await removeProjectMember(createMockAppConfig())(
        createMockRequest({ params: { projectId: PROJECT_ID, memberUserId: VALID_OID }, query: { principalType: 'team' } }),
        createMockResponse(),
        createMockNext(),
      )

      expect(closeStub.called).to.be.false
    })

    it('closes the files again for somebody who left and repeats it, though they are no member any more', async () => {
      stubNoTeamMemberships()
      stubRemoveMember(makeProjectDoc({ userId: VALID_OID2, visibility: 'org', linkedKnowledgeBaseId: 'kb-1' }), false)
      const closeStub = sinon.stub(ProjectKnowledgeBaseService, 'closeToRemovedMember')
      const error = new Error('KB service unavailable')
      closeStub.onFirstCall().rejects(error)
      closeStub.resolves()
      const leave = async () => {
        const [res, next] = [createMockResponse(), createMockNext()]
        await removeProjectMember(createMockAppConfig())(
          createMockRequest({ params: { projectId: PROJECT_ID, memberUserId: VALID_OID } }), res, next,
        )
        return { res, next }
      }

      expect((await leave()).next.calledOnceWith(error)).to.be.true
      expect((await leave()).res.status.calledWith(200)).to.be.true
      expect(closeStub.calledTwice).to.be.true
      expect(closeStub.lastCall.args.slice(3)).to.deep.equal([VALID_OID, VALID_OID, 'user'])
    })

    describe('when the removal is refused after the files were closed', () => {
      const refused = new Error('changed meanwhile')
      const remove = async (ownerId: string, memberUserId: string, revoke: () => Promise<void>) => {
        stubNoTeamMemberships()
        const matched = makeProjectDoc({ userId: ownerId, linkedKnowledgeBaseId: 'kb-1' })
        sinon.stub(ProjectKnowledgeBaseService, 'revokePrincipalPermission').callsFake(revoke)
        sinon.stub(ProjectService, 'removeMember').callsFake((async (...args: any[]) => {
          await args[6](matched)
          throw refused
        }) as any)
        const syncStub = sinon.stub(ProjectKnowledgeBaseService, 'syncMemberPermissions').resolves()
        const next = createMockNext()
        await removeProjectMember(createMockAppConfig())(
          createMockRequest({ params: { projectId: PROJECT_ID, memberUserId } }), createMockResponse(), next,
        )
        return { next, syncStub }
      }

      it('opens nothing again, since another removal may have finished meanwhile', async () => {
        const { next, syncStub } = await remove(VALID_OID, VALID_OID2, async () => {})
        expect(next.calledOnceWith(refused)).to.be.true
        expect(syncStub.called).to.be.false
      })

      it('changes nothing when the files were not closed', async () => {
        const down = new Error('down')
        const { next, syncStub } = await remove(VALID_OID, VALID_OID2, () => Promise.reject(down))
        expect(next.calledOnceWith(down)).to.be.true
        expect(syncStub.called).to.be.false
      })
    })

    it('answers 200 without a KB call when the project has no linked KB', async () => {
      stubRemoveMember(makeProjectDoc({ members: [] }), true)

      const aiStub = stubNoTeamMemberships()
      const req = createMockRequest({ params: { projectId: PROJECT_ID, memberUserId: VALID_OID2 } })
      const res = createMockResponse()

      await removeProjectMember(createMockAppConfig())(req, res, createMockNext())

      expect(res.status.calledWith(200)).to.be.true
      // Only the team lookup reached the connector service.
      expect(aiStub.callCount).to.equal(1)
    })

    it('forwards ForbiddenError (non-owner) to next', async () => {
      const error = new Error('Only the project owner can manage members')
      sinon.stub(ProjectService, 'removeMember').rejects(error)

      stubNoTeamMemberships()
      const req = createMockRequest({ params: { projectId: PROJECT_ID, memberUserId: VALID_OID2 } })
      const res = createMockResponse()
      const next = createMockNext()

      await removeProjectMember(createMockAppConfig())(req, res, next)

      expect(next.calledWith(error)).to.be.true
    })

    it('revokes before the removal is saved, so a failed revoke leaves the member in place', async () => {
      stubRemoveMember(makeProjectDoc({ linkedKnowledgeBaseId: 'kb-1' }), true)
      const error = new Error('KB service unavailable')
      sinon.stub(ProjectKnowledgeBaseService, 'revokePrincipalPermission').rejects(error)

      stubNoTeamMemberships()
      const req = createMockRequest({ params: { projectId: PROJECT_ID, memberUserId: VALID_OID2 } })
      const res = createMockResponse()
      const next = createMockNext()

      await removeProjectMember(createMockAppConfig())(req, res, next)

      expect(next.calledOnceWith(error)).to.be.true
      expect(res.status.called).to.be.false
    })
  })

  describe('ensureProjectKnowledgeBase', () => {
    it('asserts editor access and returns the linked KB id', async () => {
      stubNoTeamMemberships()
      const project = makeProjectDoc()
      sinon.stub(ProjectService, 'assertAccess').resolves({ role: 'editor', project })
      const ensureStub = sinon
        .stub(ProjectKnowledgeBaseService, 'ensureLinkedKb')
        .resolves('kb-42')

      const req = createMockRequest({ params: { projectId: PROJECT_ID } })
      const res = createMockResponse()
      const next = createMockNext()

      await ensureProjectKnowledgeBase(createMockAppConfig())(req, res, next)

      expect(ensureStub.calledWith(sinon.match.any, sinon.match.any, VALID_OID2, PROJECT_ID)).to.be.true
      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.calledWith({ kbId: 'kb-42' })).to.be.true
    })

    it('forwards NotFoundError from assertAccess (viewer-only caller) to next', async () => {
      stubNoTeamMemberships()
      const error = new Error('Project not found')
      sinon.stub(ProjectService, 'assertAccess').rejects(error)
      const ensureStub = sinon.stub(ProjectKnowledgeBaseService, 'ensureLinkedKb').resolves('kb-42')

      const req = createMockRequest({ params: { projectId: PROJECT_ID } })
      const res = createMockResponse()
      const next = createMockNext()

      await ensureProjectKnowledgeBase(createMockAppConfig())(req, res, next)

      expect(next.calledWith(error)).to.be.true
      expect(ensureStub.called).to.be.false
    })

    it('grants editor access through a team membership', async () => {
      sinon
        .stub(AIServiceCommand.prototype, 'execute')
        .resolves({ statusCode: 200, data: { teams: [{ id: 'team-1' }] } } as any)
      const assertAccessStub = sinon
        .stub(ProjectService, 'assertAccess')
        .resolves({ role: 'editor', project: makeProjectDoc() })
      sinon.stub(ProjectKnowledgeBaseService, 'ensureLinkedKb').resolves('kb-42')

      const req = createMockRequest({ params: { projectId: PROJECT_ID } })

      await ensureProjectKnowledgeBase(createMockAppConfig())(req, createMockResponse(), createMockNext())

      expect(assertAccessStub.firstCall.args).to.deep.equal([VALID_OID2, VALID_OID, PROJECT_ID, 'editor', ['team-1']])
    })

    for (const [failures, ok] of [[2, true], [3, false]] as const) {
      it(`checks access and tries again when the sharing changed meanwhile, ${String(failures)} times`, async () => {
        stubNoTeamMemberships()
        const project = makeProjectDoc()
        const access = sinon.stub(ProjectService, 'assertAccess').resolves({ role: 'editor', project })
        const ensure = sinon.stub(ProjectKnowledgeBaseService, 'ensureLinkedKb').resolves('kb-42')
        for (let i = 0; i < failures; i++) ensure.onCall(i).rejects(new ProjectSharingChangedError())
        const res = createMockResponse()
        const next = createMockNext()

        await ensureProjectKnowledgeBase(createMockAppConfig())(
          createMockRequest({ params: { projectId: PROJECT_ID } }),
          res,
          next,
        )

        expect(ensure.callCount).to.equal(3)
        expect(access.callCount).to.equal(3)
        expect(ensure.lastCall.args[5]).to.equal(project)
        expect(res.status.called).to.equal(ok)
        expect(next.called).to.equal(!ok)
      })
    }

    it('forwards a KB creation failure to next without responding', async () => {
      stubNoTeamMemberships()
      sinon.stub(ProjectService, 'assertAccess').resolves({ role: 'editor', project: makeProjectDoc() })
      const error = new Error('Knowledge base creation did not return an id')
      sinon.stub(ProjectKnowledgeBaseService, 'ensureLinkedKb').rejects(error)

      const req = createMockRequest({ params: { projectId: PROJECT_ID } })
      const res = createMockResponse()
      const next = createMockNext()

      await ensureProjectKnowledgeBase(createMockAppConfig())(req, res, next)

      expect(next.calledOnceWith(error)).to.be.true
      expect(res.status.called).to.be.false
    })
  })
})
