import { ATTACHMENT_ERASE_PAGE } from '../../../../src/modules/agent-harness/domain/session-erasure'
import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { Types } from 'mongoose'
import jwt from 'jsonwebtoken'
import * as controller from '../../../../src/modules/enterprise_search/controller/es_controller'
import { FakeSSEResponse, InMemoryChatStore, oid, settle } from './chat-test-harness'
import {
  TEMPORARY_CHAT_ACTION_ERROR,
  TEMPORARY_CHAT_TITLE,
  TEMPORARY_CHAT_TTL_MS,
} from '../../../../src/modules/enterprise_search/utils/temporary-chat'
import * as temporaryChatCleanup from '../../../../src/modules/enterprise_search/utils/temporary-chat-cleanup'
import * as accessRevocation from '../../../../src/modules/enterprise_search/lifecycle/access-revocation'
import * as conversationArtifacts from '../../../../src/modules/artifacts/services/conversation-artifacts.service'
import { getConversationRepository } from '../../../../src/libs/repositories/conversation'
import {
  TEMPORARY_CHAT_SWEEP_BATCH,
  createTemporaryChatSweepTask,
} from '../../../../src/modules/enterprise_search/lifecycle/temporary-chat-task'
import { buildSessionFilter } from '../../../../src/libs/repositories/conversation/mongo'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'
import * as streaming from './streaming-flows'
import { flows, startStream } from './streaming-flows'
import { ConflictError } from '../../../../src/libs/errors/http.errors'
import { behind, behindGuard, realGuards } from '../helpers/guarded-chat'
import { enterpriseSearchStreamCreateSchema } from '../../../../src/modules/enterprise_search/validators/es_validators'

const appConfig = {
  aiBackend: 'http://ai.test',
  jwtSecret: 'test-jwt-secret',
  scopedJwtSecret: 'test-scoped-secret',
} as never

const ORG = oid()
const OWNER = oid()
const OTHER = oid()

type JsonHandler = (req: never, res: never, next: never) => Promise<unknown>

interface Outcome<T> {
  status: number | undefined
  body: T
  error: (Error & { statusCode?: number }) | undefined
}

async function call<T = Record<string, unknown>>(
  handler: JsonHandler,
  {
    params = {},
    query = {},
    body = {},
    user = { userId: OWNER, orgId: ORG },
  }: {
    params?: Record<string, string>
    query?: Record<string, string>
    body?: Record<string, unknown>
    user?: { userId: Types.ObjectId; orgId: Types.ObjectId }
  } = {},
): Promise<Outcome<T>> {
  const res = new FakeSSEResponse()
  const next = sinon.stub()
  const req = {
    headers: { authorization: 'Bearer token' },
    params,
    query,
    body,
    user,
    context: { requestId: 'req-temporary' },
  }
  await handler(req as never, res as never, next as never)
  await settle()
  return {
    status: res.statusCode,
    body: res.jsonBody as T,
    error: next.firstCall?.args[0] as Outcome<T>['error'],
  }
}

function fresh(): InMemoryChatStore {
  const store = new InMemoryChatStore()
  store.install()
  return store
}

describe('es_controller temporary chat', () => {
  afterEach(() => {
    sinon.restore()
  })

  it('buildSessionFilter hides temporary rows unless looking up that one id', () => {
    const base = {
      orgId: String(ORG),
      userId: String(OWNER),
      scope: { kind: 'chat' as const },
      owned: true,
      shared: true,
      archived: 'no' as const,
      sort: {},
      skip: 0,
      limit: 20,
    }
    expect(buildSessionFilter(base).isTemporary).to.deep.equal({ $ne: true })
    expect(buildSessionFilter({ ...base, id: String(oid()) }).isTemporary).to.deep.equal({
      $ne: true,
    })
    expect(buildSessionFilter({ ...base, includeTemporary: true }).isTemporary).to.deep.equal({
      $ne: true,
    })
    expect(
      buildSessionFilter({ ...base, id: String(oid()), includeTemporary: true }).isTemporary,
    ).to.equal(undefined)
  })

  it('getAllConversations excludes temporary rows and keeps a normal chat', async () => {
    const store = fresh()
    store.addSession({
      orgId: ORG,
      userId: OWNER,
      initiator: OWNER,
      title: 'kept',
      lastActivityAt: 2,
    })
    store.addSession({
      orgId: ORG,
      userId: OWNER,
      initiator: OWNER,
      title: 'hidden',
      isTemporary: true,
      lastActivityAt: 3,
    })

    const out = await call<{ conversations: Array<{ title: string }> }>(
      behind(
        realGuards().listScope('any', { includeOwned: true, archived: 'exclude' }),
        controller.getAllConversations as JsonHandler,
      ) as JsonHandler,
    )

    expect(out.error).to.equal(undefined)
    expect(out.body.conversations.map((c) => c.title)).to.deep.equal(['kept'])
  })

  it('list archives excludes temporary rows', async () => {
    const store = fresh()
    store.addSession({
      orgId: ORG,
      userId: OWNER,
      initiator: OWNER,
      title: 'archived kept',
      isArchived: true,
      archivedBy: OWNER,
    })
    store.addSession({
      orgId: ORG,
      userId: OWNER,
      initiator: OWNER,
      title: 'archived temporary',
      isArchived: true,
      archivedBy: OWNER,
      isTemporary: true,
    })

    const out = await call<{ conversations: Array<{ title: string }> }>(
      behind(
        realGuards().listScope('chat', { archived: 'only' }),
        controller.listAllArchivesConversation(appConfig) as JsonHandler,
      ) as JsonHandler,
    )

    expect(out.error).to.equal(undefined)
    expect(out.body.conversations.map((c) => c.title)).to.deep.equal([
      'archived kept',
    ])
  })

  it('getConversationById returns a temporary chat and its messages to the owner', async () => {
    const store = fresh()
    const chat = store.addSession({
      orgId: ORG,
      userId: OWNER,
      initiator: OWNER,
      title: 'temp',
      isTemporary: true,
    })
    store.addMessage(chat, { messageType: 'user_query', content: 'secret payroll' })
    store.addMessage(chat, { messageType: 'bot_response', content: 'ok' })

    const out = await call<{
      conversation: { messages: Array<{ content: string }> }
    }>(
      behindGuard(realGuards(), 'read', controller.getConversationById(appConfig) as JsonHandler) as JsonHandler,
      { params: { conversationId: String(chat._id) } },
    )

    expect(out.error).to.equal(undefined)
    expect(out.body.conversation.messages.map((m) => m.content)).to.deep.equal([
      'secret payroll',
      'ok',
    ])
  })

  it('getConversationById hides a temporary chat from someone else', async () => {
    const store = fresh()
    const chat = store.addSession({
      orgId: ORG,
      userId: OWNER,
      initiator: OWNER,
      title: 'temp',
      isTemporary: true,
    })

    const out = await call(
      behindGuard(realGuards(), 'read', controller.getConversationById(appConfig) as JsonHandler) as JsonHandler,
      {
        params: { conversationId: String(chat._id) },
        user: { userId: OTHER, orgId: ORG },
      },
    )

    expect(out.error?.statusCode).to.equal(404)
  })

  it('share, pin, archive, unarchive, rename, fork, soft-delete and project-link return 400 for a temporary chat', async () => {
    const store = fresh()
    const chat = store.addSession({
      orgId: ORG,
      userId: OWNER,
      initiator: OWNER,
      title: 'temp',
      isTemporary: true,
    })
    const params = { conversationId: String(chat._id) }

    const guarded = (op: Parameters<typeof behindGuard>[1], handler: JsonHandler) =>
      behindGuard(realGuards(), op, handler as never) as JsonHandler
    const share = await call(guarded('manageSharing', controller.shareConversationById(appConfig) as JsonHandler), {
      params,
      body: { userIds: [String(OTHER)] },
    })
    const pin = await call(guarded('read', controller.pinConversation as JsonHandler), { params })
    const archive = await call(guarded('archiveSelf', controller.archiveConversation as JsonHandler), { params })
    const unarchive = await call(guarded('archiveSelf', controller.unarchiveConversation as JsonHandler), { params })
    const rename = await call(guarded('rename', controller.updateTitle as JsonHandler), {
      params,
      body: { title: 'nope' },
    })
    const fork = await call(guarded('fork', controller.forkConversation(appConfig) as JsonHandler), {
      params: { ...params, messageId: String(oid()) },
    })
    const softDelete = await call(
      guarded('delete', controller.deleteConversationById(appConfig) as JsonHandler),
      { params },
    )
    const projectLink = await call(guarded('linkProject', controller.setConversationProject as JsonHandler), {
      params,
      body: { projectId: String(oid()) },
    })

    for (const out of [share, pin, archive, unarchive, rename, fork, softDelete, projectLink]) {
      expect(out.error?.statusCode).to.equal(400)
      expect(out.error?.message).to.equal(TEMPORARY_CHAT_ACTION_ERROR)
    }
    expect(store.session(chat._id)?.isTemporary).to.equal(true)
  })

  it('purge deletes the temporary row and its messages, and leaves a normal chat', async () => {
    const store = fresh()
    const sideEffects = sinon
      .stub(temporaryChatCleanup, 'purgeTemporaryChatSideEffects')
      .resolves()
    const temp = store.addSession({
      orgId: ORG,
      userId: OWNER,
      initiator: OWNER,
      title: 'temp',
      isTemporary: true,
    })
    store.addMessage(temp, { messageType: 'user_query', content: 'hi' })
    const kept = store.addSession({
      orgId: ORG,
      userId: OWNER,
      initiator: OWNER,
      title: 'kept',
    })

    const purged = await call(controller.purgeTemporaryConversation(appConfig) as JsonHandler, {
      params: { conversationId: String(temp._id) },
    })
    expect(purged.error).to.equal(undefined)
    expect(purged.status).to.equal(204)
    expect(sideEffects.calledOnce).to.equal(true)
    expect(sideEffects.firstCall.args[1]).to.equal(String(temp._id))
    expect(store.session(temp._id)).to.equal(undefined)
    expect(store.messagesOf(temp._id)).to.deep.equal([])
    expect(store.session(kept._id)?.title).to.equal('kept')

    const refused = await call(controller.purgeTemporaryConversation(appConfig) as JsonHandler, {
      params: { conversationId: String(kept._id) },
    })
    expect(refused.error?.statusCode).to.equal(400)
    expect(store.session(kept._id)?.title).to.equal('kept')
  })

  describe('closing a chat whose answer is still being written', () => {
    const RUN_ID = '3f2b8a52-7c1e-4d0a-9f57-1b1f5f0c9a11'
    const CANCEL = /\/api\/v1\/chat\/cancel/

    beforeEach(() => registerUpstreams({ query: ['http://ai.test'] }))
    afterEach(() => registerUpstreams({}))

    /** The owner's temporary chat, its first answer part-way; `onCancel` is what the AI service does when asked to stop. */
    const answering = async (onCancel: (ai: streaming.Run['ai']) => { status: number; body: unknown }) => {
      const flow = flows.find((f) => f.name === 'streamChat')!
      const run = await startStream(
        { ...flow, prepare: () => ({ params: {}, body: { query: 'hi', temporary: true, runId: RUN_ID } }) },
        undefined,
        (ai) => ai.replyWith(CANCEL, () => onCancel(ai)),
      )
      run.ai.send('TEXT_MESSAGE_CONTENT', streaming.delta('Half an ans'))
      await settle()
      const conversationId = String(run.conversation()._id)
      expect(run.conversation().isTemporary).to.equal(true)
      const close = (user = { userId: streaming.OWNER, orgId: streaming.ORG }) =>
        streaming.asOwnerRequest(() =>
          call(controller.purgeTemporaryConversation(appConfig) as JsonHandler, { params: { conversationId }, user }))
      const cancels = () => run.ai.calls.filter((c) => CANCEL.test(c.url))
      return { run, conversationId, close, cancels }
    }

    /** As the AI service ends a stopped run: its partial answer, then the end of the stream. */
    const stops = (ai: streaming.Run['ai']) => {
      ai.send('RUN_FINISHED', {
        runId: streaming.RUN,
        result: { answer: 'Half an ans', citations: [], status: 'stopped' },
      })
      ai.finish()
      return { status: 200, body: { cancelled: true } }
    }

    it('stops the run, and deletes the files and the chat once it has ended', async () => {
      const { run, conversationId, close, cancels } = await answering(stops)
      let answerAtCleanup: unknown
      const files = sinon.stub(temporaryChatCleanup, 'purgeTemporaryChatSideEffects').callsFake(async () => {
        answerAtCleanup = run.answer()?.content
      })

      const out = await close()

      expect(out.error).to.equal(undefined)
      expect(out.status).to.equal(204)
      expect(cancels().map((c) => c.body)).to.deep.equal([{ runId: RUN_ID, conversationId }])
      expect(files.calledOnce).to.equal(true)
      expect(answerAtCleanup).to.equal('Half an ans')
      expect(run.store.session(conversationId)).to.equal(undefined)
      expect(run.res.body).to.not.contain('save_error')
    })

    it("another person's or organization's close is a 404 and stops nothing", async () => {
      const { run, conversationId, close, cancels } = await answering(stops)
      const files = sinon.stub(temporaryChatCleanup, 'purgeTemporaryChatSideEffects').resolves()

      for (const user of [
        { userId: OTHER, orgId: streaming.ORG },
        { userId: streaming.OWNER, orgId: oid() },
      ]) {
        const out = await close(user)
        expect(out.error?.statusCode).to.equal(404)
        expect(out.error?.message).to.equal('Conversation not found')
      }

      expect(cancels()).to.deep.equal([])
      expect(files.called).to.equal(false)
      expect(run.store.session(conversationId)?.status).to.equal('Inprogress')
      run.ai.finish()
      await settle()
    })

    it('a run that cannot be stopped is asked again, and does not keep the chat', async () => {
      const { run, conversationId, close, cancels } = await answering(() => ({ status: 403, body: { detail: 'no' } }))
      sinon.stub(temporaryChatCleanup, 'purgeTemporaryChatSideEffects').resolves()
      const waits = sinon.stub(getConversationRepository(), 'reserveRun').rejects(new ConflictError('busy'))

      expect((await close()).status).to.equal(204)

      expect(waits.callCount).to.equal(3)
      expect(cancels()).to.have.length(3)
      expect(run.store.session(conversationId)).to.equal(undefined)
      run.ai.finish()
      await settle()
    })

    it('a chat kept because its files could not be deleted does not read as still answering', async () => {
      const { run, conversationId, close } = await answering(stops)
      sinon.stub(temporaryChatCleanup, 'purgeTemporaryChatSideEffects').rejects(new Error('storage down'))

      expect((await close()).error?.message).to.equal('storage down')

      expect(run.store.session(conversationId)).to.not.equal(undefined)
      expect(run.store.session(conversationId)?.status).to.not.equal('Inprogress')
    })

    it('a chat that is not answering is deleted without asking for a stop', async () => {
      const { run, close, cancels } = await answering(stops)
      sinon.stub(temporaryChatCleanup, 'purgeTemporaryChatSideEffects').resolves()
      run.ai.send('RUN_FINISHED', streaming.finalAnswer('Done.'))
      run.ai.finish()
      await settle()

      expect((await close()).status).to.equal(204)
      expect(cancels()).to.deep.equal([])
    })
  })

  it('the sweep deletes only expired temporary rows', async () => {
    const store = fresh()
    const expired = store.addSession({
      orgId: ORG,
      userId: OWNER,
      initiator: OWNER,
      title: 'expired',
      isTemporary: true,
      expiresAt: new Date(Date.now() - 1000),
    })
    const live = store.addSession({
      orgId: ORG,
      userId: OWNER,
      initiator: OWNER,
      title: 'live',
      isTemporary: true,
      expiresAt: new Date(Date.now() + 60_000),
    })
    const normal = store.addSession({
      orgId: ORG,
      userId: OWNER,
      initiator: OWNER,
      title: 'normal',
      expiresAt: new Date(Date.now() - 1000),
    })

    const repo = getConversationRepository()
    const due = await repo.listExpiredTemporary(new Date(), null, 50)
    expect(due.map((r) => r.id)).to.deep.equal([String(expired._id)])
    expect(due[0]?.userId).to.equal(String(OWNER))

    const deleted = await repo.hardDeleteTemporary(String(expired._id), {
      orgId: String(ORG),
      userId: String(OWNER),
    })
    expect(deleted?.session._id).to.equal(String(expired._id))
    expect(store.session(expired._id)).to.equal(undefined)
    expect(store.session(live._id)?.title).to.equal('live')
    expect(store.session(normal._id)?.title).to.equal('normal')
  })

  describe('temporaryChatSweep janitor task', () => {
    let outputs: sinon.SinonStub
    let folders: sinon.SinonStub
    let files: sinon.SinonStub
    beforeEach(() => {
      outputs = sinon.stub().resolves({ remaining: false })
      folders = sinon.stub().resolves()
      files = sinon.stub(temporaryChatCleanup, 'deleteChatAttachments').resolves()
    })
    const task = () =>
      createTemporaryChatSweepTask(appConfig, { artifacts: { eraseConversation: outputs }, purgeFolders: folders })
    const ctx = (dryRun = false, cursor: Record<string, unknown> = {}) =>
      ({
        now: new Date(),
        task: { enabled: true, dryRun },
        logger: { warn() {}, error() {}, info() {} },
        settings: {},
        cursor,
        attempts: {},
      }) as never
    const expiredRow = { id: 's1', orgId: String(ORG), userId: String(OWNER), expiresAt: 1 }

    it('is on by default, leased, and not a dry run', () => {
      const t = task()
      expect(t.name).to.equal('temporaryChatSweep')
      expect(t.defaultEnabled).to.equal(true)
      expect(t.defaultDryRun).to.equal(false)
      expect(t.leased).to.equal(true)
      expect(t.available()).to.equal(true)
    })

    it('does nothing when the conversation store is disconnected', async () => {
      const repo = getConversationRepository()
      sinon.stub(repo, 'isConnected').returns(false)
      const list = sinon.stub(repo, 'listExpiredTemporary')
      const out = await task().runBatch(ctx())
      expect(out.processed).to.equal(0)
      expect(list.called).to.equal(false)
    })

    it('deletes nothing more once the runner has given the batch up', async () => {
      const repo = getConversationRepository()
      sinon.stub(repo, 'isConnected').returns(true)
      sinon.stub(repo, 'listExpiredTemporary').resolves([expiredRow, { ...expiredRow, id: 's2' }])
      const hard = sinon.stub(repo, 'hardDeleteTemporary').resolves(true)
      const stop = new AbortController()
      outputs.callsFake(async () => {
        stop.abort()
        return { remaining: true }
      })

      const passed = await task().runBatch({ ...(ctx() as object), signal: stop.signal } as never).then(() => true, () => false)

      expect(passed).to.equal(false)
      expect(outputs.callCount).to.equal(1)
      expect(folders.called || hard.called).to.equal(false)
      expect(files.callCount).to.equal(1)
    })

    it('deletes expired rows after cleaning their files', async () => {
      const repo = getConversationRepository()
      sinon.stub(repo, 'isConnected').returns(true)
      sinon.stub(repo, 'listExpiredTemporary').resolves([expiredRow])
      outputs.onFirstCall().resolves({ remaining: true })
      const del = sinon
        .stub(repo, 'hardDeleteTemporary')
        .resolves({ session: { _id: 's1' } } as never)
      const out = await task().runBatch(ctx())
      expect(out.deleted).to.equal(1)
      expect(out.failed).to.equal(0)
      expect(files.firstCall.args[1]).to.equal('s1')
      expect(outputs.args).to.deep.equal([[String(ORG), 's1'], [String(ORG), 's1']])
      expect(folders.args).to.deep.equal([[String(ORG), String(OWNER), 's1']])
      expect(del.calledOnce).to.equal(true)
      sinon.assert.callOrder(files, outputs, folders, del)
    })

    it('keeps the row for the next tick when file cleanup fails', async () => {
      const repo = getConversationRepository()
      sinon.stub(repo, 'isConnected').returns(true)
      sinon.stub(repo, 'listExpiredTemporary').resolves([expiredRow])
      const del = sinon.stub(repo, 'hardDeleteTemporary')
      const failures: Array<() => void> = [
        () => files.rejects(new Error('query service down')),
        () => { files.resolves(); outputs.rejects(new Error('query service down')) },
        () => outputs.resolves({ remaining: true }),
        () => { outputs.resolves({ remaining: false }); folders.rejects(new Error('storage down')) },
      ]
      for (const fail of failures) {
        fail()
        const out = await task().runBatch(ctx())
        expect(out.failed).to.equal(1)
        expect(out.deleted).to.equal(0)
        expect(out.cursor).to.deep.equal({ after: null })
      }
      expect(del.called).to.equal(false)
    })

    it('chats that keep failing do not hold back the later ones, and are tried again in the next round', async () => {
      const repo = getConversationRepository()
      sinon.stub(repo, 'isConnected').returns(true)
      const rows = Array.from({ length: TEMPORARY_CHAT_SWEEP_BATCH + 1 }, (_, i) => ({
        ...expiredRow, id: `s${String(i).padStart(4, '0')}`, expiresAt: i,
      }))
      const later = rows[TEMPORARY_CHAT_SWEEP_BATCH]!
      const list = sinon.stub(repo, 'listExpiredTemporary').callsFake(async (_now, after, limit) =>
        rows.filter((r) => after === null || r.expiresAt > after.expiresAt).slice(0, limit))
      const del = sinon.stub(repo, 'hardDeleteTemporary').resolves({ session: {}, citationIds: [] } as never)
      files.rejects(new Error('query service down'))
      files.withArgs(sinon.match.any, later.id).resolves()

      const first = await task().runBatch(ctx())
      expect(first).to.include({ failed: TEMPORARY_CHAT_SWEEP_BATCH, more: true })
      const second = await task().runBatch(ctx(false, first.cursor))
      expect(second).to.include({ deleted: 1, failed: 0, more: false })
      expect(del.args.map((a) => a[0])).to.deep.equal([later.id])

      await task().runBatch(ctx(false, second.cursor))
      expect(list.lastCall.args[1]).to.equal(null)
    })

    it('a batch of slow chats ends early and goes on after the last one it handled', async () => {
      const repo = getConversationRepository()
      sinon.stub(repo, 'isConnected').returns(true)
      sinon.stub(repo, 'listExpiredTemporary').resolves([expiredRow, { ...expiredRow, id: 's2', expiresAt: 2 }])
      const clock = sinon.useFakeTimers({ toFake: ['Date'] })
      files.callsFake(async () => {
        clock.tick(120_000)
        throw new Error('timed out')
      })
      const out = await task().runBatch(ctx())
      expect(out).to.include({ processed: 1, failed: 1, more: true })
      expect(out.cursor).to.deep.equal({ after: { expiresAt: 1, id: 's1' } })
    })

    it('in a dry run only counts, and asks for another batch only when a full page was found', async () => {
      const repo = getConversationRepository()
      sinon.stub(repo, 'isConnected').returns(true)
      sinon.stub(repo, 'listExpiredTemporary').resolves([expiredRow])
      const del = sinon.stub(repo, 'hardDeleteTemporary')
      const out = await task().runBatch(ctx(true))
      expect(out.deleted).to.equal(1)
      expect(out.more).to.equal(false)
      expect([files.called, outputs.called, folders.called]).to.deep.equal([false, false, false])
      expect(del.called).to.equal(false)
    })
  })

  describe('the files of a chat that ends', () => {
    const actor = { orgId: String(ORG), userId: String(OWNER) }
    const conversationId = String(oid())

    beforeEach(() => registerUpstreams({ query: ['http://ai.test'] }))
    afterEach(() => registerUpstreams({}))

    /**
     * The query service: the public delete refuses a file a stored message carries; the erase route takes the files
     * of the token's org that the named person uploaded.
     */
    class QueryService {
      readonly files = new Map<string, { orgId: string; ownerId: string }>()
      /** Status the erase route answers instead of erasing. */
      failing: number | null = null
      /** Uploads marked as carried by a message. */
      readonly sent: string[] = []
      readonly erases: Array<{ claims: jwt.JwtPayload; ids: string[] }> = []

      constructor(readonly carried: Set<string>) {}

      install(): void {
        sinon.stub(globalThis, 'fetch').callsFake((async (input: string | URL, init: RequestInit = {}) => {
          const url = new URL(String(input))
          const json = (status: number, body: unknown) =>
            new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })
          if (init.method === 'DELETE') {
            const id = decodeURIComponent(url.pathname.split('/').pop() ?? '')
            if (this.carried.has(id)) return json(409, { detail: 'The attachment is part of a sent message' })
            this.files.delete(id)
            return new Response(null, { status: 204 })
          }
          if (url.pathname.endsWith('/attachments/sent')) {
            this.sent.push(...(JSON.parse(init.body as string) as { recordIds: string[] }).recordIds)
            return json(200, { marked: this.sent })
          }
          expect(url.pathname).to.equal('/api/v1/chat/attachments/erase')
          const bearer = new Headers(init.headers).get('authorization') ?? ''
          const claims = jwt.verify(bearer.slice('Bearer '.length), 'test-scoped-secret') as jwt.JwtPayload
          const asked = (JSON.parse(init.body as string) as { attachments: Array<{ recordId: string; ownerId: string }> })
            .attachments
          this.erases.push({ claims, ids: asked.map((a) => a.recordId) })
          if (asked.some((a) => a.recordId.length > 128)) return json(422, { detail: 'Invalid request payload' })
          if (this.failing !== null) return json(this.failing, { detail: 'storage down' })
          const removed: string[] = []
          let attachments = 0
          let refused = 0
          for (const { recordId, ownerId } of asked) {
            const file = this.files.get(recordId)
            if (file && (file.orgId !== claims.orgId || file.ownerId !== ownerId)) {
              refused += 1
              continue
            }
            if (this.files.delete(recordId)) attachments += 1
            removed.push(recordId)
          }
          return json(200, { attachments, blobs: attachments, refused, unrecorded: 0, removed })
        }) as typeof fetch)
      }
    }

    /** The owner's temporary chat whose messages carry `ids`; `elsewhere` are carried by another live chat too. */
    const chatWith = (ids: string[], elsewhere: string[] = []) => {
      const repo = getConversationRepository()
      const rows = new Set([conversationId])
      sinon.stub(repo, 'isConnected').returns(true)
      sinon.stub(repo, 'findOwned').callsFake((async () =>
        rows.has(conversationId) ? { _id: conversationId, isTemporary: true } : null) as never)
      sinon.stub(repo, 'listExpiredTemporary').callsFake(async () =>
        [...rows].map((id) => ({ id, expiresAt: 1, ...actor })))
      sinon.stub(repo, 'hardDeleteTemporary').callsFake((async (id: string) =>
        rows.delete(id) ? { session: { _id: id }, citationIds: [] } : null) as never)
      sinon.stub(repo, 'listAttachmentsAndCitedRecords').resolves([
        {
          attachments: ids.map((recordId) => ({ recordId })),
          citations: [{ citationId: { metadata: { recordId: 'cited-only', connector: 'ATTACHMENTS' } } }],
        },
      ] as never)
      sinon.stub(repo, 'listSessionAttachmentRefs').resolves(ids.map((recordId) => ({ recordId })))
      const carried = sinon
        .stub(repo, 'listCarriedAttachments')
        .callsFake(async (_org, asked) => asked.filter((id) => elsewhere.includes(id)))
      const marked = sinon.stub(repo, 'markAttachmentsRemoved').resolves(0)
      const artifacts = sinon.stub(conversationArtifacts, 'deleteConversationArtifactsOwnedBy').resolves()
      const service = new QueryService(new Set([...ids, ...elsewhere]))
      for (const id of [...ids, 'cited-only']) service.files.set(id, { orgId: actor.orgId, ownerId: actor.userId })
      service.install()
      return { rows, service, carried, marked, artifacts }
    }

    const close = () =>
      call(controller.purgeTemporaryConversation(appConfig) as JsonHandler, { params: { conversationId } })
    /** The other outputs of a chat, gone with the org's service tokens; as the owner they are refused (`artifacts`). */
    const outputs = { artifacts: { eraseConversation: async () => ({ remaining: false }) }, purgeFolders: async () => {} } as never
    const sweep = (
      signal?: AbortSignal,
      cursor: Record<string, unknown> = {},
      task = createTemporaryChatSweepTask(appConfig, outputs),
    ) =>
      task.runBatch({
        signal,
        now: new Date(),
        task: { enabled: true, dryRun: false },
        logger: { warn() {}, error() {}, info() {} },
        settings: {},
        cursor,
        attempts: {},
      } as never)

    it('closing the chat deletes the files its messages carry, as this org and owner', async () => {
      const { rows, service, carried, marked } = chatWith(['att-1', 'att-2'])

      const out = await close()

      expect(out.status).to.equal(204)
      expect([...service.files.keys()]).to.deep.equal(['cited-only'])
      expect(rows.size).to.equal(0)
      expect(service.erases).to.have.length(1)
      expect(service.erases[0]?.claims).to.deep.include({ orgId: actor.orgId, scopes: ['conversation:erase'] })
      expect(carried.firstCall.args).to.deep.equal([
        actor.orgId, ['att-1', 'att-2'], conversationId, { liveOnly: true },
      ])
      expect(marked.firstCall.args).to.deep.equal([actor.orgId, conversationId, ['att-1', 'att-2']])
    })

    it('the expiry sweep deletes them too, and a second pass finds nothing to do', async () => {
      const { rows, service } = chatWith(['att-1'])

      expect(await sweep()).to.include({ deleted: 1, failed: 0 })
      expect(service.files.has('att-1')).to.equal(false)
      expect(rows.size).to.equal(0)

      const asked = service.erases.length
      expect(await sweep()).to.include({ processed: 0, deleted: 0 })
      expect(service.erases.length).to.equal(asked)
    })

    it('a chat with many files ends between two pages at the budget, comes first in the next batch, and is finished there', async () => {
      const ids = Array.from({ length: ATTACHMENT_ERASE_PAGE + 1 }, (_, i) => `att-${i}`)
      const { rows, service, marked } = chatWith(ids)
      const [big] = await getConversationRepository().listExpiredTemporary(new Date(), null, 1)
      const first = { ...big!, id: String(oid()), userId: null, expiresAt: big!.expiresAt - 1 } // nobody's: skipped
      const list = getConversationRepository().listExpiredTemporary as sinon.SinonStub
      list.callsFake(async (_now, after) => (after?.id === undefined ? [first, big!] : [big!]))
      const budget = new AbortController()
      sinon.stub(AbortSignal, 'timeout').returns(budget.signal)
      marked.callsFake(async () => (budget.abort(), 0))

      const out = await sweep()
      expect(out).to.include({ processed: 1, skipped: 1, failed: 0, more: true })
      expect(out.cursor).to.deep.equal({ after: { expiresAt: first.expiresAt, id: first.id } })
      expect(service.erases).to.have.length(1)
      expect(rows.size, 'the chat stays until its files are gone').to.equal(1)

      // The budget is over here from the start, and still the first chat of a batch gets to its end.
      expect(await sweep(undefined, out.cursor)).to.include({ deleted: 1, failed: 0 })
      expect([...service.files.keys()]).to.deep.equal(['cited-only'])
    })

    it('no further page is asked for once the runner gave the batch up', async () => {
      const ids = Array.from({ length: ATTACHMENT_ERASE_PAGE + 1 }, (_, i) => `att-${i}`)
      const { rows, service, marked, carried } = chatWith(ids)
      const runner = new AbortController()
      marked.callsFake(async () => (runner.abort(), 0))
      await sweep(runner.signal)
      expect(service.erases).to.have.length(1)

      // the same between the pages that only mark a kept upload
      const late = new AbortController()
      carried.callsFake(async (_org, asked) => (late.abort(), [...asked]))
      await sweep(late.signal)
      expect(service.sent).to.deep.equal([])
      expect(rows.size).to.equal(1)
    })

    for (const kind of ['kept', 'erasable'] as const) {
      it(`a chat with many ${kind} files gets on with each batch the runner gives up, and ends`, async () => {
        const ids = Array.from({ length: 2 * ATTACHMENT_ERASE_PAGE + 1 }, (_, i) => `att-${i}`)
        const { rows, service, marked } = chatWith(ids, kind === 'kept' ? ids : [])
        const task = createTemporaryChatSweepTask(appConfig, outputs)
        let runner = new AbortController()
        const answer = globalThis.fetch
        // Each batch has time for one page of marks, or of erased files and the messages that name them.
        ;(globalThis.fetch as sinon.SinonStub).restore()
        sinon.stub(globalThis, 'fetch').callsFake(async (input, init) => {
          const out = await answer(input, init)
          if (String(input).endsWith('/attachments/sent')) runner.abort()
          return out
        })
        marked.callsFake(async () => (runner.abort(), 0))
        for (let batch = 0; batch < 3; batch += 1) {
          runner = new AbortController()
          await sweep(runner.signal, {}, task)
          expect(rows.size, 'the chat stays until its files are done with').to.equal(1)
        }
        const erased = service.erases.flatMap((page) => page.ids)
        expect(service.sent, 'each kept file is marked once').to.deep.equal(kind === 'kept' ? ids : [])
        expect(erased, 'each other file is asked for once').to.deep.equal(kind === 'kept' ? [] : ids)

        runner = new AbortController()
        expect(await sweep(runner.signal, {}, task)).to.include({ deleted: 1, failed: 0 })
        expect([...service.files.keys()]).to.deep.equal([...(kind === 'kept' ? ids : []), 'cited-only'])
      })
    }

    it('an erased file is asked for again until the other messages that name it are marked', async () => {
      const { rows, service, marked } = chatWith(['att-1'])
      const task = createTemporaryChatSweepTask(appConfig, outputs)
      marked.onFirstCall().rejects(new Error('store down'))
      expect(await sweep(undefined, {}, task)).to.include({ deleted: 0, failed: 1 })
      expect(await sweep(undefined, {}, task)).to.include({ deleted: 1, failed: 0 })
      expect(marked.args.map(([, , ids]) => ids)).to.deep.equal([['att-1'], ['att-1']])
      expect(service.erases).to.have.length(2)
      expect(rows.size).to.equal(0)
    })

    it('a file another chat starts to use while the earlier pages are erased stays', async () => {
      const ids = Array.from({ length: ATTACHMENT_ERASE_PAGE + 2 }, (_, i) => `att-${i}`)
      const late = ids.at(-1)!
      const elsewhere: string[] = []
      const { rows, service, marked } = chatWith(ids, elsewhere)
      marked.onFirstCall().callsFake(async () => (elsewhere.push(late), 0))

      expect((await close()).status).to.equal(204)
      expect([...service.files.keys()]).to.deep.equal([late, 'cited-only'])
      expect(service.sent).to.deep.equal([late])
      expect(rows.size).to.equal(0)
    })

    it('a failed deletion keeps the chat, and the sweep finishes it', async () => {
      const { rows, service } = chatWith(['att-1'])
      service.failing = 500

      const out = await close()
      expect(out.error?.statusCode).to.equal(502)
      expect(out.error?.message).to.not.contain('storage down')
      expect(await sweep()).to.include({ deleted: 0, failed: 1 })
      expect(rows.size).to.equal(1)
      expect(service.files.has('att-1')).to.equal(true)

      service.failing = null
      expect(await sweep()).to.include({ deleted: 1, failed: 0 })
      expect(rows.size).to.equal(0)
      expect(service.files.has('att-1')).to.equal(false)
    })

    it('a 404 for the files is a failure, not a chat that is gone', async () => {
      const { rows, service } = chatWith(['att-1'])
      service.failing = 404

      expect((await close()).error?.statusCode).to.equal(500)
      expect(rows.size).to.equal(1)
    })

    it('the chat of a removed person goes at expiry, although a delete made as them is refused', async () => {
      const { rows, service, artifacts } = chatWith(['att-1'])
      artifacts.rejects(new Error('session ended'))

      expect(await sweep()).to.include({ deleted: 1, failed: 0 })
      expect(service.files.has('att-1')).to.equal(false)
      expect(rows.size).to.equal(0)
      expect(artifacts.called).to.equal(false)
    })

    it('a file another live chat carries stays', async () => {
      const { service, marked } = chatWith(['att-1', 'shared'], ['shared'])

      expect((await close()).status).to.equal(204)

      expect(service.files.has('att-1')).to.equal(false)
      expect(service.files.has('shared')).to.equal(true)
      expect(service.erases.flatMap((e) => e.ids)).to.deep.equal(['att-1'])
      expect(service.sent).to.deep.equal(['shared'])
      expect(marked.firstCall.args[2]).to.deep.equal(['att-1'])
    })

    it('a named file of another org or person stays, and an id no upload has does not hold up the close', async () => {
      const overlong = 'x'.repeat(200)
      const { rows, service } = chatWith(['att-1', 'other-org', 'other-person', 'unknown', overlong])
      service.files.set('other-org', { orgId: String(oid()), ownerId: actor.userId })
      service.files.set('other-person', { orgId: actor.orgId, ownerId: String(OTHER) })
      service.files.delete('unknown')
      service.files.delete(overlong)

      expect((await close()).status).to.equal(204)

      expect([...service.files.keys()].sort()).to.deep.equal(['cited-only', 'other-org', 'other-person'])
      expect(rows.size).to.equal(0)
    })

    describe('a chat deleted where no erasure job takes it', () => {
      const deleting = (handler: JsonHandler, over: Record<string, unknown> = {}, params: Record<string, string> = {}) => {
        const chat = fresh().addSession({ orgId: ORG, userId: OWNER, initiator: OWNER, title: 'kept no longer', ...over })
        sinon.stub(conversationArtifacts, 'deleteConversationArtifacts').resolves()
        const revoked = sinon.stub(accessRevocation, 'revokeDeletedConversationAccess').resolves(true)
        const id = String(chat._id)
        return { id, revoked, run: () => call(handler, { params: { conversationId: id, ...params } }) }
      }
      const erasing = { enqueue: async () => undefined } as never
      const guarded = (handler: unknown, kind?: 'agent') => behindGuard(realGuards(), 'delete', handler as never, kind) as JsonHandler

      it('takes its files along, but for one another live chat carries', async () => {
        const { service, carried } = chatWith(['att-1', 'shared'], ['shared'])
        const chat = deleting(guarded(controller.deleteConversationById(appConfig)))

        const out = await chat.run()

        expect(out.error).to.equal(undefined)
        expect(out.status).to.equal(200)
        expect([...service.files.keys()].sort()).to.deep.equal(['cited-only', 'shared'])
        expect(service.erases[0]?.claims).to.deep.include({ orgId: actor.orgId, scopes: ['conversation:erase'] })
        expect(carried.firstCall.args).to.deep.equal([actor.orgId, ['att-1', 'shared'], chat.id, { liveOnly: true }])
      })

      it('an agent chat does too', async () => {
        const { service } = chatWith(['att-1'])
        const chat = deleting(
          guarded(controller.deleteAgentConversationById(appConfig), 'agent'),
          { sessionType: 'agent', agentKey: 'agent-1' },
          { agentKey: 'agent-1' },
        )

        const out = await chat.run()

        expect(out.error).to.equal(undefined)
        expect(service.files.has('att-1')).to.equal(false)
      })

      it('is deleted all the same when its files cannot be erased', async () => {
        const { service } = chatWith(['att-1'])
        service.failing = 503
        const out = await deleting(guarded(controller.deleteConversationById(appConfig))).run()
        expect(out.status).to.equal(200)
        expect(service.files.has('att-1')).to.equal(true)
      })

      it('leaves them to the erasure job where there is one', async () => {
        const { service } = chatWith(['att-1'])
        const out = await deleting(guarded(controller.deleteConversationByIdWith(appConfig, erasing))).run()
        expect(out.status).to.equal(200)
        expect(service.erases).to.deep.equal([])
      })
    })

    it('a chat without files asks nothing of the query service', async () => {
      const { service, artifacts } = chatWith([])
      expect((await close()).status).to.equal(204)
      expect(artifacts.firstCall.args.slice(1)).to.deep.equal([
        conversationId, { authorization: 'Bearer token', ...actor },
      ])
      expect(service.erases).to.deep.equal([])
    })
  })

  it('streamChat with temporary: true flags the session and does not use the query as the title', async () => {
    const streamChat = flows.find((f) => f.name === 'streamChat')
    if (!streamChat) throw new Error('streamChat flow missing')
    const before = Date.now()
    const run = await startStream(
      {
        ...streamChat,
        prepare: () => ({
          params: {},
          body: { query: 'secret payroll numbers', temporary: true },
        }),
      },
      undefined,
      undefined,
      { wait: false },
    )
    await settle()
    const session = run.conversation()
    expect(session.isTemporary).to.equal(true)
    expect(session.title).to.equal(TEMPORARY_CHAT_TITLE)
    const expiresAt = session.expiresAt as Date
    expect(expiresAt).to.be.instanceOf(Date)
    expect(expiresAt.getTime()).to.be.at.least(before + TEMPORARY_CHAT_TTL_MS - 1000)
    expect(expiresAt.getTime()).to.be.at.most(Date.now() + TEMPORARY_CHAT_TTL_MS + 1000)
    run.res.emit('close')
    await run.done.catch(() => undefined)
  })

  it('a temporary chat turn that names a project is refused by the route validator', () => {
    const parse = (body: Record<string, unknown>) =>
      enterpriseSearchStreamCreateSchema.safeParse({ body: { chatMode: 'internal_search', ...body } })
    expect(parse({ query: 'hello', temporary: true, projectId: String(oid()) }).success).to.equal(false)
    expect(parse({ query: 'hello', temporary: true }).success).to.equal(true)
    expect(parse({ query: 'hello', projectId: String(oid()) }).success).to.equal(true)
  })

  it('streamChat without temporary leaves a normal chat', async () => {
    const streamChat = flows.find((f) => f.name === 'streamChat')
    if (!streamChat) throw new Error('streamChat flow missing')
    const run = await startStream(streamChat, undefined, undefined, {
      wait: false,
    })
    await settle()
    const session = run.conversation()
    expect(session.isTemporary).to.not.equal(true)
    expect(session.title).to.equal('What changed in the release?')
    run.res.emit('close')
    await run.done.catch(() => undefined)
  })
})
