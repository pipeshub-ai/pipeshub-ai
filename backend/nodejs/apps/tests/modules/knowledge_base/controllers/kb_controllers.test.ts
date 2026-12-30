import 'reflect-metadata'
import { expect } from 'chai'
import { EventEmitter } from 'events'
import sinon from 'sinon'
import axios from 'axios'
import { ConnectorServiceCommand } from '../../../../src/libs/commands/connector_service/connector.service.command'
import { registerDesktopPresence } from '../../../../src/libs/services/desktop-presence.provider'
const makePresence = (online: boolean | null, connected: boolean | null = null) => ({
  isLocalFsDeviceOnline: sinon.stub().returns(online),
  isDesktopConnected: sinon.stub().returns(connected),
})
import { ConflictError } from '../../../../src/libs/errors/http.errors'
import { Logger } from '../../../../src/libs/services/logger.service'
import {
  BadGatewayError,
  BadRequestError,
  InternalServerError,
} from '../../../../src/libs/errors/http.errors'
import * as kbUtils from '../../../../src/modules/knowledge_base/utils/utils'
import * as connectorUtils from '../../../../src/modules/tokens_manager/utils/connector.utils'
import {
  getKnowledgeHubNodes,
  KNOWLEDGE_HUB_NODES_TIMEOUT_MS,
  createKnowledgeBase,
  getKnowledgeBase,
  listKnowledgeBases,
  updateKnowledgeBase,
  deleteKnowledgeBase,
  createFolder,
  updateFolder,
  deleteFolder,
  uploadRecords,
  updateRecord,
  getRecordById,
  reindexRecord,
  reindexRecordGroup,
  deleteRecord,
  createKBPermission,
  updateKBPermission,
  removeKBPermission,
  listKBPermissions,
  getRecordBuffer,
  moveRecord,
} from '../../../../src/modules/knowledge_base/controllers/kb_controllers'
import { knowledgeHubNodesSchema } from '../../../../src/modules/knowledge_base/validators/validators'
import {
  getConnectorStats,
  reindexConnector,
  resyncConnectorRecords,
} from '../../../../src/modules/tokens_manager/controllers/connector.controllers'

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

function createMockRequest(overrides: Record<string, any> = {}): any {
  return {
    headers: { authorization: 'Bearer test-token' },
    body: {},
    params: {},
    query: {},
    // isUserAdmin reads req.user.role (JWT / auth-attached). Default member.
    user: {
      userId: 'user-1',
      orgId: 'org-1',
      email: 'test@test.com',
      fullName: 'Test User',
      role: 'member',
    },
    context: { requestId: 'req-123' },
    // Streaming upload clears the per-response socket timeout and listens for close.
    socket: { setTimeout: sinon.stub() },
    on: sinon.stub(),
    ...overrides,
  }
}

/** Valid ObjectIds for authenticated KB controller tests. */
const VALID_USER_IDS = {
  userId: '507f1f77bcf86cd799439011',
  orgId: '507f1f77bcf86cd799439012',
  email: 'test@test.com',
  fullName: 'Test User',
}

function createMockResponse(): any {
  const res: any = {
    status: sinon.stub(),
    json: sinon.stub(),
    end: sinon.stub(),
    send: sinon.stub(),
    setHeader: sinon.stub(),
    set: sinon.stub(),
    getHeader: sinon.stub(),
    headersSent: false,
    pipe: sinon.stub(),
    // Streaming (SSE) upload response surface.
    writeHead: sinon.stub(),
    write: sinon.stub(),
    flush: sinon.stub(),
  }
  res.status.returns(res)
  res.json.returns(res)
  res.end.returns(res)
  res.send.returns(res)
  res.writeHead.returns(res)
  return res
}

/** Parse the named SSE events written to a streaming upload response mock. */
function getStreamedEvents(res: any): Array<{ event: string; data: any }> {
  return res.write
    .getCalls()
    .map((c: any) => String(c.args[0]))
    .filter((s: string) => s.startsWith('event:'))
    .map((s: string) => {
      const event = (s.match(/event: (.*)/) || [])[1]?.trim() || ''
      const dataRaw = (s.match(/data: ([^\n]*)/) || [])[1] || '{}'
      let data: any = {}
      try {
        data = JSON.parse(dataRaw)
      } catch {
        /* ignore */
      }
      return { event, data }
    })
}

function createMockNext(): sinon.SinonStub {
  return sinon.stub()
}

function createMockAppConfig(): any {
  return {
    connectorBackend: 'http://localhost:8088',
    aiBackend: 'http://localhost:8000',
    storage: {
      endpoint: 'http://localhost:3003',
    },
    jwtSecret: 'test-jwt-secret',
    scopedJwtSecret: 'test-scoped-secret',
    cmBackend: 'http://localhost:3001',
  }
}

function createMockRecordRelationService(): any {
  return {
    createUpdateRecordEventPayload: sinon.stub().resolves({}),
    createDeleteRecordEvent: sinon.stub().resolves(),
    resyncConnectorRecords: sinon.stub().resolves({ success: true }),
    syncEventProducer: {
      start: sinon.stub().resolves(),
      publishEvent: sinon.stub().resolves(),
      stop: sinon.stub().resolves(),
    },
  }
}

function createMockKeyValueStore(): any {
  return {
    get: sinon.stub().resolves(null),
    set: sinon.stub().resolves(),
    delete: sinon.stub().resolves(),
  }
}

/** Stub KB access check + folder validate calls for uploadRecords happy paths. */
function stubFolderUploadPreValidationSuccess(userRole = 'OWNER'): sinon.SinonStub {
  const executeStub = sinon.stub(ConnectorServiceCommand.prototype, 'execute')
  executeStub.onFirstCall().resolves({
    statusCode: 200,
    data: { userRole },
  })
  executeStub.onSecondCall().resolves({
    statusCode: 200,
    data: { message: 'Folder is valid for upload' },
  })
  return executeStub
}

/** Stub KB access check success then folder validate failure for uploadRecords. */
function stubFolderUploadPreValidationFailure(
  validationStatusCode: number,
  validationDetail: string,
  userRole = 'OWNER',
): sinon.SinonStub {
  const executeStub = sinon.stub(ConnectorServiceCommand.prototype, 'execute')
  executeStub.onFirstCall().resolves({
    statusCode: 200,
    data: { userRole },
  })
  executeStub.onSecondCall().resolves({
    statusCode: validationStatusCode,
    data: { detail: validationDetail },
  })
  return executeStub
}

/** Sample file buffer body for updateRecord file-replace tests. */
const UPDATE_RECORD_FILE_BUFFER = {
  fileBuffer: {
    originalname: 'report.pdf',
    mimetype: 'application/pdf',
    size: 4096,
    lastModified: Date.now(),
    buffer: Buffer.from('new file content'),
  },
}

/**
 * Stub connector calls for updateRecord file-replace flow:
 *   1. GET existing record (for externalRecordId)
 *   2. PUT update record (after storage upload)
 */
function stubUpdateRecordFileUploadConnectorCalls(options: {
  existingExternalRecordId?: string | null
  updatedRecord?: Record<string, any>
  getRecordStatus?: number
  updateRecordStatus?: number
} = {}): sinon.SinonStub {
  const executeStub = sinon.stub(ConnectorServiceCommand.prototype, 'execute')
  const externalRecordId =
    options.existingExternalRecordId === undefined
      ? 'ext-doc-123'
      : options.existingExternalRecordId

  executeStub.onFirstCall().resolves({
    statusCode: options.getRecordStatus ?? 200,
    data: {
      record:
        externalRecordId != null
          ? { externalRecordId }
          : { externalRecordId: null },
      knowledgeBase: { id: 'kb-1' },
    },
  })

  executeStub.onSecondCall().resolves({ statusCode: 200, data: { userRole: 'WRITER' } })

  executeStub.onThirdCall().resolves({
    statusCode: options.updateRecordStatus ?? 200,
    data: {
      updatedRecord: options.updatedRecord ?? {
        _key: 'r1',
        recordName: 'report',
        externalRecordId: externalRecordId ?? undefined,
        version: 2,
      },
    },
  })

  return executeStub
}

describe('Knowledge Base Controller', () => {
  afterEach(() => {
    sinon.restore()
  })

  // -----------------------------------------------------------------------
  // getKnowledgeHubNodes
  // -----------------------------------------------------------------------
  describe('getKnowledgeHubNodes', () => {
    it('should return a handler function', () => {
      const handler = getKnowledgeHubNodes(createMockAppConfig())
      expect(handler).to.be.a('function')
    })

    it('should call next with error when user is not authenticated', async () => {
      const handler = getKnowledgeHubNodes(createMockAppConfig())
      const req = createMockRequest({ user: undefined })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next with error when userId is missing', async () => {
      const handler = getKnowledgeHubNodes(createMockAppConfig())
      const req = createMockRequest({ user: { orgId: 'org-1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next with error when orgId is missing', async () => {
      const handler = getKnowledgeHubNodes(createMockAppConfig())
      const req = createMockRequest({ user: { userId: 'user-1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
    it('gives up on a slow connector service rather than wait for the default five minutes', async () => {
      const handler = getKnowledgeHubNodes(createMockAppConfig())
      const execStub = sinon.stub(connectorUtils, 'executeConnectorCommand').resolves({
        statusCode: 200,
        data: { items: [] },
      })

      await handler(createMockRequest(), createMockResponse(), createMockNext())

      expect(execStub.calledOnce).to.be.true
      expect(execStub.firstCall.args[0]).to.include('/api/v1/knowledge-hub/nodes')
      expect(execStub.firstCall.args[4]).to.include({ timeoutMs: KNOWLEDGE_HUB_NODES_TIMEOUT_MS })
    })

    it('ends the read when its client leaves, and answers nobody', async () => {
      const res = Object.assign(new EventEmitter(), createMockResponse())
      const execStub = sinon.stub(connectorUtils, 'executeConnectorCommand').callsFake(async (...args) => {
        res.emit('close')
        args[4]?.signal?.throwIfAborted() // as fetch does
        throw new Error('still waiting for an answer')
      })
      const next = createMockNext()

      await getKnowledgeHubNodes(createMockAppConfig())(createMockRequest(), res, next)

      expect(execStub.calledOnce).to.be.true
      expect(execStub.firstCall.args[4]?.signal?.aborted).to.be.true
      expect(next.called).to.be.false
      expect(res.status.called).to.be.false
    })

    it('authorIds forwarded, 21 ids refused', async () => {
      const handler = getKnowledgeHubNodes(createMockAppConfig())
      const execStub = sinon.stub(connectorUtils, 'executeConnectorCommand').resolves({
        statusCode: 200,
        data: { items: [] },
      })
      const ids = Array.from({ length: 20 }, (_, i) => `person-${i}`)

      await handler(createMockRequest({ query: { authorIds: ids.join(',') } }), createMockResponse(), createMockNext())

      const forwarded = new URL(execStub.firstCall.args[0]).searchParams
      expect(forwarded.get('author_ids')).to.equal(ids.join(','))
      const parse = (authorIds: string) => knowledgeHubNodesSchema.safeParse({ query: { authorIds, view: 'all' } })
      expect(parse(ids.join(',')).success).to.be.true
      expect(parse(ids.join(',')).data?.query.view).to.equal('all')
      const tooMany = parse([...ids, 'person-20'].join(','))
      expect(tooMany.success).to.be.false
      for (const bad of ['priya@example.com', 'a b', '../x', 'x/y', '-lead']) {
        const refused = parse(`ok-1,${bad}`)
        expect(refused.success, bad).to.be.false
        expect(JSON.stringify(refused.error?.issues)).not.to.include(bad)
      }
    })

    it('modifierIds forwarded beside authorIds, 21 ids refused', async () => {
      const handler = getKnowledgeHubNodes(createMockAppConfig())
      const execStub = sinon.stub(connectorUtils, 'executeConnectorCommand').resolves({
        statusCode: 200,
        data: { items: [] },
      })
      const ids = Array.from({ length: 20 }, (_, i) => `person-${i}`)

      await handler(
        createMockRequest({ query: { modifierIds: ids.join(','), authorIds: 'person-0' } }),
        createMockResponse(),
        createMockNext(),
      )

      const forwarded = new URL(execStub.firstCall.args[0]).searchParams
      expect(forwarded.get('modifier_ids')).to.equal(ids.join(','))
      expect(forwarded.get('author_ids')).to.equal('person-0')
      const parse = (modifierIds: string) => knowledgeHubNodesSchema.safeParse({ query: { modifierIds, view: 'all' } })
      expect(parse(ids.join(',')).success).to.be.true
      expect(parse([...ids, 'person-20'].join(',')).success).to.be.false
      expect(parse([...ids, ids[0]].join(',')).success).to.be.true // duplicates count once, as on the Python route
      for (const bad of ['priya@example.com', 'a b', '../x', 'x/y', '-lead']) {
        const refused = parse(`ok-1,${bad}`)
        expect(refused.success, bad).to.be.false
        expect(JSON.stringify(refused.error?.issues)).not.to.include(bad)
        expect(JSON.stringify(refused.error?.issues)).to.include('modifierIds')
      }
    })

    it('kbIds refused with the parameter to use instead, never ignored', () => {
      const refused = knowledgeHubNodesSchema.safeParse({ query: { kbIds: 'kb-1' } })
      expect(refused.success).to.be.false
      expect(refused.error?.issues[0]?.message).to.equal(
        'kbIds is not a filter here. Send the collection ids in connectorIds.',
      )
      expect(knowledgeHubNodesSchema.safeParse({ query: { connectorIds: 'kb-1' } }).success).to.be.true
    })

    describe('with a read service', () => {
      const READ = 'http://localhost:8089'
      const refused = (): Error =>
        new TypeError('fetch failed', { cause: Object.assign(new Error('connect'), { code: 'ECONNREFUSED' }) })
      const run = async (query: Record<string, unknown> = {}, params: Record<string, string> = {}) => {
        const res = createMockResponse()
        const next = createMockNext()
        const req = createMockRequest({ query, params })
        await getKnowledgeHubNodes({ ...createMockAppConfig(), khReadBackend: READ })(req, res, next)
        return { req, res, next }
      }

      it('sends the read to the read service, headers and query unchanged, in one attempt', async () => {
        const execStub = sinon.stub(connectorUtils, 'executeConnectorCommand').resolves({ statusCode: 200, data: { items: [] } })

        const { req, res } = await run({ q: 'plan', limit: '5', flattened: 'false' }, { parentType: 'app', parentId: 'kb 1' })

        expect(execStub.calledOnce).to.be.true
        expect(execStub.firstCall.args[0]).to.equal(
          `${READ}/api/v1/knowledge-hub/nodes/app/kb%201?limit=5&q=plan&flattened=false`,
        )
        expect(execStub.firstCall.args[2]).to.equal(req.headers)
        expect(execStub.firstCall.args[4]).to.include({ timeoutMs: KNOWLEDGE_HUB_NODES_TIMEOUT_MS, retries: 1 })
        expect(res.status.calledWith(200)).to.be.true
      })

      it('reads from the connector service once when the read service refuses the connection', async () => {
        const execStub = sinon.stub(connectorUtils, 'executeConnectorCommand')
        execStub.onFirstCall().rejects(refused())
        execStub.onSecondCall().resolves({ statusCode: 200, data: { items: [] } })

        const { res, next } = await run({ limit: '5' })

        expect(execStub.calledTwice).to.be.true
        expect(execStub.secondCall.args[0]).to.equal('http://localhost:8088/api/v1/knowledge-hub/nodes?limit=5')
        expect(execStub.secondCall.args[4]).to.include({ timeoutMs: KNOWLEDGE_HUB_NODES_TIMEOUT_MS }).and.not.have.property('retries')
        expect(res.status.calledWith(200)).to.be.true
        expect(next.called).to.be.false
      })

      it('does not send it again on a 5xx', async () => {
        const execStub = sinon.stub(connectorUtils, 'executeConnectorCommand').resolves({ statusCode: 503, data: { detail: 'busy' } })

        const { next } = await run()

        expect(execStub.calledOnce).to.be.true
        expect(next.calledOnce).to.be.true
      })

      it('does not send it again on a timeout or another transport error', async () => {
        for (const error of [
          Object.assign(new Error('timed out'), { name: 'TimeoutError' }),
          new TypeError('fetch failed', { cause: Object.assign(new Error('reset'), { code: 'ECONNRESET' }) }),
        ]) {
          const execStub = sinon.stub(connectorUtils, 'executeConnectorCommand').rejects(error)

          const { next } = await run()

          expect(execStub.calledOnce).to.be.true
          expect(next.calledOnce).to.be.true
          execStub.restore()
        }
      })
    })

    it('answers 502 when the connector refuses a credential Node minted, not the caller\'s 401', async () => {
      sinon.stub(connectorUtils, 'executeConnectorCommand').resolves({
        statusCode: 401,
        data: { detail: 'Invalid token' },
      })
      const next = createMockNext()

      await getKnowledgeHubNodes(createMockAppConfig(), { credential: 'service' })(
        createMockRequest(),
        createMockResponse(),
        next,
      )

      expect(next.firstCall.args[0].statusCode).to.equal(502)
    })

    it("relays a 401 to the caller's own credential", async () => {
      sinon.stub(connectorUtils, 'executeConnectorCommand').resolves({
        statusCode: 401,
        data: { detail: 'Invalid token' },
      })
      const next = createMockNext()

      await getKnowledgeHubNodes(createMockAppConfig())(createMockRequest(), createMockResponse(), next)

      expect(next.firstCall.args[0].statusCode).to.equal(401)
    })
  })

  // -----------------------------------------------------------------------
  // Knowledge Base CRUD
  // -----------------------------------------------------------------------
  describe('names with both < and >', () => {
    const handlers = {
      kbName: [createKnowledgeBase, updateKnowledgeBase],
      folderName: [createFolder, updateFolder],
      recordName: [updateRecord],
    }
    for (const [field, makers] of Object.entries(handlers)) {
      for (const [n, maker] of makers.entries()) {
        it(`sends a comparison on and refuses a tag beside one in ${field} (${n + 1})`, async () => {
          const execute = sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({ statusCode: 200, data: {} })
          const send = async (name: string) => {
            const req = createMockRequest({ params: { kbId: 'kb-1', folderId: 'f-1', recordId: 'r-1' }, body: { [field]: name } })
            await (maker as any)(createMockAppConfig(), {} as any)(req, createMockResponse(), createMockNext())
          }
          await send('x <5 & y> <b>')
          sinon.assert.notCalled(execute)
          await send('x <5 & y> 3')
          sinon.assert.called(execute)
        })
      }
    }
  })

  describe('createKnowledgeBase', () => {
    it('should return a handler function', () => {
      const handler = createKnowledgeBase(createMockAppConfig())
      expect(handler).to.be.a('function')
    })

    it('should call next when user not authenticated', async () => {
      const handler = createKnowledgeBase(createMockAppConfig())
      const req = createMockRequest({ user: undefined })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when userId is missing', async () => {
      const handler = createKnowledgeBase(createMockAppConfig())
      const req = createMockRequest({ user: { orgId: 'org-1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when orgId is missing', async () => {
      const handler = createKnowledgeBase(createMockAppConfig())
      const req = createMockRequest({ user: { userId: 'user-1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  describe('getKnowledgeBase', () => {
    it('should return a handler function', () => {
      const handler = getKnowledgeBase(createMockAppConfig())
      expect(handler).to.be.a('function')
    })

    it('should call next when user not authenticated', async () => {
      const handler = getKnowledgeBase(createMockAppConfig())
      const req = createMockRequest({ user: undefined, params: { kbId: 'kb-1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when userId is missing', async () => {
      const handler = getKnowledgeBase(createMockAppConfig())
      const req = createMockRequest({ user: { orgId: 'org-1' }, params: { kbId: 'kb-1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  describe('listKnowledgeBases', () => {
    it('should return a handler function', () => {
      const handler = listKnowledgeBases(createMockAppConfig())
      expect(handler).to.be.a('function')
    })

    it('should call next when user not authenticated', async () => {
      const handler = listKnowledgeBases(createMockAppConfig())
      const req = createMockRequest({ user: undefined })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when userId is missing', async () => {
      const handler = listKnowledgeBases(createMockAppConfig())
      const req = createMockRequest({ user: { orgId: 'org-1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next with BadRequestError for invalid sort field', async () => {
      const handler = listKnowledgeBases(createMockAppConfig())
      const req = createMockRequest({ query: { sortBy: 'invalidField' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next with BadRequestError for invalid sort order', async () => {
      const handler = listKnowledgeBases(createMockAppConfig())
      const req = createMockRequest({ query: { sortOrder: 'invalid' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next with BadRequestError for invalid permissions filter', async () => {
      const handler = listKnowledgeBases(createMockAppConfig())
      const req = createMockRequest({ query: { permissions: 'INVALID_PERM' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  describe('updateKnowledgeBase', () => {
    it('should return a handler function', () => {
      const handler = updateKnowledgeBase(createMockAppConfig())
      expect(handler).to.be.a('function')
    })

    it('should call next when user not authenticated', async () => {
      const handler = updateKnowledgeBase(createMockAppConfig())
      const req = createMockRequest({ user: undefined, params: { kbId: 'kb-1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when userId is missing', async () => {
      const handler = updateKnowledgeBase(createMockAppConfig())
      const req = createMockRequest({ user: { orgId: 'org-1' }, params: { kbId: 'kb-1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  describe('deleteKnowledgeBase', () => {
    it('should return a handler function', () => {
      const handler = deleteKnowledgeBase(createMockAppConfig())
      expect(handler).to.be.a('function')
    })

    it('should call next when user not authenticated', async () => {
      const handler = deleteKnowledgeBase(createMockAppConfig())
      const req = createMockRequest({ user: undefined, params: { kbId: 'kb-1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when userId is missing', async () => {
      const handler = deleteKnowledgeBase(createMockAppConfig())
      const req = createMockRequest({ user: { orgId: 'org-1' }, params: { kbId: 'kb-1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // Folder Operations
  // -----------------------------------------------------------------------
  describe('createFolder', () => {
    it('should return a handler function', () => {
      const handler = createFolder(createMockAppConfig())
      expect(handler).to.be.a('function')
    })

    it('should call next when user not authenticated', async () => {
      const handler = createFolder(createMockAppConfig())
      const req = createMockRequest({ user: undefined })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when userId is missing', async () => {
      const handler = createFolder(createMockAppConfig())
      const req = createMockRequest({ user: { orgId: 'org-1' }, params: { kbId: 'kb-1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when orgId is missing', async () => {
      const handler = createFolder(createMockAppConfig())
      const req = createMockRequest({ user: { userId: 'user-1' }, params: { kbId: 'kb-1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  describe('updateFolder', () => {
    it('should return a handler function', () => {
      const handler = updateFolder(createMockAppConfig())
      expect(handler).to.be.a('function')
    })

    it('should call next when user not authenticated', async () => {
      const handler = updateFolder(createMockAppConfig())
      const req = createMockRequest({ user: undefined, params: { kbId: 'kb-1', folderId: 'f-1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when userId is missing', async () => {
      const handler = updateFolder(createMockAppConfig())
      const req = createMockRequest({ user: { orgId: 'org-1' }, params: { kbId: 'kb-1', folderId: 'f-1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  describe('deleteFolder', () => {
    it('should return a handler function', () => {
      const handler = deleteFolder(createMockAppConfig())
      expect(handler).to.be.a('function')
    })

    it('should call next when user not authenticated', async () => {
      const handler = deleteFolder(createMockAppConfig())
      const req = createMockRequest({ user: undefined, params: { kbId: 'kb-1', folderId: 'f-1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when userId is missing', async () => {
      const handler = deleteFolder(createMockAppConfig())
      const req = createMockRequest({ user: { orgId: 'org-1' }, params: { kbId: 'kb-1', folderId: 'f-1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // Upload
  // -----------------------------------------------------------------------
  describe('uploadRecords', () => {
    it('should return a handler function', () => {
      const handler = uploadRecords(
        createMockKeyValueStore(),
        createMockAppConfig(),
      )
      expect(handler).to.be.a('function')
    })

    it('should call next when user not authenticated', async () => {
      const handler = uploadRecords(
        createMockKeyValueStore(),
        createMockAppConfig(),
      )
      const req = createMockRequest({ user: undefined })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when userId is missing', async () => {
      const handler = uploadRecords(
        createMockKeyValueStore(),
        createMockAppConfig(),
      )
      const req = createMockRequest({ user: { orgId: 'org-1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when kbId is missing and files are empty', async () => {
      const handler = uploadRecords(
        createMockKeyValueStore(),
        createMockAppConfig(),
      )
      const req = createMockRequest({
        params: {},
        body: { fileBuffers: [] },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when files are empty but kbId is provided', async () => {
      const handler = uploadRecords(
        createMockKeyValueStore(),
        createMockAppConfig(),
      )
      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        body: { fileBuffers: [] },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should accept notification service as optional parameter', () => {
      const handler = uploadRecords(
        createMockKeyValueStore(),
        createMockAppConfig(),
      )
      expect(handler).to.be.a('function')
    })
  })

  // -----------------------------------------------------------------------
  // Record Operations
  // -----------------------------------------------------------------------
  describe('updateRecord', () => {
    it('should return a handler function', () => {
      const handler = updateRecord(
        createMockKeyValueStore(),
        createMockAppConfig(),
      )
      expect(handler).to.be.a('function')
    })

    it('should call next when user not authenticated', async () => {
      const handler = updateRecord(
        createMockKeyValueStore(),
        createMockAppConfig(),
      )
      const req = createMockRequest({ user: undefined, params: { recordId: 'r-1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when userId is missing', async () => {
      const handler = updateRecord(
        createMockKeyValueStore(),
        createMockAppConfig(),
      )
      const req = createMockRequest({ user: { orgId: 'org-1' }, params: { recordId: 'r-1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when orgId is missing', async () => {
      const handler = updateRecord(
        createMockKeyValueStore(),
        createMockAppConfig(),
      )
      const req = createMockRequest({ user: { userId: 'user-1' }, params: { recordId: 'r-1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  describe('getRecordById', () => {
    it('should return a handler function', () => {
      const handler = getRecordById(createMockAppConfig())
      expect(handler).to.be.a('function')
    })

    it('should call next when user not authenticated', async () => {
      const handler = getRecordById(createMockAppConfig())
      const req = createMockRequest({ user: undefined, params: { recordId: 'r-1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when userId is missing', async () => {
      const handler = getRecordById(createMockAppConfig())
      const req = createMockRequest({ user: { orgId: 'org-1' }, params: { recordId: 'r-1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  describe('reindexRecord', () => {
    it('should return a handler function', () => {
      const handler = reindexRecord(createMockAppConfig())
      expect(handler).to.be.a('function')
    })

    it('should call next when user not authenticated', async () => {
      const handler = reindexRecord(createMockAppConfig())
      const req = createMockRequest({ user: undefined, params: { recordId: 'r-1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when userId is missing', async () => {
      const handler = reindexRecord(createMockAppConfig())
      const req = createMockRequest({ user: { orgId: 'org-1' }, params: { recordId: 'r-1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  describe('reindexRecordGroup', () => {
    it('should return a handler function', () => {
      const handler = reindexRecordGroup(createMockAppConfig())
      expect(handler).to.be.a('function')
    })

    it('should call next when user not authenticated', async () => {
      const handler = reindexRecordGroup(createMockAppConfig())
      const req = createMockRequest({ user: undefined, params: { recordGroupId: 'rg-1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  describe('deleteRecord', () => {
    it('should return a handler function', () => {
      const handler = deleteRecord(createMockAppConfig())
      expect(handler).to.be.a('function')
    })

    it('should call next when user not authenticated', async () => {
      const handler = deleteRecord(createMockAppConfig())
      const req = createMockRequest({ user: undefined, params: { recordId: 'r-1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when userId is missing', async () => {
      const handler = deleteRecord(createMockAppConfig())
      const req = createMockRequest({ user: { orgId: 'org-1' }, params: { recordId: 'r-1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // KB Permissions
  // -----------------------------------------------------------------------
  describe('createKBPermission', () => {
    it('should return a handler function', () => {
      const handler = createKBPermission(createMockAppConfig())
      expect(handler).to.be.a('function')
    })

    it('should call next when user not authenticated', async () => {
      const handler = createKBPermission(createMockAppConfig())
      const req = createMockRequest({ user: undefined })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when userIds and teamIds are empty', async () => {
      const handler = createKBPermission(createMockAppConfig())
      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        body: { userIds: [], teamIds: [] },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when role is missing but users are provided', async () => {
      const handler = createKBPermission(createMockAppConfig())
      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        body: { userIds: ['user-1'], teamIds: [] },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next with BadRequestError for invalid role', async () => {
      const handler = createKBPermission(createMockAppConfig())
      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        body: { userIds: ['user-1'], teamIds: [], role: 'INVALID_ROLE' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  describe('updateKBPermission', () => {
    it('should return a handler function', () => {
      const handler = updateKBPermission(createMockAppConfig())
      expect(handler).to.be.a('function')
    })

    it('should call next when userIds and teamIds are empty', async () => {
      const handler = updateKBPermission(createMockAppConfig())
      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        body: { userIds: [], teamIds: [], role: 'READER' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when role is missing', async () => {
      const handler = updateKBPermission(createMockAppConfig())
      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        body: { userIds: ['user-1'], teamIds: [] },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next with BadRequestError for invalid role', async () => {
      const handler = updateKBPermission(createMockAppConfig())
      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        body: { userIds: ['user-1'], teamIds: [], role: 'ADMIN' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  describe('removeKBPermission', () => {
    it('should return a handler function', () => {
      const handler = removeKBPermission(createMockAppConfig())
      expect(handler).to.be.a('function')
    })

    it('should call next when userIds and teamIds are empty', async () => {
      const handler = removeKBPermission(createMockAppConfig())
      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        body: { userIds: [], teamIds: [] },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  describe('listKBPermissions', () => {
    it('should return a handler function', () => {
      const handler = listKBPermissions(createMockAppConfig())
      expect(handler).to.be.a('function')
    })
  })

  // The request validators let a caller leave out either userIds or teamIds
  // (both are optional arrays). These handlers must treat a missing list as
  // empty instead of reading `.length` of undefined and answering 500.
  describe('KB permission handlers with userIds or teamIds omitted', () => {
    function stubConnector(data: Record<string, unknown>): sinon.SinonStub {
      return sinon
        .stub(ConnectorServiceCommand.prototype, 'execute')
        .resolves({ statusCode: 200, data } as any)
    }

    // The command keeps the forwarded body as a JSON string.
    function sentBody(executeStub: sinon.SinonStub): unknown {
      return JSON.parse(executeStub.firstCall.thisValue.body)
    }

    it('createKBPermission shares with users when teamIds is omitted', async () => {
      const executeStub = stubConnector({ success: true })
      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        body: { userIds: ['user-2'], role: 'READER' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await createKBPermission(createMockAppConfig())(req, res, next)

      expect(next.called, String(next.firstCall?.args[0]?.message)).to.be.false
      expect(res.status.calledWith(201)).to.be.true
      expect(sentBody(executeStub)).to.deep.equal({
        userIds: ['user-2'],
        teamIds: [],
        role: 'READER',
      })
    })

    it('createKBPermission shares with teams when userIds is omitted', async () => {
      const executeStub = stubConnector({ success: true })
      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        body: { teamIds: ['team-1'] },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await createKBPermission(createMockAppConfig())(req, res, next)

      expect(next.called, String(next.firstCall?.args[0]?.message)).to.be.false
      expect(res.status.calledWith(201)).to.be.true
      expect(sentBody(executeStub)).to.deep.equal({
        userIds: [],
        teamIds: ['team-1'],
      })
    })

    it('updateKBPermission changes a user role when teamIds is omitted', async () => {
      const executeStub = stubConnector({ userIds: ['user-2'], teamIds: [], newRole: 'WRITER' })
      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        body: { userIds: ['user-2'], role: 'WRITER' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await updateKBPermission(createMockAppConfig())(req, res, next)

      expect(next.called, String(next.firstCall?.args[0]?.message)).to.be.false
      expect(res.status.calledWith(200)).to.be.true
      expect(sentBody(executeStub)).to.deep.equal({
        userIds: ['user-2'],
        teamIds: [],
        role: 'WRITER',
      })
    })

    it('updateKBPermission changes a team role when userIds is omitted', async () => {
      const executeStub = stubConnector({ userIds: [], teamIds: ['team-1'], newRole: 'WRITER' })
      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        body: { teamIds: ['team-1'], role: 'WRITER' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await updateKBPermission(createMockAppConfig())(req, res, next)

      expect(next.called, String(next.firstCall?.args[0]?.message)).to.be.false
      expect(res.status.calledWith(200)).to.be.true
      expect(sentBody(executeStub)).to.deep.equal({
        userIds: [],
        teamIds: ['team-1'],
        role: 'WRITER',
      })
    })

    it('removeKBPermission removes a user when teamIds is omitted', async () => {
      const executeStub = stubConnector({ userIds: ['user-2'], teamIds: [] })
      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        body: { userIds: ['user-2'] },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await removeKBPermission(createMockAppConfig())(req, res, next)

      expect(next.called, String(next.firstCall?.args[0]?.message)).to.be.false
      expect(res.status.calledWith(200)).to.be.true
      expect(sentBody(executeStub)).to.deep.equal({
        userIds: ['user-2'],
        teamIds: [],
      })
    })

    it('removeKBPermission removes a team when userIds is omitted', async () => {
      const executeStub = stubConnector({ userIds: [], teamIds: ['team-1'] })
      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        body: { teamIds: ['team-1'] },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await removeKBPermission(createMockAppConfig())(req, res, next)

      expect(next.called, String(next.firstCall?.args[0]?.message)).to.be.false
      expect(res.status.calledWith(200)).to.be.true
      expect(sentBody(executeStub)).to.deep.equal({
        userIds: [],
        teamIds: ['team-1'],
      })
    })

    it('still rejects a request that names neither users nor teams', async () => {
      const executeStub = stubConnector({ success: true })
      const req = createMockRequest({ params: { kbId: 'kb-1' }, body: {} })
      const res = createMockResponse()
      const next = createMockNext()

      await removeKBPermission(createMockAppConfig())(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0]).to.be.instanceOf(BadRequestError)
      expect(executeStub.called).to.be.false
    })
  })

  // -----------------------------------------------------------------------
  // Connector Stats
  // -----------------------------------------------------------------------
  describe('getConnectorStats', () => {
    it('should return a handler function', () => {
      const handler = getConnectorStats(createMockAppConfig())
      expect(handler).to.be.a('function')
    })

    it('should call next when user not authenticated', async () => {
      const handler = getConnectorStats(createMockAppConfig())
      const req = createMockRequest({ user: undefined })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when connectorId is missing', async () => {
      const handler = getConnectorStats(createMockAppConfig())
      const req = createMockRequest({ params: {} })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // Record Buffer
  // -----------------------------------------------------------------------
  describe('getRecordBuffer', () => {
    it('should return a handler function', () => {
      const handler = getRecordBuffer('http://localhost:8088')
      expect(handler).to.be.a('function')
    })

    it('should return 500 error when user not authenticated', async () => {
      const handler = getRecordBuffer('http://localhost:8088')
      const req = createMockRequest({ user: undefined, params: { recordId: 'r-1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      // getRecordBuffer catches BadRequestError and returns 500 when no .response
      expect(res.status.calledWith(500)).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // Reindex / Resync
  // -----------------------------------------------------------------------
  describe('reindexConnector', () => {
    it('should return a handler function', () => {
      const handler = reindexConnector(createMockAppConfig())
      expect(handler).to.be.a('function')
    })

    it('should call next when user not authenticated', async () => {
      const handler = reindexConnector(createMockAppConfig())
      const req = createMockRequest({ user: undefined, params: { connectorId: 'c1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when userId is missing', async () => {
      const handler = reindexConnector(createMockAppConfig())
      const req = createMockRequest({
        user: { orgId: 'org-1' },
        params: { connectorId: 'c1' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  describe('resyncConnectorRecords', () => {
    it('should return a handler function', () => {
      const handler = resyncConnectorRecords(
        createMockRecordRelationService(),
        createMockAppConfig(),
      )
      expect(handler).to.be.a('function')
    })

    it('should call next when user not authenticated', async () => {
      const handler = resyncConnectorRecords(
        createMockRecordRelationService(),
        createMockAppConfig(),
      )
      const req = createMockRequest({ user: undefined })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // Move Record
  // -----------------------------------------------------------------------
  describe('moveRecord', () => {
    it('should return a handler function', () => {
      const handler = moveRecord(createMockAppConfig())
      expect(handler).to.be.a('function')
    })

    it('should call next when user not authenticated', async () => {
      const handler = moveRecord(createMockAppConfig())
      const req = createMockRequest({ user: undefined })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when userId is missing', async () => {
      const handler = moveRecord(createMockAppConfig())
      const req = createMockRequest({ user: { orgId: 'org-1' }, params: { kbId: 'kb-1', recordId: 'r-1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // Happy-path tests that exercise the actual handler logic
  // -----------------------------------------------------------------------

  describe('getKnowledgeHubNodes search query', () => {
    it('rejects whitespace and a one-character query with the minimum-length error', async () => {
      const handler = getKnowledgeHubNodes(createMockAppConfig())
      for (const q of ['   ', '\t\n', 'a']) {
        const req = createMockRequest({ query: { q }, params: {} })
        const res = createMockResponse()
        const next = createMockNext()
        await handler(req, res, next)
        expect(next.calledOnce, q).to.be.true
        const err = next.firstCall.args[0]
        expect(err).to.be.instanceOf(BadRequestError)
        expect(err.message).to.equal('Search query must be at least 2 characters')
      }
    })

    it('checks a repeated query as one string', async () => {
      const handler = getKnowledgeHubNodes(createMockAppConfig())
      const next = createMockNext()
      await handler(
        createMockRequest({ query: { q: ['a'] }, params: {} }),
        createMockResponse(),
        next,
      )
      expect(next.firstCall.args[0].message).to.equal(
        'Search query must be at least 2 characters',
      )

      let uri = ''
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').callsFake(async function (this: { uri: string }) {
        uri = this.uri
        return { statusCode: 200, data: { nodes: [] } }
      })
      const forwarded = createMockNext()
      await handler(
        createMockRequest({ query: { q: ['ab', 'cd'] }, params: {} }),
        createMockResponse(),
        forwarded,
      )
      expect(forwarded.called).to.be.false
      expect(uri).to.include('q=ab%2Ccd')
    })

    it('rejects a query that is not text', async () => {
      const handler = getKnowledgeHubNodes(createMockAppConfig())
      const next = createMockNext()
      await handler(
        createMockRequest({ query: { q: { bad: '1' } }, params: {} }),
        createMockResponse(),
        next,
      )
      expect(next.firstCall.args[0]).to.be.instanceOf(BadRequestError)
      expect(next.firstCall.args[0].message).to.equal('Search query must be text')
    })

    it('rejects a query longer than 500 characters', async () => {
      const handler = getKnowledgeHubNodes(createMockAppConfig())
      const req = createMockRequest({ query: { q: 'x'.repeat(501) }, params: {} })
      const res = createMockResponse()
      const next = createMockNext()
      await handler(req, res, next)
      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0]).to.be.instanceOf(BadRequestError)
      expect(next.firstCall.args[0].message).to.equal(
        'Search query too long (max: 500 characters)',
      )
    })

    it('forwards a trimmed query of 500 characters', async () => {
      const handler = getKnowledgeHubNodes(createMockAppConfig())
      let uri = ''
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').callsFake(async function (this: { uri: string }) {
        uri = this.uri
        return { statusCode: 200, data: { nodes: [] } }
      })
      const req = createMockRequest({ query: { q: `  ${'ab'.repeat(250)}  ` }, params: {} })
      const res = createMockResponse()
      const next = createMockNext()
      await handler(req, res, next)
      expect(next.called, next.firstCall?.args?.[0]?.message).to.be.false
      expect(uri).to.include(`q=${'ab'.repeat(250)}`)
      expect(uri).to.not.include('q=%20')
    })
  })

  describe('getKnowledgeHubNodes (happy path)', () => {
    it('should return nodes from connector backend', async () => {
      const handler = getKnowledgeHubNodes(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { nodes: [{ id: 'n1', name: 'Root' }] },
      })

      const req = createMockRequest({
        query: { view: 'tree', page: '1', limit: '20' },
        params: {},
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      sinon.assert.notCalled(next)
      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.calledOnce).to.be.true
    })

    it('should include parentType and parentId in url when present', async () => {
      const handler = getKnowledgeHubNodes(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { nodes: [] },
      })

      const req = createMockRequest({
        query: { onlyContainers: 'true' },
        params: { parentType: 'kb', parentId: 'kb-123' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      sinon.assert.notCalled(next)
      expect(res.status.calledWith(200)).to.be.true
    })

    it('should forward flattened=true query parameter to connector backend', async () => {
      const handler = getKnowledgeHubNodes(createMockAppConfig())
      const executeStub = sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { nodes: [] },
      })

      const req = createMockRequest({
        query: { flattened: 'true' },
        params: {},
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      sinon.assert.notCalled(next)
      expect(executeStub.calledOnce).to.be.true
      const uri = executeStub.firstCall.thisValue.uri as string
      expect(uri).to.include('flattened=true')
    })

    it('should forward flattened=false query parameter to connector backend', async () => {
      const handler = getKnowledgeHubNodes(createMockAppConfig())
      const executeStub = sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { nodes: [] },
      })

      const req = createMockRequest({
        query: { flattened: 'false' },
        params: {},
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      sinon.assert.notCalled(next)
      expect(executeStub.calledOnce).to.be.true
      const uri = executeStub.firstCall.thisValue.uri as string
      expect(uri).to.include('flattened=false')
    })

    it('should not include flattened parameter when omitted from query', async () => {
      const handler = getKnowledgeHubNodes(createMockAppConfig())
      const executeStub = sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { nodes: [] },
      })

      const req = createMockRequest({
        query: {},
        params: {},
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      sinon.assert.notCalled(next)
      expect(executeStub.calledOnce).to.be.true
      const uri = executeStub.firstCall.thisValue.uri as string
      expect(uri).to.not.include('flattened')
    })

    it('should call next with error when connector fails', async () => {
      const handler = getKnowledgeHubNodes(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').rejects(new Error('Connection failed'))

      const req = createMockRequest({ query: {}, params: {} })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  describe('createKnowledgeBase (happy path)', () => {
    it('should create a knowledge base successfully', async () => {
      const handler = createKnowledgeBase(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 201,
        data: { _key: 'kb-1', name: 'Test KB' },
      })

      const req = createMockRequest({
        body: { kbName: 'Test KB' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      sinon.assert.notCalled(next)
      expect(res.status.called).to.be.true
      expect(res.json.calledOnce).to.be.true
    })

    it('should call next when connector returns non-200', async () => {
      const handler = createKnowledgeBase(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 400,
        data: { detail: 'KB already exists' },
      })

      const req = createMockRequest({
        body: { kbName: 'Test KB' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  describe('getKnowledgeBase (happy path)', () => {
    it('should get a knowledge base successfully', async () => {
      const handler = getKnowledgeBase(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { _key: 'kb-1', name: 'Test KB', records: [] },
      })

      const req = createMockRequest({
        params: { kbId: 'kb-1' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      sinon.assert.notCalled(next)
      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.calledOnce).to.be.true
    })
  })

  describe('listKnowledgeBases (happy path)', () => {
    it('should list knowledge bases with pagination', async () => {
      const handler = listKnowledgeBases(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { knowledgeBases: [{ name: 'KB1' }], total: 1 },
      })

      const req = createMockRequest({
        query: { page: '1', limit: '10', sortBy: 'name', sortOrder: 'asc' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      sinon.assert.notCalled(next)
      expect(res.status.calledWith(200)).to.be.true
    })

    it('should list knowledge bases with search parameter', async () => {
      const handler = listKnowledgeBases(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { knowledgeBases: [], total: 0 },
      })

      const req = createMockRequest({
        query: { page: '1', limit: '10', search: 'test', sortBy: 'name', sortOrder: 'asc' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      sinon.assert.notCalled(next)
      expect(res.status.calledWith(200)).to.be.true
    })

    it('should list knowledge bases with permissions filter', async () => {
      const handler = listKnowledgeBases(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { knowledgeBases: [], total: 0 },
      })

      const req = createMockRequest({
        query: { page: '1', limit: '10', permissions: 'OWNER,READER', sortBy: 'name', sortOrder: 'asc' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      sinon.assert.notCalled(next)
      expect(res.status.calledWith(200)).to.be.true
    })
  })

  describe('updateKnowledgeBase (happy path)', () => {
    it('should update a knowledge base successfully', async () => {
      const handler = updateKnowledgeBase(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { _key: 'kb-1', name: 'Updated KB' },
      })

      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        body: { kbName: 'Updated KB' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      sinon.assert.notCalled(next)
      expect(res.status.calledWith(200)).to.be.true
    })

    it('should send "name" field (not "groupName") to connector backend', async () => {
      const handler = updateKnowledgeBase(createMockAppConfig())
      const executeStub = sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { _key: 'kb-1', name: 'Updated KB' },
      })

      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        body: { kbName: 'Updated KB' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      sinon.assert.notCalled(next)
      expect(executeStub.calledOnce).to.be.true
      const requestBody = JSON.parse(executeStub.firstCall.thisValue.body as string)
      expect(requestBody).to.have.property('name', 'Updated KB')
      expect(requestBody).to.not.have.property('groupName')
    })
  })

  describe('deleteKnowledgeBase (happy path)', () => {
    it('should delete a knowledge base successfully', async () => {
      const handler = deleteKnowledgeBase(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { message: 'KB deleted' },
      })

      const req = createMockRequest({
        params: { kbId: 'kb-1' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      sinon.assert.notCalled(next)
      expect(res.status.calledWith(200)).to.be.true
    })
  })

  describe('createFolder (happy path)', () => {
    it('should create a root folder successfully', async () => {
      const handler = createFolder(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 201,
        data: { _key: 'folder-1', name: 'New Folder' },
      })

      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        body: { folderName: 'New Folder' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      sinon.assert.notCalled(next)
      expect(res.json.calledOnce).to.be.true
    })

    it('should create a nested folder successfully', async () => {
      const handler = createFolder(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 201,
        data: { _key: 'folder-2', name: 'Sub Folder' },
      })

      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        query: { folderId: 'folder-1' },
        body: { folderName: 'Sub Folder' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      sinon.assert.notCalled(next)
      expect(res.json.calledOnce).to.be.true
    })
  })

  describe('updateFolder (happy path)', () => {
    it('should update a folder successfully', async () => {
      const handler = updateFolder(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { _key: 'folder-1', name: 'Renamed Folder' },
      })

      const req = createMockRequest({
        params: { kbId: 'kb-1', folderId: 'folder-1' },
        body: { folderName: 'Renamed Folder' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      sinon.assert.notCalled(next)
      expect(res.status.calledWith(200)).to.be.true
    })
  })

  describe('deleteFolder (happy path)', () => {
    it('should delete a folder successfully', async () => {
      const handler = deleteFolder(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { message: 'Folder deleted' },
      })

      const req = createMockRequest({
        params: { kbId: 'kb-1', folderId: 'folder-1' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      sinon.assert.notCalled(next)
      expect(res.status.calledWith(200)).to.be.true
    })
  })

  describe('getRecordById (happy path)', () => {
    for (const kind of ['fileRecord', 'mailRecord', 'ticketRecord']) {
      it(`leaves the storage fields out of ${kind}`, async () => {
        const handler = getRecordById(createMockAppConfig())
        sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
          statusCode: 200,
          data: {
            record: {
              id: 'r1',
              [kind]: { _id: 'c/r1', _key: 'r1', _rev: '1', id: 'r1', kept: 'yes' },
            },
          },
        })
        const res = createMockResponse()

        await handler(createMockRequest({ params: { recordId: 'r1' } }), res, createMockNext())

        expect(res.json.firstCall.args[0].record[kind]).to.deep.equal({ id: 'r1', kept: 'yes' })
      })
    }

    it('should get record by ID successfully', async () => {
      const handler = getRecordById(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { _key: 'r1', name: 'file.pdf' },
      })

      const req = createMockRequest({
        params: { recordId: 'r1' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      sinon.assert.notCalled(next)
      expect(res.status.calledWith(200)).to.be.true
    })
  })

  describe('reindexRecord (happy path)', () => {
    it('should reindex record successfully', async () => {
      const handler = reindexRecord(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { message: 'Record reindexed' },
      })

      const req = createMockRequest({
        params: { recordId: 'r1' },
        body: { depth: 0, force: false },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      sinon.assert.notCalled(next)
      expect(res.status.calledWith(200)).to.be.true
    })

    it('forwards force: true to the connector service, and force: false when the request has none', async () => {
      const handler = reindexRecord(createMockAppConfig())
      const bodies: any[] = []
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').callsFake(async function (this: any) {
        bodies.push(typeof this.body === 'string' ? JSON.parse(this.body) : this.body)
        return { statusCode: 200, data: { message: 'ok' } } as any
      })

      for (const body of [{ depth: 0, force: true }, { depth: 0 }]) {
        await handler(createMockRequest({ params: { recordId: 'r1' }, body }), createMockResponse(), createMockNext())
      }

      expect(bodies).to.have.length(2)
      expect(bodies[0].force).to.equal(true)
      expect(bodies[1].force).to.equal(false)
    })

    it('should reindex with force flag', async () => {
      const handler = reindexRecord(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { message: 'Record force reindexed' },
      })

      const req = createMockRequest({
        params: { recordId: 'r1' },
        body: { depth: 1, force: true },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      sinon.assert.notCalled(next)
      expect(res.status.calledWith(200)).to.be.true
    })
  })

  describe('reindexRecordGroup (happy path)', () => {
    it('should reindex record group successfully', async () => {
      const handler = reindexRecordGroup(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { message: 'Record group reindexed' },
      })

      const req = createMockRequest({
        params: { recordGroupId: 'rg1' },
        body: { depth: 0, force: false },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      sinon.assert.notCalled(next)
      expect(res.status.calledWith(200)).to.be.true
    })
  })

  describe('deleteRecord (happy path)', () => {
    it('should delete record successfully', async () => {
      const handler = deleteRecord(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { message: 'Record deleted' },
      })

      const req = createMockRequest({
        params: { recordId: 'r1' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      sinon.assert.notCalled(next)
      expect(res.status.calledWith(200)).to.be.true
    })
  })

  describe('createKBPermission (happy path)', () => {
    it('should create permission for users with role', async () => {
      const handler = createKBPermission(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 201,
        data: { permissions: [{ userId: 'u1', role: 'READER' }] },
      })

      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        body: { userIds: ['u1'], teamIds: [], role: 'READER' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      sinon.assert.notCalled(next)
      expect(res.status.calledWith(201)).to.be.true
      const response = res.json.firstCall.args[0]
      expect(response).to.have.property('kbId', 'kb-1')
    })

    it('should create permission for teams without role', async () => {
      const handler = createKBPermission(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 201,
        data: { permissions: [{ teamId: 't1' }] },
      })

      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        body: { userIds: [], teamIds: ['t1'] },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      sinon.assert.notCalled(next)
      expect(res.status.calledWith(201)).to.be.true
    })

    it('should call next when connector returns error', async () => {
      const handler = createKBPermission(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 400,
        data: { detail: 'Invalid request' },
      })

      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        body: { userIds: ['u1'], teamIds: [], role: 'READER' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  describe('updateKBPermission (happy path)', () => {
    it('should update permissions successfully', async () => {
      const handler = updateKBPermission(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { userIds: ['u1'], teamIds: [], newRole: 'WRITER' },
      })

      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        body: { userIds: ['u1'], teamIds: [], role: 'WRITER' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      sinon.assert.notCalled(next)
      expect(res.status.calledWith(200)).to.be.true
      const response = res.json.firstCall.args[0]
      expect(response).to.have.property('kbId', 'kb-1')
    })

    it('should call next when connector returns non-200', async () => {
      const handler = updateKBPermission(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 403,
        data: { detail: 'Forbidden' },
      })

      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        body: { userIds: ['u1'], teamIds: [], role: 'WRITER' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  describe('removeKBPermission (happy path)', () => {
    it('should remove permissions successfully', async () => {
      const handler = removeKBPermission(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { userIds: ['u1'], teamIds: [] },
      })

      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        body: { userIds: ['u1'], teamIds: [] },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      sinon.assert.notCalled(next)
      expect(res.status.calledWith(200)).to.be.true
    })
  })

  describe('listKBPermissions (happy path)', () => {
    it('should list permissions successfully', async () => {
      const handler = listKBPermissions(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { permissions: [{ userId: 'u1', role: 'OWNER' }], totalCount: 1 },
      })

      const req = createMockRequest({
        params: { kbId: 'kb-1' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      sinon.assert.notCalled(next)
      expect(res.status.calledWith(200)).to.be.true
      const response = res.json.firstCall.args[0]
      expect(response).to.have.property('permissions')
      expect(response).to.have.property('totalCount', 1)
    })

    it('should call next when connector returns non-200', async () => {
      const handler = listKBPermissions(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 500,
        data: { detail: 'Internal error' },
      })

      const req = createMockRequest({
        params: { kbId: 'kb-1' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  describe('getConnectorStats (happy path)', () => {
    it('should get connector stats successfully', async () => {
      const handler = getConnectorStats(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { totalRecords: 100, indexed: 95, failed: 5 },
      })

      const req = createMockRequest({
        params: { connectorId: 'c1' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      sinon.assert.notCalled(next)
      expect(res.status.calledWith(200)).to.be.true
      const response = res.json.firstCall.args[0]
      expect(response).to.have.property('totalRecords', 100)
    })

    it('should call next when connector returns non-200', async () => {
      const handler = getConnectorStats(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 500,
        data: null,
      })

      const req = createMockRequest({
        params: { connectorId: 'c1' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  describe('getRecordBuffer (happy path)', () => {
    // The route's guardPathParams rejects these first; the controller must still
    // encode them so a route that skips the guard can't widen the connector path.
    it('should percent-encode recordId in the connector URL (GHSA-rfmg-j28j-f635)', async () => {
      const mockStream = { pipe: sinon.stub(), on: sinon.stub() }
      const axiosGet = sinon.stub(axios, 'get').resolves({ headers: {}, data: mockStream })
      const handler = getRecordBuffer('http://localhost:8088')

      for (const [recordId, encoded] of [
        ['../records', '..%2Frecords'],
        ['abc?x=1#frag', 'abc%3Fx%3D1%23frag'],
        ['r1/../../internal/stream/record/r2/', 'r1%2F..%2F..%2Finternal%2Fstream%2Frecord%2Fr2%2F'],
      ]) {
        axiosGet.resetHistory()
        const req = createMockRequest({ params: { recordId }, query: { convertTo: 'pdf' } })
        await handler(req, createMockResponse(), createMockNext())
        expect(axiosGet.calledOnce).to.be.true
        expect(axiosGet.firstCall.args[0]).to.equal(
          `http://localhost:8088/api/v1/stream/record/${encoded}?convertTo=pdf`,
        )
      }
    })

    it('should stream record buffer to client', async () => {
      const mockStream = {
        pipe: sinon.stub(),
        on: sinon.stub(),
      }
      sinon.stub(axios, 'get').resolves({
        headers: { 'content-type': 'application/pdf', 'content-disposition': 'attachment; filename="test.pdf"' },
        data: mockStream,
      })

      const handler = getRecordBuffer('http://localhost:8088')
      const req = createMockRequest({
        params: { recordId: 'r1' },
        query: {},
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(mockStream.pipe.calledOnce).to.be.true
      expect(res.set.calledWith('Content-Type', 'application/pdf')).to.be.true
    })

    it('should stream with convertTo parameter', async () => {
      const mockStream = {
        pipe: sinon.stub(),
        on: sinon.stub(),
      }
      sinon.stub(axios, 'get').resolves({
        headers: { 'content-type': 'text/html' },
        data: mockStream,
      })

      const handler = getRecordBuffer('http://localhost:8088')
      const req = createMockRequest({
        params: { recordId: 'r1' },
        query: { convertTo: 'html' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(mockStream.pipe.calledOnce).to.be.true
    })

    it('should handle error from axios with no response', async () => {
      sinon.stub(axios, 'get').rejects(new Error('Network error'))

      const handler = getRecordBuffer('http://localhost:8088')
      const req = createMockRequest({
        params: { recordId: 'r1' },
        query: {},
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      // Should return 500 since headersSent is false and no response on the error
      expect(res.status.calledWith(500)).to.be.true
    })

    it('relays a converter_unavailable refusal with its status and reason code', async () => {
      const { PassThrough } = await import('stream')
      const body = new PassThrough()
      const failure: any = new Error('Request failed with status code 503')
      failure.response = { status: 503, headers: {}, data: body }
      sinon.stub(axios, 'get').rejects(failure)
      const detail = { reasonCode: 'converter_unavailable', message: "Preview isn't available on this server" }
      body.end(JSON.stringify({ detail }))

      const handler = getRecordBuffer('http://localhost:8088')
      const req = createMockRequest({ params: { recordId: 'r1' }, query: { convertTo: 'application/pdf' } })
      const res = createMockResponse()
      await handler(req, res, createMockNext())

      expect(res.status.calledWith(503)).to.be.true
      expect(JSON.parse(res.end.firstCall.args[0])).to.deep.equal({ error: detail })
    })
  })

  describe('reindexConnector (happy path)', () => {
    it('should reindex connector successfully', async () => {
      const handler = reindexConnector(createMockAppConfig())
      const execStub = sinon.stub(connectorUtils, 'executeConnectorCommand').resolves({
        statusCode: 200,
        data: { message: 'Connector reindexed' },
      })

      const req = createMockRequest({
        user: { ...VALID_USER_IDS, role: 'admin' },
        params: { connectorId: 'c1' },
        body: { statusFilters: ['FAILED'] },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      sinon.assert.notCalled(next)
      expect(res.status.calledWith(200)).to.be.true
      expect(execStub.firstCall.args[2]).to.not.have.property('X-Is-Admin')
    })

    it('should reindex connector with no statusFilters (reindex all)', async () => {
      const handler = reindexConnector(createMockAppConfig())
      const execStub = sinon.stub(connectorUtils, 'executeConnectorCommand').resolves({
        statusCode: 200,
        data: { message: 'Connector reindexed' },
      })

      const req = createMockRequest({
        user: { ...VALID_USER_IDS, role: 'member' },
        params: { connectorId: 'c1' },
        body: {},
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      sinon.assert.notCalled(next)
      expect(res.status.calledWith(200)).to.be.true
      expect(execStub.firstCall.args[2]).to.not.have.property('X-Is-Admin')
    })
  })

  describe('resyncConnectorRecords (happy path)', () => {
    it('should resync connector records successfully', async () => {
      const mockRecordRelation = createMockRecordRelationService()
      const executeStub = sinon.stub(ConnectorServiceCommand.prototype, 'execute')
      executeStub.onFirstCall().resolves({
        statusCode: 200,
        data: { connectors: [{ _key: 'c1' }] },
      })
      executeStub.onSecondCall().resolves({
        statusCode: 200,
        data: { connector: { isLocked: false } },
      })

      const handler = resyncConnectorRecords(mockRecordRelation, createMockAppConfig())
      const req = createMockRequest({
        params: { connectorId: 'c1' },
        body: { connectorName: 'Google Drive', fullSync: false },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      sinon.assert.notCalled(next)
      expect(res.status.calledWith(200)).to.be.true
      expect(mockRecordRelation.resyncConnectorRecords.calledOnce).to.be.true
    })

    it('should call next when connector is not active', async () => {
      const mockRecordRelation = createMockRecordRelationService()
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { connectors: [{ _key: 'other-connector' }] },
      })

      const handler = resyncConnectorRecords(mockRecordRelation, createMockAppConfig())
      const req = createMockRequest({
        params: { connectorId: 'c1' },
        body: { connectorName: 'Google Drive', fullSync: false },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  describe('moveRecord (happy path)', () => {
    it('should move record successfully', async () => {
      const handler = moveRecord(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { message: 'Record moved' },
      })

      const req = createMockRequest({
        params: { kbId: 'kb-1', recordId: 'r1' },
        body: { newParentId: 'folder-1' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      sinon.assert.notCalled(next)
      expect(res.status.calledWith(200)).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // uploadRecords (deep coverage with utils stubbing)
  // -----------------------------------------------------------------------
  describe('uploadRecords (deep happy paths)', () => {
    it('should upload records successfully with placeholder creation', async () => {
      stubFolderUploadPreValidationSuccess()
      const createPlaceholderStub = sinon.stub(kbUtils, 'createPlaceholderDocument').resolves({
        documentId: 'doc-123',
        documentName: 'test-file',
      })
      const processUploadsStub = sinon.stub(kbUtils, 'processUploadsInBackground').resolves({ succeeded: 1, failed: 0 } as any)

      const handler = uploadRecords(
        createMockKeyValueStore(),
        createMockAppConfig(),
      )
      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        body: {
          fileBuffers: [
            {
              originalname: 'test.pdf',
              mimetype: 'application/pdf',
              size: 1024,
              filePath: 'docs/test.pdf',
              lastModified: Date.now(),
              buffer: Buffer.from('fake file data'),
            },
          ],
          isVersioned: true,
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.called).to.be.false
      expect(res.writeHead.calledWith(200)).to.be.true
      expect(createPlaceholderStub.calledOnce).to.be.true
      expect(processUploadsStub.calledOnce).to.be.true
      // The placeholder the upload created, and the file it stands for, go to the background upload.
      const [batch] = processUploadsStub.firstCall.args
      expect(batch).to.have.lengthOf(1)
      expect(batch[0]!.placeholderResult).to.deep.equal({ documentId: 'doc-123', documentName: 'test-file' })
      expect(batch[0]!.metadata).to.include({ fileName: 'test.pdf', extension: 'pdf', filePath: 'docs/test.pdf' })
      const done = getStreamedEvents(res).find((e) => e.event === 'done')
      expect(done?.data.summary).to.deep.equal({ total: 1, succeeded: 1, failed: 0 })
    })

    it('should handle partial failures - some files fail placeholder creation', async () => {
      stubFolderUploadPreValidationSuccess()
      const createPlaceholderStub = sinon.stub(kbUtils, 'createPlaceholderDocument')
      createPlaceholderStub.onFirstCall().resolves({
        documentId: 'doc-1',
        documentName: 'file1',
      })
      createPlaceholderStub.onSecondCall().rejects(new Error('Storage full'))
      sinon.stub(kbUtils, 'processUploadsInBackground').resolves({ succeeded: 1, failed: 0 } as any)

      const handler = uploadRecords(
        createMockKeyValueStore(),
        createMockAppConfig(),
      )
      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        body: {
          fileBuffers: [
            {
              originalname: 'file1.pdf',
              mimetype: 'application/pdf',
              size: 1024,
              filePath: 'file1.pdf',
              lastModified: Date.now(),
              buffer: Buffer.from('data1'),
            },
            {
              originalname: 'file2.pdf',
              mimetype: 'application/pdf',
              size: 2048,
              filePath: 'file2.pdf',
              lastModified: Date.now(),
              buffer: Buffer.from('data2'),
            },
          ],
          isVersioned: true,
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      sinon.assert.notCalled(next)
      expect(res.writeHead.calledWith(200)).to.be.true
      const [batch] = (kbUtils.processUploadsInBackground as sinon.SinonStub).firstCall.args
      expect(batch.map((b: any) => b.placeholderResult.documentName)).to.deep.equal(['file1'])
      const failed = getStreamedEvents(res).filter((e) => e.event === 'file:failed')
      expect(failed.map((e) => [e.data.fileName, e.data.stage, e.data.errors])).to.deep.equal([['file2.pdf', 'upload', ['Storage full']]])
      expect(getStreamedEvents(res).find((e) => e.event === 'done')?.data.summary).to.deep.equal({ total: 2, succeeded: 1, failed: 1 })
    })

    it('should handle all files failing placeholder creation', async () => {
      stubFolderUploadPreValidationSuccess()
      sinon.stub(kbUtils, 'createPlaceholderDocument').rejects(new Error('Storage error'))
      const processUploads = sinon.stub(kbUtils, 'processUploadsInBackground')

      const handler = uploadRecords(
        createMockKeyValueStore(),
        createMockAppConfig(),
      )
      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        body: {
          fileBuffers: [
            {
              originalname: 'file1.pdf',
              mimetype: 'application/pdf',
              size: 1024,
              filePath: 'file1.pdf',
              lastModified: Date.now(),
              buffer: Buffer.from('data'),
            },
          ],
          isVersioned: true,
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      sinon.assert.notCalled(next)
      expect(res.writeHead.calledWith(200)).to.be.true
      sinon.assert.notCalled(processUploads)
      const failed = getStreamedEvents(res).filter((e) => e.event === 'file:failed')
      expect(failed.map((e) => [e.data.fileName, e.data.stage, e.data.errors])).to.deep.equal([['file1.pdf', 'upload', ['Storage error']]])
      expect(getStreamedEvents(res).find((e) => e.event === 'done')?.data.summary).to.deep.equal({ total: 1, succeeded: 0, failed: 1 })
    })

    it('should handle file without last modified timestamp', async () => {
      stubFolderUploadPreValidationSuccess()
      sinon.stub(kbUtils, 'createPlaceholderDocument').resolves({
        documentId: 'doc-1',
        documentName: 'file-no-mod',
      })
      sinon.stub(kbUtils, 'processUploadsInBackground').resolves({ succeeded: 1, failed: 0 } as any)

      const handler = uploadRecords(
        createMockKeyValueStore(),
        createMockAppConfig(),
      )
      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        body: {
          fileBuffers: [
            {
              originalname: 'test.txt',
              mimetype: 'text/plain',
              size: 100,
              filePath: 'test.txt',
              lastModified: 0, // invalid lastModified
              buffer: Buffer.from('data'),
            },
          ],
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      sinon.assert.notCalled(next)
      expect(res.writeHead.calledWith(200)).to.be.true
      const [batch] = (kbUtils.processUploadsInBackground as sinon.SinonStub).firstCall.args
      // lastModified 0 is not a time: the upload stamps the file with the current time instead
      expect(batch[0].metadata.validLastModified).to.be.above(0)
      expect(getStreamedEvents(res).find((e) => e.event === 'done')?.data.summary).to.deep.equal({ total: 1, succeeded: 1, failed: 0 })
    })

    it('should handle file with path containing slashes', async () => {
      stubFolderUploadPreValidationSuccess()
      sinon.stub(kbUtils, 'createPlaceholderDocument').resolves({
        documentId: 'doc-1',
        documentName: 'nested-file',
      })
      sinon.stub(kbUtils, 'processUploadsInBackground').resolves({ succeeded: 1, failed: 0 } as any)

      const handler = uploadRecords(
        createMockKeyValueStore(),
        createMockAppConfig(),
      )
      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        body: {
          fileBuffers: [
            {
              originalname: 'report.pdf',
              mimetype: 'application/pdf',
              size: 5000,
              filePath: 'documents/reports/report.pdf',
              lastModified: Date.now(),
              buffer: Buffer.from('data'),
            },
          ],
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      sinon.assert.notCalled(next)
      expect(res.writeHead.calledWith(200)).to.be.true
      const [batch] = (kbUtils.processUploadsInBackground as sinon.SinonStub).firstCall.args
      expect(batch[0].metadata).to.include({ fileName: 'report.pdf', filePath: 'documents/reports/report.pdf', extension: 'pdf' })
      expect(getStreamedEvents(res).find((e) => e.event === 'done')?.data.summary).to.deep.equal({ total: 1, succeeded: 1, failed: 0 })
    })

    it('should handle file without extension', async () => {
      stubFolderUploadPreValidationSuccess()
      sinon.stub(kbUtils, 'createPlaceholderDocument').resolves({
        documentId: 'doc-1',
        documentName: 'no-ext-file',
      })
      sinon.stub(kbUtils, 'processUploadsInBackground').resolves({ succeeded: 1, failed: 0 } as any)

      const handler = uploadRecords(
        createMockKeyValueStore(),
        createMockAppConfig(),
      )
      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        body: {
          fileBuffers: [
            {
              originalname: 'Dockerfile',
              mimetype: 'application/octet-stream',
              size: 500,
              filePath: 'Dockerfile',
              lastModified: Date.now(),
              buffer: Buffer.from('data'),
            },
          ],
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      sinon.assert.notCalled(next)
      expect(res.writeHead.calledWith(200)).to.be.true
      const [batch] = (kbUtils.processUploadsInBackground as sinon.SinonStub).firstCall.args
      expect(batch[0].metadata).to.include({ fileName: 'Dockerfile', extension: null })
      expect(getStreamedEvents(res).find((e) => e.event === 'done')?.data.summary).to.deep.equal({ total: 1, succeeded: 1, failed: 0 })
    })

    it('should handle placeholder error with response.data.error.message structure', async () => {
      stubFolderUploadPreValidationSuccess()
      const err: any = new Error('Placeholder failed')
      err.response = { data: { error: { message: 'Quota exceeded' } } }
      sinon.stub(kbUtils, 'createPlaceholderDocument').rejects(err)

      const handler = uploadRecords(
        createMockKeyValueStore(),
        createMockAppConfig(),
      )
      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        body: {
          fileBuffers: [
            {
              originalname: 'file.pdf',
              mimetype: 'application/pdf',
              size: 1024,
              filePath: 'file.pdf',
              lastModified: Date.now(),
              buffer: Buffer.from('data'),
            },
          ],
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      sinon.assert.notCalled(next)
      expect(res.writeHead.calledWith(200)).to.be.true
      // the storage service's own message, not the error's
      const failed = getStreamedEvents(res).filter((e) => e.event === 'file:failed')
      expect(failed.map((e) => [e.data.fileName, e.data.stage, e.data.errors])).to.deep.equal([['file.pdf', 'upload', ['Quota exceeded']]])
      expect(getStreamedEvents(res).find((e) => e.event === 'done')?.data.summary).to.deep.equal({ total: 1, succeeded: 0, failed: 1 })
    })

    it('should handle placeholder error with response.data.message structure', async () => {
      stubFolderUploadPreValidationSuccess()
      const err: any = new Error('Placeholder failed')
      err.response = { data: { message: 'File too large' } }
      sinon.stub(kbUtils, 'createPlaceholderDocument').rejects(err)

      const handler = uploadRecords(
        createMockKeyValueStore(),
        createMockAppConfig(),
      )
      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        body: {
          fileBuffers: [
            {
              originalname: 'big.pdf',
              mimetype: 'application/pdf',
              size: 999999999,
              filePath: 'big.pdf',
              lastModified: Date.now(),
              buffer: Buffer.from('data'),
            },
          ],
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      sinon.assert.notCalled(next)
      expect(res.writeHead.calledWith(200)).to.be.true
      // the server's message when it gives no error object
      const failed = getStreamedEvents(res).filter((e) => e.event === 'file:failed')
      expect(failed.map((e) => [e.data.fileName, e.data.stage, e.data.errors])).to.deep.equal([['big.pdf', 'upload', ['File too large']]])
      expect(getStreamedEvents(res).find((e) => e.event === 'done')?.data.summary).to.deep.equal({ total: 1, succeeded: 0, failed: 1 })
    })

    it("should report the error's own message when the placeholder error carries no server message", async () => {
      stubFolderUploadPreValidationSuccess()
      const err: any = new Error('Placeholder failed')
      err.response = { data: '<html>proxy error</html>' }
      sinon.stub(kbUtils, 'createPlaceholderDocument').rejects(err)

      const handler = uploadRecords(
        createMockKeyValueStore(),
        createMockAppConfig(),
      )
      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        body: {
          fileBuffers: [
            {
              originalname: 'big.pdf',
              mimetype: 'application/pdf',
              size: 999999999,
              filePath: 'big.pdf',
              lastModified: Date.now(),
              buffer: Buffer.from('data'),
            },
          ],
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      sinon.assert.notCalled(next)
      expect(res.writeHead.calledWith(200)).to.be.true
      // a body that is no message object (a proxy's page) is never passed on
      const failed = getStreamedEvents(res).filter((e) => e.event === 'file:failed')
      expect(failed.map((e) => [e.data.fileName, e.data.stage, e.data.errors])).to.deep.equal([['big.pdf', 'upload', ['Placeholder failed']]])
      expect(getStreamedEvents(res).find((e) => e.event === 'done')?.data.summary).to.deep.equal({ total: 1, succeeded: 0, failed: 1 })
    })

    // Regression: files the processor rejected up front (oversize / unsupported
    // type) arrive on req.body.rejectedFiles and must be streamed as file:failed
    // with stage 'upload' and their stable reason code, then counted in `done` —
    // never silently dropped.
    it('streams up-front rejectedFiles as file:failed (stage upload) with reason codes', async () => {
      stubFolderUploadPreValidationSuccess()
      // No accepted buffers, so the indexing path is never reached.
      const processStub = sinon.stub(kbUtils, 'processUploadsInBackground')

      const handler = uploadRecords(
        createMockKeyValueStore(),
        createMockAppConfig(),
      )
      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        body: {
          fileBuffers: [],
          rejectedFiles: [
            {
              originalname: 'huge.pdf',
              filePath: 'huge.pdf',
              size: 999999999,
              mimetype: 'application/pdf',
              reason: 'EXCEEDS_SIZE_LIMIT',
              error: 'File exceeds the 30 MB size limit',
            },
            {
              originalname: 'malware.exe',
              filePath: 'malware.exe',
              size: 1024,
              mimetype: 'application/octet-stream',
              reason: 'UNSUPPORTED_TYPE',
              error: 'Unsupported file type ".exe"',
            },
          ],
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.called).to.be.false
      expect(res.writeHead.calledWith(200)).to.be.true
      // Nothing to upload/index, so the background processor is not invoked.
      expect(processStub.called).to.be.false

      const events = getStreamedEvents(res)
      const failures = events.filter((e) => e.event === 'file:failed')
      expect(failures).to.have.length(2)
      expect(failures.every((e) => e.data.stage === 'upload')).to.be.true
      const reasons = failures.map((e) => e.data.reason)
      expect(reasons).to.include.members(['EXCEEDS_SIZE_LIMIT', 'UNSUPPORTED_TYPE'])

      const done = events.find((e) => e.event === 'done')
      expect(done!.data.summary).to.deep.equal({ total: 2, succeeded: 0, failed: 2 })
    })
  })

  // -----------------------------------------------------------------------
  // uploadRecords (deep coverage)
  // -----------------------------------------------------------------------
  describe('uploadRecords (deep happy paths — folder)', () => {
    it('should upload records to folder successfully', async () => {
      stubFolderUploadPreValidationSuccess()
      sinon.stub(kbUtils, 'createPlaceholderDocument').resolves({
        documentId: 'doc-456',
        documentName: 'folder-file',
      })
      const processUploads = sinon.stub(kbUtils, 'processUploadsInBackground').resolves({ succeeded: 1, failed: 0 } as any)

      const handler = uploadRecords(
        createMockKeyValueStore(),
        createMockAppConfig(),
      )
      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        query: { folderId: 'folder-1' },
        body: {
          fileBuffers: [
            {
              originalname: 'report.docx',
              mimetype: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
              size: 2048,
              filePath: 'report.docx',
              lastModified: Date.now(),
              buffer: Buffer.from('report data'),
            },
          ],
          isVersioned: false,
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.called).to.be.false
      expect(res.writeHead.calledWith(200)).to.be.true
      expect(getStreamedEvents(res).some((e) => e.event === 'done')).to.be.true
      expect(res.end.called).to.be.true
      // What the upload grant is signed for travels with the batch.
      const scope = processUploads.firstCall.args[8]
      expect(scope).to.deep.equal({ secret: createMockAppConfig().scopedJwtSecret, userId: req.user.userId, folderId: 'folder-1' })
    })

    it('should handle partial failures in folder upload', async () => {
      stubFolderUploadPreValidationSuccess()
      const createStub = sinon.stub(kbUtils, 'createPlaceholderDocument')
      createStub.onFirstCall().resolves({ documentId: 'doc-1', documentName: 'f1' })
      createStub.onSecondCall().rejects(new Error('Failed'))
      sinon.stub(kbUtils, 'processUploadsInBackground').resolves({ succeeded: 1, failed: 0 } as any)

      const handler = uploadRecords(
        createMockKeyValueStore(),
        createMockAppConfig(),
      )
      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        query: { folderId: 'folder-1' },
        body: {
          fileBuffers: [
            { originalname: 'f1.pdf', mimetype: 'application/pdf', size: 100, filePath: 'f1.pdf', lastModified: Date.now(), buffer: Buffer.from('d1') },
            { originalname: 'f2.pdf', mimetype: 'application/pdf', size: 200, filePath: 'f2.pdf', lastModified: Date.now(), buffer: Buffer.from('d2') },
          ],
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.called).to.be.false
      const events = getStreamedEvents(res)
      // The placeholder that rejected is streamed as a file:failed.
      expect(events.filter((e) => e.event === 'file:failed').length).to.be.greaterThan(0)
      expect(events.some((e) => e.event === 'done')).to.be.true
    })

    it('should handle all files failing in folder upload', async () => {
      stubFolderUploadPreValidationSuccess()
      sinon.stub(kbUtils, 'createPlaceholderDocument').rejects(new Error('All fail'))

      const handler = uploadRecords(
        createMockKeyValueStore(),
        createMockAppConfig(),
      )
      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        query: { folderId: 'folder-1' },
        body: {
          fileBuffers: [
            { originalname: 'f1.pdf', mimetype: 'application/pdf', size: 100, filePath: 'f1.pdf', lastModified: Date.now(), buffer: Buffer.from('d') },
          ],
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.called).to.be.false
      const events = getStreamedEvents(res)
      expect(events.filter((e) => e.event === 'file:failed')).to.have.length(1)
      const done = events.find((e) => e.event === 'done')
      expect(done!.data.summary).to.deep.equal({ total: 1, succeeded: 0, failed: 1 })
    })

    it('should upload to KB root when folderId query is omitted', async () => {
      stubFolderUploadPreValidationSuccess()
      sinon.stub(kbUtils, 'createPlaceholderDocument').resolves({
        documentId: 'doc-root',
        documentName: 'root-file',
      })
      const processUploads = sinon.stub(kbUtils, 'processUploadsInBackground').resolves({ succeeded: 1, failed: 0 } as any)

      const handler = uploadRecords(
        createMockKeyValueStore(),
        createMockAppConfig(),
      )
      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        body: {
          fileBuffers: [
            { originalname: 'f1.pdf', mimetype: 'application/pdf', size: 100, filePath: 'f1.pdf', lastModified: Date.now(), buffer: Buffer.from('d') },
          ],
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.called).to.be.false
      expect(res.writeHead.calledWith(200)).to.be.true
      expect(getStreamedEvents(res).some((e) => e.event === 'done')).to.be.true
      // What the upload grant is signed for travels with the batch.
      const scope = processUploads.firstCall.args[8]
      expect(scope).to.deep.equal({ secret: createMockAppConfig().scopedJwtSecret, userId: req.user.userId, folderId: undefined })
    })

    it('should handle file with nested path in folder upload', async () => {
      stubFolderUploadPreValidationSuccess()
      sinon.stub(kbUtils, 'createPlaceholderDocument').resolves({
        documentId: 'doc-nested',
        documentName: 'nested',
      })
      sinon.stub(kbUtils, 'processUploadsInBackground').resolves({ succeeded: 1, failed: 0 } as any)

      const handler = uploadRecords(
        createMockKeyValueStore(),
        createMockAppConfig(),
      )
      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        query: { folderId: 'folder-1' },
        body: {
          fileBuffers: [
            {
              originalname: 'deep.xlsx',
              mimetype: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
              size: 3000,
              filePath: 'a/b/c/deep.xlsx',
              lastModified: Date.now(),
              buffer: Buffer.from('excel data'),
            },
          ],
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.called).to.be.false
      expect(res.writeHead.calledWith(200)).to.be.true
      expect(getStreamedEvents(res).some((e) => e.event === 'done')).to.be.true
    })

    it('should handle error in folder upload', async () => {
      stubFolderUploadPreValidationSuccess()
      const createStub = sinon.stub(kbUtils, 'createPlaceholderDocument')
      createStub.rejects(new Error('Storage fail'))

      const handler = uploadRecords(
        createMockKeyValueStore(),
        createMockAppConfig(),
      )
      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        query: { folderId: 'folder-1' },
        body: {
          fileBuffers: [
            { originalname: 'f1.pdf', mimetype: 'application/pdf', size: 100, filePath: 'f1.pdf', lastModified: Date.now(), buffer: Buffer.from('d') },
          ],
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      // The stream still completes (the placeholder failure is streamed as
      // file:failed).
      expect(next.called).to.be.false
      expect(res.writeHead.calledWith(200)).to.be.true
      const events = getStreamedEvents(res)
      expect(events.filter((e) => e.event === 'file:failed')).to.have.length(1)
      expect(events.some((e) => e.event === 'done')).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // uploadRecords — folder validation failures
  // -----------------------------------------------------------------------
  describe('uploadRecords (folder validation)', () => {
    const fileBuffers = [
      { originalname: 'f.pdf', mimetype: 'application/pdf', size: 100, filePath: 'f.pdf', lastModified: Date.now(), buffer: Buffer.from('d') },
    ]

    it('should return 404 when folder does not exist', async () => {
      stubFolderUploadPreValidationFailure(404, 'Folder ghost not found in KB kb-1')

      const handler = uploadRecords(
        createMockKeyValueStore(),
        createMockAppConfig(),
      )
      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        query: { folderId: 'ghost' },
        body: { fileBuffers },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
      // next receives a NotFoundError — no 200 sent
      expect(res.status.called).to.be.false
    })

    it('should return 404 when folder exists but belongs to a different KB', async () => {
      stubFolderUploadPreValidationFailure(404, 'Folder f1 not found in KB kb-1')

      const handler = uploadRecords(
        createMockKeyValueStore(),
        createMockAppConfig(),
      )
      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        query: { folderId: 'f1' },
        body: { fileBuffers },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(res.status.called).to.be.false
    })

    it('should return 403 when user lacks write permission on the KB', async () => {
      stubFolderUploadPreValidationFailure(403, 'Insufficient permissions. Role: READER')

      const handler = uploadRecords(
        createMockKeyValueStore(),
        createMockAppConfig(),
      )
      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        query: { folderId: 'f1' },
        body: { fileBuffers },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(res.status.called).to.be.false
    })

    it('should not create placeholder documents when validation fails', async () => {
      stubFolderUploadPreValidationFailure(404, 'Folder not found')
      const createPlaceholderStub = sinon.stub(kbUtils, 'createPlaceholderDocument').resolves({
        documentId: 'should-not-be-called',
        documentName: 'should-not-be-called',
      })

      const handler = uploadRecords(
        createMockKeyValueStore(),
        createMockAppConfig(),
      )
      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        query: { folderId: 'ghost' },
        body: { fileBuffers },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(createPlaceholderStub.called).to.be.false
    })
  })

  // -----------------------------------------------------------------------
  // updateRecord (deep happy paths)
  // -----------------------------------------------------------------------
  describe('updateRecord (deep happy paths)', () => {
    it('should update record name without file upload', async () => {
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: {
          updatedRecord: {
            _key: 'r1',
            recordName: 'Renamed Record',
            version: 1,
          },
        },
      })

      const handler = updateRecord(
        createMockKeyValueStore(),
        createMockAppConfig(),
      )
      const req = createMockRequest({
        params: { recordId: 'r1' },
        body: { recordName: 'Renamed Record' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      sinon.assert.notCalled(next)
      expect(res.status.calledWith(200)).to.be.true
      const response = res.json.firstCall.args[0]
      expect(response.message).to.equal('Record updated successfully')
      expect(response.record.recordName).to.equal('Renamed Record')
      expect(response.fileUploaded).to.be.false
    })

    it('should call next when connector returns null data', async () => {
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: null,
      })

      const handler = updateRecord(
        createMockKeyValueStore(),
        createMockAppConfig(),
      )
      const req = createMockRequest({
        params: { recordId: 'r1' },
        body: { recordName: 'Test' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when connector returns empty updatedRecord', async () => {
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { updatedRecord: null },
      })

      const handler = updateRecord(
        createMockKeyValueStore(),
        createMockAppConfig(),
      )
      const req = createMockRequest({
        params: { recordId: 'r1' },
        body: { recordName: 'Test' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should update record with file upload', async () => {
      const connectorStub = stubUpdateRecordFileUploadConnectorCalls()
      const uploadStub = sinon.stub(kbUtils, 'uploadNextVersionToStorage').resolves({ documentId: 'ext-doc-123', documentName: 'report' })

      const handler = updateRecord(
        createMockKeyValueStore(),
        createMockAppConfig(),
      )
      const req = createMockRequest({
        params: { recordId: 'r1' },
        body: {
          recordName: 'report',
          ...UPDATE_RECORD_FILE_BUFFER,
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.called).to.be.false
      expect(connectorStub.callCount).to.equal(3)
      expect(uploadStub.calledOnce).to.be.true
      expect(uploadStub.firstCall.args[2]).to.equal('ext-doc-123')
      expect(res.status.calledWith(200)).to.be.true
      const response = res.json.firstCall.args[0]
      expect(response.message).to.equal('Record updated with new file version')
      expect(response.fileUploaded).to.be.true
    })

    it('writes no INFO line for an update (the access line has it), and never logs the file itself', async () => {
      stubUpdateRecordFileUploadConnectorCalls()
      sinon.stub(kbUtils, 'uploadNextVersionToStorage').resolves({ documentId: 'ext-doc-123', documentName: 'report' })
      const info = sinon.stub(Logger.prototype, 'info')
      const debug = sinon.stub(Logger.prototype, 'debug')

      const handler = updateRecord(
        createMockKeyValueStore(),
        createMockAppConfig(),
      )
      const req = createMockRequest({
        params: { recordId: 'r1' },
        body: UPDATE_RECORD_FILE_BUFFER,
      })

      await handler(req, createMockResponse(), createMockNext())

      expect(info.called).to.equal(false)
      expect(debug.called, 'the storage upload is a DEBUG line').to.equal(true)
      for (const c of debug.getCalls()) {
        for (const value of Object.values((c.args[1] ?? {}) as Record<string, unknown>)) {
          expect(Buffer.isBuffer(value), `${c.args[0]} carries a Buffer`).to.be.false
        }
      }
    })

    it('tells Python when the new version arrived, read before a slow storage upload', async () => {
      const clock = sinon.useFakeTimers({ now: 1_000_000, toFake: ['Date'] })
      const connectorStub = stubUpdateRecordFileUploadConnectorCalls()
      sinon.stub(kbUtils, 'uploadNextVersionToStorage').callsFake(async () => {
        clock.tick(10 * 60 * 1000)
        return {} as Awaited<ReturnType<typeof kbUtils.uploadNextVersionToStorage>>
      })

      const handler = updateRecord(
        createMockKeyValueStore(),
        createMockAppConfig(),
      )
      const req = createMockRequest({
        params: { recordId: 'r1' },
        body: UPDATE_RECORD_FILE_BUFFER,
      })

      await handler(req, createMockResponse(), createMockNext())

      const sent = JSON.parse(connectorStub.thirdCall.thisValue.body as string)
      expect(sent.fileMetadata.receivedAt).to.equal(1_000_000)
      expect(sent.fileMetadata.lastModified).to.equal(
        UPDATE_RECORD_FILE_BUFFER.fileBuffer.lastModified,
      )
    })

    it('should use originalname when recordName is not provided', async () => {
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: {
          updatedRecord: {
            _key: 'r1',
            recordName: 'uploaded',
            version: 1,
          },
        },
      })

      const handler = updateRecord(
        createMockKeyValueStore(),
        createMockAppConfig(),
      )
      const req = createMockRequest({
        params: { recordId: 'r1' },
        body: {}, // no recordName
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      sinon.assert.notCalled(next)
      expect(res.status.calledWith(200)).to.be.true
    })

    const replaceWhenStorageRejects = async (storageError: unknown) => {
      const connectorStub = stubUpdateRecordFileUploadConnectorCalls()
      sinon.stub(kbUtils, 'uploadNextVersionToStorage').rejects(storageError)
      const handler = updateRecord(
        createMockKeyValueStore(),
        createMockAppConfig(),
      )
      const req = createMockRequest({
        params: { recordId: 'r1' },
        body: UPDATE_RECORD_FILE_BUFFER,
      })
      const next = createMockNext()
      await handler(req, createMockResponse(), next)
      expect(next.calledOnce).to.be.true
      // The record is never updated in Python after storage refused the file.
      expect(connectorStub.callCount).to.equal(2)
      return next.firstCall.args[0]
    }

    it('answers 409 with a whole sentence when the stored file is gone (storage 404)', async () => {
      // A plain error with a response, not an AxiosError: the status is read from `response` alone.
      const storageError = Object.assign(new Error('Not found in storage'), { response: { status: 404 } })

      const err = await replaceWhenStorageRejects(storageError)

      expect(err).to.be.instanceOf(ConflictError)
      expect(err.message).to.equal(
        'The stored file for this record is missing. Delete this record and upload the file again.',
      )
      expect(err.cause).to.deep.equal({ status: 404 })
    })

    for (const status of [401, 403]) {
      it(`answers a 502 when storage refuses our scoped token (${status})`, async () => {
        const storageError = Object.assign(new Error(`Request failed with status code ${status}`), {
          response: { status, data: { error: { code: 'HTTP_UNAUTHORIZED', message: 'Invalid token' } } },
        })

        const err = await replaceWhenStorageRejects(storageError)

        expect(err).to.be.instanceOf(BadGatewayError)
        expect(err.message).to.include('PipesHub tried to save this file')
        expect(err.message).to.not.include('Invalid token')
        expect(err.cause).to.deep.equal({ status })
      })
    }

    it("answers storage's 400 with storage's sentence", async () => {
      const sentence = 'This document cannot be versioned'
      const storageError = Object.assign(new Error('Request failed with status code 400'), {
        isAxiosError: true,
        response: { status: 400, data: { error: { code: 'HTTP_BAD_REQUEST', message: sentence } } },
      })

      const err = await replaceWhenStorageRejects(storageError)

      expect(err).to.be.instanceOf(BadRequestError)
      expect(err.message).to.equal(sentence)
    })

    it('should call next when storage upload fails with non-404 error, carrying the storage failure as its cause', async () => {
      const connectorStub = stubUpdateRecordFileUploadConnectorCalls()
      const storageFailure = new Error('Storage timeout')
      sinon.stub(kbUtils, 'uploadNextVersionToStorage').rejects(storageFailure)

      const handler = updateRecord(
        createMockKeyValueStore(),
        createMockAppConfig(),
      )
      const req = createMockRequest({
        params: { recordId: 'r1' },
        body: UPDATE_RECORD_FILE_BUFFER,
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0]).to.be.instanceOf(InternalServerError)
      expect(next.firstCall.args[0].message).to.include('PipesHub tried to save this file')
      // The handler does not log it: the error middleware's one line says why, from this cause.
      expect(next.firstCall.args[0].cause).to.equal(storageFailure)
      expect(connectorStub.callCount).to.equal(2)
    })

    it('passes on a storage refusal of the file as a 400 and leaves the record as it was', async () => {
      const connectorStub = stubUpdateRecordFileUploadConnectorCalls()
      const refusal: any = new Error('Request failed with status code 400')
      refusal.response = { status: 400, data: { error: { message: 'This document cannot be versioned' } } }
      sinon.stub(kbUtils, 'uploadNextVersionToStorage').rejects(refusal)

      const handler = updateRecord(
        createMockKeyValueStore(),
        createMockAppConfig(),
      )
      const req = createMockRequest({
        params: { recordId: 'r1' },
        body: UPDATE_RECORD_FILE_BUFFER,
      })
      const next = createMockNext()

      await handler(req, createMockResponse(), next)

      expect(next.firstCall.args[0]).to.be.instanceOf(BadRequestError)
      expect(next.firstCall.args[0].message).to.equal('This document cannot be versioned')
      expect(connectorStub.callCount).to.equal(2)
    })

    it('should call next when existing record has no externalRecordId for file upload', async () => {
      const connectorStub = stubUpdateRecordFileUploadConnectorCalls({
        existingExternalRecordId: null,
      })
      const uploadStub = sinon.stub(kbUtils, 'uploadNextVersionToStorage').resolves({ documentId: 'ext-doc-123', documentName: 'report' })

      const handler = updateRecord(
        createMockKeyValueStore(),
        createMockAppConfig(),
      )
      const req = createMockRequest({
        params: { recordId: 'r1' },
        body: UPDATE_RECORD_FILE_BUFFER,
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0]).to.be.instanceOf(BadRequestError)
      expect(connectorStub.callCount).to.equal(2)
      expect(uploadStub.called).to.be.false
    })

    it('should handle file with no extension in filename', async () => {
      const connectorStub = stubUpdateRecordFileUploadConnectorCalls({
        updatedRecord: {
          _key: 'r1',
          recordName: 'Dockerfile',
          externalRecordId: 'ext-123',
          version: 2,
        },
      })
      sinon.stub(kbUtils, 'uploadNextVersionToStorage').resolves({ documentId: 'ext-doc-123', documentName: 'report' })

      const handler = updateRecord(
        createMockKeyValueStore(),
        createMockAppConfig(),
      )
      const req = createMockRequest({
        params: { recordId: 'r1' },
        body: {
          fileBuffer: {
            originalname: 'Dockerfile',
            mimetype: 'application/octet-stream',
            size: 100,
            lastModified: Date.now(),
            buffer: Buffer.from('FROM node:18'),
          },
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.called).to.be.false
      expect(connectorStub.callCount).to.equal(3)
      expect(res.status.calledWith(200)).to.be.true
    })

    it('should call next when GET existing record fails before file upload', async () => {
      const connectorStub = stubUpdateRecordFileUploadConnectorCalls({
        getRecordStatus: 404,
      })
      const uploadStub = sinon.stub(kbUtils, 'uploadNextVersionToStorage').resolves({ documentId: 'ext-doc-123', documentName: 'report' })

      const handler = updateRecord(
        createMockKeyValueStore(),
        createMockAppConfig(),
      )
      const req = createMockRequest({
        params: { recordId: 'r1' },
        body: UPDATE_RECORD_FILE_BUFFER,
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(connectorStub.callCount).to.equal(1)
      expect(uploadStub.called).to.be.false
    })

    it('should call next when connector command throws', async () => {
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').rejects(new Error('Connection refused'))

      const handler = updateRecord(
        createMockKeyValueStore(),
        createMockAppConfig(),
      )
      const req = createMockRequest({
        params: { recordId: 'r1' },
        body: { recordName: 'Test' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // Additional error response handling for connector-backed endpoints
  // -----------------------------------------------------------------------
  describe('connector error handling deep paths', () => {
    it('should call next when getRecordById connector returns non-200', async () => {
      const handler = getRecordById(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 404,
        data: { detail: 'Record not found' },
      })

      const req = createMockRequest({
        params: { recordId: 'r1' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should relay the connector-gone detail of a 404 and keep the generic message for a missing record', async () => {
      const gone = 'The connector for this record no longer exists or was deleted. The record cannot be streamed.'
      const stub = sinon.stub(ConnectorServiceCommand.prototype, 'execute')
      stub.onFirstCall().resolves({ statusCode: 404, data: { detail: gone } })
      stub.onSecondCall().resolves({ statusCode: 404, data: { detail: 'Record not found' } })

      const handler = getRecordById(createMockAppConfig())
      const first = createMockNext()
      await handler(createMockRequest({ params: { recordId: 'r1' } }), createMockResponse(), first)
      const second = createMockNext()
      await handler(createMockRequest({ params: { recordId: 'r2' } }), createMockResponse(), second)

      expect(first.firstCall.args[0].message).to.equal(gone)
      expect(second.firstCall.args[0].message).to.equal('Record not found')
    })

    it('should call next when reindexRecord connector returns non-200', async () => {
      const handler = reindexRecord(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 400,
        data: { detail: 'Invalid record' },
      })

      const req = createMockRequest({
        params: { recordId: 'r1' },
        body: { depth: 0, force: false },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when reindexRecordGroup connector returns non-200', async () => {
      const handler = reindexRecordGroup(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 500,
        data: { detail: 'Group reindex failed' },
      })

      const req = createMockRequest({
        params: { recordGroupId: 'rg1' },
        body: { depth: 0, force: false },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when deleteRecord connector returns non-200', async () => {
      const handler = deleteRecord(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 403,
        data: { detail: 'Permission denied' },
      })

      const req = createMockRequest({
        params: { recordId: 'r1' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when createFolder connector returns non-200 for root folder', async () => {
      const handler = createFolder(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 409,
        data: { detail: 'Folder already exists' },
      })

      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        body: { folderName: 'Existing Folder' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when createFolder connector returns non-200 for nested folder', async () => {
      const handler = createFolder(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 400,
        data: { detail: 'Invalid parent folder' },
      })

      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        query: { folderId: 'folder-1' },
        body: { folderName: 'Sub Folder' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when updateFolder connector returns non-200', async () => {
      const handler = updateFolder(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 404,
        data: { detail: 'Folder not found' },
      })

      const req = createMockRequest({
        params: { kbId: 'kb-1', folderId: 'folder-1' },
        body: { folderName: 'Renamed' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when deleteFolder connector returns non-200', async () => {
      const handler = deleteFolder(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 500,
        data: { detail: 'Delete failed' },
      })

      const req = createMockRequest({
        params: { kbId: 'kb-1', folderId: 'folder-1' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when moveRecord connector returns non-200', async () => {
      const handler = moveRecord(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 400,
        data: { detail: 'Invalid destination' },
      })

      const req = createMockRequest({
        params: { kbId: 'kb-1', recordId: 'r1' },
        body: { newParentId: 'invalid-folder' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // getRecordBuffer additional paths
  // -----------------------------------------------------------------------
  describe('getRecordBuffer (additional paths)', () => {
    it('should handle axios error with response object', async () => {
      const axiosError: any = new Error('Bad request')
      axiosError.response = { status: 400, data: { message: 'Invalid record ID format' } }
      sinon.stub(axios, 'get').rejects(axiosError)

      const handler = getRecordBuffer('http://localhost:8088')
      const req = createMockRequest({
        params: { recordId: 'r1' },
        query: {},
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      // Should return the error status from the response
      expect(res.status.calledWith(400)).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // Connector exception handling (throws instead of resolves)
  // -----------------------------------------------------------------------
  describe('connector exception handling', () => {
    it('should call next when getKnowledgeHubNodes connector throws', async () => {
      const handler = getKnowledgeHubNodes(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').rejects(new Error('Network failure'))

      const req = createMockRequest({
        query: {},
        params: {},
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when createKnowledgeBase connector throws', async () => {
      const handler = createKnowledgeBase(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').rejects(new Error('Connection refused'))

      const req = createMockRequest({
        body: { kbName: 'Test KB' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when deleteKnowledgeBase connector throws', async () => {
      const handler = deleteKnowledgeBase(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').rejects(new Error('Delete error'))

      const req = createMockRequest({
        params: { kbId: 'kb-1' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when getKnowledgeBase connector throws', async () => {
      const handler = getKnowledgeBase(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').rejects(new Error('Timeout'))

      const req = createMockRequest({
        params: { kbId: 'kb-1' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when updateKnowledgeBase connector throws', async () => {
      const handler = updateKnowledgeBase(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').rejects(new Error('Update error'))

      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        body: { kbName: 'Updated' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when reindexConnector connector throws', async () => {
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').rejects(new Error('Service down'))

      const handler = reindexConnector(createMockAppConfig())
      const req = createMockRequest({
        user: { ...VALID_USER_IDS, role: 'admin' },
        params: { connectorId: 'c1' },
        body: { statusFilters: ['FAILED'] },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when resyncConnectorRecords connector throws', async () => {
      const mockRecordRelation = createMockRecordRelationService()
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').rejects(new Error('Resync error'))

      const handler = resyncConnectorRecords(mockRecordRelation, createMockAppConfig())
      const req = createMockRequest({
        user: { ...VALID_USER_IDS, role: 'admin' },
        params: { connectorId: 'c1' },
        body: { connectorName: 'Google Drive', fullSync: false },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // Permission operations error paths
  // -----------------------------------------------------------------------
  describe('permission operations (error paths)', () => {
    it('should call next when removeKBPermission connector returns non-200', async () => {
      const handler = removeKBPermission(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').resolves({
        statusCode: 403,
        data: { detail: 'Not authorized' },
      })

      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        body: { userIds: ['u1'], teamIds: [] },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when createKBPermission connector throws', async () => {
      const handler = createKBPermission(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').rejects(new Error('Permission error'))

      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        body: { userIds: ['u1'], teamIds: [], role: 'READER' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when updateKBPermission connector throws', async () => {
      const handler = updateKBPermission(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').rejects(new Error('Update perm error'))

      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        body: { userIds: ['u1'], teamIds: [], role: 'WRITER' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when removeKBPermission connector throws', async () => {
      const handler = removeKBPermission(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').rejects(new Error('Remove perm error'))

      const req = createMockRequest({
        params: { kbId: 'kb-1' },
        body: { userIds: ['u1'], teamIds: [] },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when listKBPermissions connector throws', async () => {
      const handler = listKBPermissions(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').rejects(new Error('List perm error'))

      const req = createMockRequest({
        params: { kbId: 'kb-1' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // getConnectorStats additional error paths
  // -----------------------------------------------------------------------
  describe('getConnectorStats (additional paths)', () => {
    it('should call next when connector throws', async () => {
      const handler = getConnectorStats(createMockAppConfig())
      sinon.stub(ConnectorServiceCommand.prototype, 'execute').rejects(new Error('Stats error'))

      const req = createMockRequest({
        params: { connectorId: 'c1' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  describe('resyncConnectorRecords (connector locked)', () => {
    it('should call next when connector is locked', async () => {
      const mockRecordRelation = createMockRecordRelationService()
      const executeStub = sinon.stub(ConnectorServiceCommand.prototype, 'execute')
      executeStub.onFirstCall().resolves({
        statusCode: 200,
        data: { connectors: [{ _key: 'c1' }] },
      })
      executeStub.onSecondCall().resolves({
        statusCode: 200,
        data: { connector: { isLocked: true } },
      })

      const handler = resyncConnectorRecords(mockRecordRelation, createMockAppConfig())
      const req = createMockRequest({
        params: { connectorId: 'c1' },
        body: { connectorName: 'Google Drive', fullSync: false },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })
})

describe('resyncConnectorRecords (Local FS desktop presence)', () => {
  afterEach(() => {
    sinon.restore()
    registerDesktopPresence(null)
  })

  function stubActiveAndInstance(instance: Record<string, unknown>) {
    const executeStub = sinon.stub(ConnectorServiceCommand.prototype, 'execute')
    executeStub.onFirstCall().resolves({
      statusCode: 200,
      data: { connectors: [{ _key: 'c1' }] },
    })
    executeStub.onSecondCall().resolves({
      statusCode: 200,
      data: { connector: { _key: 'c1', isLocked: false, ...instance } },
    })
    return executeStub
  }

  it('answers 409 DESKTOP_OFFLINE and does not publish when the owner device is offline', async () => {
    const presence = makePresence(false)
    registerDesktopPresence(presence)
    const mockRecordRelation = createMockRecordRelationService()
    stubActiveAndInstance({ type: 'Local FS', createdBy: 'owner-1', ownerDeviceId: 'dev-a' })

    const handler = resyncConnectorRecords(mockRecordRelation, createMockAppConfig())
    const req = createMockRequest({
      params: { connectorId: 'c1' },
      body: { connectorName: 'Local FS', fullSync: false },
    })
    const res = createMockResponse()
    const next = createMockNext()

    await handler(req, res, next)

    expect(next.called).to.be.false
    expect(res.status.calledWith(409)).to.be.true
    const body = res.json.firstCall.args[0]
    expect(body.details.code).to.equal('DESKTOP_OFFLINE')
    expect(mockRecordRelation.resyncConnectorRecords.called).to.be.false
    // Keyed on the connector's creator and owner device, not the caller.
    expect(presence.isLocalFsDeviceOnline.calledOnceWithExactly('org-1', 'owner-1', 'dev-a')).to.be.true
  })

  it('answers DESKTOP_UNCLAIMED when the connector has no owner device', async () => {
    const presence = makePresence(true, true)
    registerDesktopPresence(presence)
    const mockRecordRelation = createMockRecordRelationService()
    stubActiveAndInstance({ type: 'Local FS', createdBy: 'owner-1' })

    const handler = resyncConnectorRecords(mockRecordRelation, createMockAppConfig())
    const req = createMockRequest({ params: { connectorId: 'c1' }, body: { connectorName: 'Local FS' } })
    const res = createMockResponse()
    const next = createMockNext()

    await handler(req, res, next)

    expect(res.status.calledWith(409)).to.be.true
    expect(res.json.firstCall.args[0].details.code).to.equal('DESKTOP_UNCLAIMED')
    expect(mockRecordRelation.resyncConnectorRecords.called).to.be.false
    expect(presence.isLocalFsDeviceOnline.called).to.be.false
  })

  it('publishes when the desktop is online', async () => {
    registerDesktopPresence(makePresence(true))
    const mockRecordRelation = createMockRecordRelationService()
    stubActiveAndInstance({ type: 'Local FS', createdBy: 'owner-1', ownerDeviceId: 'dev-a' })

    const handler = resyncConnectorRecords(mockRecordRelation, createMockAppConfig())
    const req = createMockRequest({
      params: { connectorId: 'c1' },
      body: { connectorName: 'Local FS' },
    })
    const res = createMockResponse()
    const next = createMockNext()

    await handler(req, res, next)

    expect(next.called).to.be.false
    expect(res.status.calledWith(200)).to.be.true
    expect(mockRecordRelation.resyncConnectorRecords.calledOnce).to.be.true
  })

  it('lets the request through when presence cannot tell', async () => {
    registerDesktopPresence(makePresence(null))
    const mockRecordRelation = createMockRecordRelationService()
    stubActiveAndInstance({ type: 'Local FS', createdBy: 'owner-1', ownerDeviceId: 'dev-a' })

    const handler = resyncConnectorRecords(mockRecordRelation, createMockAppConfig())
    const req = createMockRequest({
      params: { connectorId: 'c1' },
      body: { connectorName: 'Local FS' },
    })
    const res = createMockResponse()
    const next = createMockNext()

    await handler(req, res, next)

    expect(res.status.calledWith(200)).to.be.true
    expect(mockRecordRelation.resyncConnectorRecords.calledOnce).to.be.true
  })

  it('ignores presence for non-Local-FS connectors', async () => {
    const presence = makePresence(false)
    registerDesktopPresence(presence)
    const mockRecordRelation = createMockRecordRelationService()
    stubActiveAndInstance({ type: 'Google Drive', createdBy: 'owner-1' })

    const handler = resyncConnectorRecords(mockRecordRelation, createMockAppConfig())
    const req = createMockRequest({
      params: { connectorId: 'c1' },
      body: { connectorName: 'Google Drive' },
    })
    const res = createMockResponse()
    const next = createMockNext()

    await handler(req, res, next)

    expect(res.status.calledWith(200)).to.be.true
    expect(presence.isLocalFsDeviceOnline.called).to.be.false
  })

  it('still reports a running sync as a conflict before checking presence', async () => {
    const presence = makePresence(false)
    registerDesktopPresence(presence)
    const mockRecordRelation = createMockRecordRelationService()
    stubActiveAndInstance({ type: 'Local FS', createdBy: 'owner-1', isLocked: true, status: 'SYNCING' })

    const handler = resyncConnectorRecords(mockRecordRelation, createMockAppConfig())
    const req = createMockRequest({
      params: { connectorId: 'c1' },
      body: { connectorName: 'Local FS' },
    })
    const res = createMockResponse()
    const next = createMockNext()

    await handler(req, res, next)

    expect(next.calledOnce).to.be.true
    expect(next.firstCall.args[0]).to.be.instanceOf(ConflictError)
    expect(res.status.called).to.be.false
    expect(presence.isLocalFsDeviceOnline.called).to.be.false
  })
})
